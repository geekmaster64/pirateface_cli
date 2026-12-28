"""pf smart-seed: the loop. Polls the Smart Seeding plan on a jittered cadence, applies each plan inside the
Smart Seeding directory, and seeds what it holds. The first plan fetch is one-shot -- a missing or failing
endpoint ends the invocation with a clean error -- while a running Smart Seeding node backs off on failures,
keeps every file it holds and deletes nothing when a fetch fails."""

import contextlib
import dataclasses
import os
import random
import re
import signal
import sys
import threading
import time
import urllib.error
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt

from pirateface import config, ui
from pirateface._internal.key import KEY_FILE, read_key
from pirateface.client.api import request
from pirateface.client.files import Unsafe, _relative, files_in
from pirateface.client.torrent.session import goodbye
from pirateface.fleet import account, apply, hash_trees, heartbeat, per_file, plan
from pirateface.fleet.download import WAITS, FetchError, Unusable, _torrent_params, fetch_model
from pirateface.fleet.live import shown
from pirateface.fleet.node import node_id
from pirateface.fleet.plan import PlanFile, PlanModel
from pirateface.fleet.rates import RateSnapshot
from pirateface.fleet.resume import forget, prepare, prune_resume, save_checked, save_resume
from pirateface.fleet.stats import reporting
from pirateface.fleet.store import (
    STAGE,
    DirectoryBusy,
    HeldFile,
    Store,
    StoreError,
    allocated_bytes,
    built_here,
    disk_bytes,
    file_path,
    lock,
    occupied_bytes,
    on_disk,
    remove_unrecorded,
    torrent_dir,
    torrent_file,
    unrecorded,
)
from pirateface.magnet import _CHECKING
from pirateface.seed import user
from pirateface.seed.clients import LoginRefused

_INFOHASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

POLL_SECONDS = 45 * 60  # the plan is re-asked about every 45 minutes, +/- 25% jitter
JITTER = 0.25
BACKOFF_START = 60  # the first pause after a failed fetch or apply; doubles to the cap
BACKOFF_CAP = 30 * 60
ASK_SECONDS = 120  # the startup question about unrecorded files; no answer keeps them
DOWNLOADS = 4  # models downloaded at once: enough that a slow one leaves others running, at little more memory
FETCH_STEP_SECONDS = 0.25  # between two looks at the running downloads
_DONE = object()
ONLINE_TIMEOUT = 10  # the check that tells a model that does not arrive from pf being offline
HF = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
_STALLS = apply.Stalls(config.STALL_PARK_AFTER, config.STALL_PARK_SECONDS)  # for the life of the process


class Session:
    """The client Smart Seeding's torrents run in: here pf's own libtorrent session, whose torrents seed only while
    pf runs. fleet/qbittorrent.py has the same calls for qBittorrent. handles maps each infohash to its open handle,
    file_handles the (infohash, path) of a held file to the handle of its per-file torrent."""

    name = "pf's own BitTorrent session"
    downloads = DOWNLOADS

    def __init__(self, fleet_dir):
        self.fleet_dir = fleet_dir
        self.handles = {}
        self.file_handles = {}

    def resume(self, held):
        """At startup: what is held seeds again, and every torrent gets the account's tracker."""
        # file_handles is empty here. per_file.sync fills that same dict once a file verifies.
        account.start(self.handles, self.file_handles)
        hash_trees.watch(self.handles, self.file_handles)
        _resume_held(self.fleet_dir, held, self.handles)

    def keep_seeding(self, held, refresh=True):
        """Before each plan is applied: a held torrent still waiting for its file list gets its .torrent. refresh is
        False on a retry after a failed plan fetch: the site has just failed, and a request per held torrent would
        hold the retry for its timeout. No one else changes this session's torrents."""
        if refresh:
            _add_missing_torrents(self.fleet_dir, held, self.handles)

    def seed_files(self, held):
        """Seed the verified files through their per-file torrents too, and stop for those no longer held whole."""
        per_file.sync(held.entries, self.fleet_dir, self.handles, self.file_handles)

    def wait_checked(self, infohashes):
        """Wait until libtorrent has checked the files of these torrents, or cannot."""
        while any(_checking(self.handles.get(infohash)) for infohash in infohashes):
            time.sleep(0.25)

    def fetching(self, model, files, sharing, started):
        """A generator that yields while it waits, then returns (the torrent's folder name, the files placed), or
        raises FetchError. See fetch_model."""
        return fetch_model(model, files, self.fleet_dir, self.handles, sharing, started)

    @contextlib.contextmanager
    def dropping(self, entry, last):
        """Around deleting one held file; last: nothing else of its torrent is held."""
        per_file.leave((entry.infohash, entry.path), self.fleet_dir, self.file_handles)
        yield
        if last:
            self.release(entry.infohash)

    def delete(self, path):
        path.unlink()

    def release(self, infohash):
        """Stop seeding a torrent nothing is held of."""
        forget(self.fleet_dir, infohash)
        handle = self.handles.pop(infohash, None)
        if handle is not None:
            with contextlib.suppress(Exception):
                hash_trees.remove(handle, lt.session.delete_partfile)


def client_of(args, fleet_dir):
    """The client the torrents run in: --client qbittorrent, else pf's own session. Unusable when qBittorrent
    cannot be used."""
    if getattr(args, "client", None) != "qbittorrent":
        return Session(fleet_dir)
    from pirateface.fleet.qbittorrent import QBittorrentSession

    user.YES = user.YES or getattr(args, "yes", False)  # -y also answers the question about announcing to every tier
    max_up = 1 if config.SWARM_NO_UPLOAD else config.SWARM_UPLOAD_RATE
    return QBittorrentSession(fleet_dir, max_down=config.SWARM_DOWNLOAD_RATE, max_up=max_up)


def fleet_dir_of(args):
    """--dir when given, else a dedicated Smart Seeding subdirectory of the CLI's cache directory."""
    return Path(args.dir) if args.dir else Path(config.CACHE_DIR) / "fleet"


def run(args, events=None):
    if args.max_down is not None:
        config.SWARM_DOWNLOAD_RATE = args.max_down
    if args.max_up is not None:
        config.SWARM_UPLOAD_RATE = args.max_up
        config.SWARM_UPLOAD_RATE_ERROR = None
    if config.SWARM_UPLOAD_RATE_ERROR:
        sys.exit(f"error: {config.SWARM_UPLOAD_RATE_ERROR}")
    if config.SWARM_NO_UPLOAD and config.SWARM_UPLOAD_RATE:
        sys.exit(
            "error: PF_NO_UPLOAD can't be combined with a max upload rate "
            "(drop PF_NO_UPLOAD or --max-up/PF_MAX_UPLOAD_RATE)"
        )
    if args.build and not read_key():
        sys.exit(
            f"error: --build needs your Pirate Face key: get it from {config.API}/settings, then set PIRATEFACE_KEY "
            f"or save it in {KEY_FILE}"
        )
    if not args.budget:
        print(
            "[pirateface] smart-seed: build only: models are built and submitted, and nothing is kept on disk. "
            "To also seed, use --budget SIZE"
        )
    from pirateface.work import state

    shared = fleet_dir_of(args)
    for name, fleet_dir in _places(args, shared):
        args.name = name
        args.name_locked = fleet_dir != shared  # from before the folder is made: the name may run in the default one
        with contextlib.ExitStack() as locks:
            try:
                if args.name_locked:
                    locks.enter_context(state.lock(name))
            except state.CheckpointLocked:
                continue
            except OSError as e:
                sys.exit(f"error: could not lock the name {name}: {e}")
            try:
                _open(args, fleet_dir, locks)
            except DirectoryBusy:
                continue
            # Outside the try blocks: no error of a worker that runs may start it again in the next place.
            if events is None:
                return _run_in(args, fleet_dir)
            return _run_in(args, fleet_dir, events)
    sys.exit(f"error: {_busy(args, fleet_dir)}")


def _places(args, shared):
    """The (worker name, folder) pairs to try in order. Only a build-only worker without --dir has more than one: a
    budget could use the disk twice. Its own folder keeps its node id, so a named worker stays there once it exists."""
    if args.budget or not args.build or args.dir:
        return [(getattr(args, "name", None), shared)]
    from pirateface.work import state

    def own(name):
        # Windows drops a dot at the end, so "a." would get the folder of "a". No name contains a "~".
        return name, shared.with_name(f"fleet-{name}{'~' if name.endswith('.') else ''}")

    if args.name:
        return [own(args.name)] if own(args.name)[1].is_dir() else [(args.name, shared), own(args.name)]
    names = [f"builder-{n}" for n in range(2, 100)]
    names.sort(key=lambda name: not state.lease_path(name).exists())  # a job that a killed worker left comes first
    return [(None, shared), *map(own, names)]


def _busy(args, fleet_dir):
    if args.name_locked:
        return f"a worker named {args.name} is already running on this computer; stop it, or leave out --name"
    if args.budget:
        fix = f'give this one its own folder, for example --dir "{fleet_dir.absolute()}2"'
        if args.build:
            fix += ", or only build: pf seed --build"
    else:
        fix = "leave out --dir, so that this one gets its own folder"
    return f'"{fleet_dir}" is in use by another pf process. Stop that one, or {fix}'


def _open(args, fleet_dir, locks):
    """Make the folder and lock it until locks closes, or DirectoryBusy."""
    try:
        fleet_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    if not args.build and any(fleet_dir.glob(f"{STAGE}/*/files/*.torrent")):
        from pirateface.work import keep  # imports this module

        keep.finish_listed(fleet_dir)
    try:
        locks.enter_context(lock(fleet_dir, exclusive=args.build))
    except OSError as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")


def _run_in(args, fleet_dir, events=None):
    try:
        if args.name_locked:
            print(f"[pirateface] smart-seed: worker {args.name} uses its own folder, {fleet_dir}")
        if events is None:
            _run_locked(args, fleet_dir)
        else:
            _run_locked(args, fleet_dir, events)
    except KeyboardInterrupt:
        goodbye()
        raise
    except (Unusable, LoginRefused) as e:
        sys.exit(f"error: {e}")
    except OSError as e:
        if not args.build:
            raise
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")


def _builder(args, fleet_dir, held, handles, events=None):
    """What builds queued models with --build, else None. Imported only then: it imports this module."""
    if not args.build:
        return contextlib.nullcontext()
    from pirateface.fleet import builder

    return builder.opened(args, read_key(), fleet_dir, held, handles, events)


def _run_locked(args, fleet_dir, events=None):
    try:
        held = Store(fleet_dir)
        held.load()
    except (OSError, StoreError) as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    node = node_id(fleet_dir)
    name = getattr(args, "name", None)
    client = client_of(args, fleet_dir)
    handles = client.handles
    builder_context = (
        _builder(args, fleet_dir, held, handles)
        if events is None
        else _builder(args, fleet_dir, held, handles, events=events)
    )
    with (
        reporting(args.stats_dir, fleet_dir, handles, budget=args.budget, name=name, held=held) as stats,
        # qBittorrent keeps its own, and goes on seeding when pf stops.
        _saving_resume_data(fleet_dir, held, handles, client.file_handles)
        if isinstance(client, Session)
        else contextlib.nullcontext(),
        builder_context as builder,
    ):
        try:
            if args.budget or args.unrecorded:  # a budget of 0 has no space for them to take
                _handle_unrecorded(fleet_dir, held, args.unrecorded or "ask", builder and builder.keeper.lane)
        except OSError as e:
            sys.exit(f"error: could not clean up the Smart Seeding directory {fleet_dir}: {e}")
        # A builder prints its own progress. qBittorrent shows its transfers itself.
        show = shown(held, stats, redraw=not builder) if isinstance(client, Session) else contextlib.nullcontext()
        with show:
            _seed(args, fleet_dir, held, client, stats, node, name, builder)


@contextlib.contextmanager
def _saving_resume_data(fleet_dir, held, handles, file_handles):
    """Save resume data on every way out, SIGTERM included. Outside _builder, so a slow save never keeps a lease: that
    goes back first, and a save that is killed only means the next start checks those files."""
    stopping = []

    def stop(signum, _frame):
        stopping.append(signum)
        if len(stopping) == 1:  # a repeat must not cut the save short
            raise KeyboardInterrupt  # the way out that Ctrl-C takes

    before = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        stopping.append(None)
        try:
            save_resume(fleet_dir, held, handles, file_handles)
        finally:
            signal.signal(signal.SIGTERM, before)
            if any(stopping):  # end as a stopped process does: a normal exit waits for downloads that may be stuck
                os.kill(os.getpid(), signal.SIGTERM)


def _seed(args, fleet_dir, held, client, stats, node, name, builder):
    prune_resume(fleet_dir, held)
    client.resume(held)
    kept = [entry for entry in held.entries if not entry.partial]
    if kept:
        print(f"[pirateface] smart-seed: checking the {_count(kept)} kept from the last run, to seed them again")
        threading.Thread(target=_say_seeding, args=(kept, held, client.handles), daemon=True).start()
    plan_box = {}
    live = RateSnapshot(client.handles, plan_box, held, client.file_handles if isinstance(client, Session) else None)
    heartbeat.send(args.budget, held.entries, live, node, name)  # the first beat, before the first plan
    heartbeat.start(args.budget, held, live, node, name)
    if not args.budget:
        if held.entries:
            print(f"[pirateface] smart-seed: files already in {fleet_dir} stay and are seeded: {len(held.entries)}")
        if stats:
            stats.phase("waiting")
        builder.end_when_drained = not held.entries  # held files stay as long as they are seeded: none arrive
        while True:  # no plan is asked for, so none can fetch or evict anything
            with contextlib.suppress(OSError):
                builder.keeper.room()  # drops what is gone or damaged: a node that takes no jobs checks nothing else
            builder.wait(POLL_SECONDS)
            if _drained_with_nothing_to_seed(builder, held):
                print("[pirateface] smart-seed: drained, and nothing is held here to seed: stopping")
                return
    current = _first_plan(args, held, stats, node, name, builder)
    plan_box["plan"] = current
    ui.aligned(
        [
            ("smart-seed", "pledged " + ui.gb(args.budget) + f" in {fleet_dir}"),
            ("plan", f"{len(current.models)} models, {ui.gb(current.allocated_bytes)} allocated"),
            ("holding", _count(kept)),
            ("to finish", _count(unfinished) if (unfinished := _unfinished(held)) else None),
            ("client", client.name),
        ]
    )
    _loop(args, fleet_dir, held, current, client, live, plan_box, stats, node, name, builder)


def _drained_with_nothing_to_seed(builder, held):
    """A build-only worker ends once drained, as pf work does, so a supervisor can start it again (on a new version,
    with new flags). One that still holds files from an earlier run goes on seeding them, as a node with a budget
    does after a drain."""
    return builder.drained and not held.entries


def _first_plan(args, held, stats, node, name, builder):
    """The first plan, asked for until one arrives. A node that has to restart while the site answers 5xx or
    cannot be reached must not exit: what it holds is being seeded already, and a supervisor that restarts it
    would only repeat the check of everything held. The pauses are the ones the loop uses after a failure."""
    backoff = BACKOFF_START
    wait = builder.wait if builder else time.sleep
    while True:
        try:
            return plan.fetch(args.budget, held.held_roots(), node, name, plan.policy_of(args))
        except plan.Unavailable as e:
            backoff = _back_off(e, backoff, wait, stats)


def _count(entries):
    return f"{len(entries)} file{'' if len(entries) == 1 else 's'} ({ui.gb(sum(e.full_bytes or e.size_bytes for e in entries))})"


def _say_seeding(kept, held, handles):
    """Say once that others can download the kept files, when the client has checked them all.

    Each torrent is saved as its check finishes. The save on the way out does not run when the process is killed,
    and a restart would otherwise read these files again."""
    checked = {}
    while waiting := {entry.infohash for entry in kept} & handles.keys() - checked.keys():
        time.sleep(2)
        for infohash in waiting:
            if files := _checked(handles.get(infohash)):
                checked[infohash] = files
        with contextlib.suppress(Exception):  # seeding continues if one resume file cannot be written
            save_checked(held.fleet_dir, held, handles)
    with contextlib.suppress(Exception):
        save_checked(held.fleet_dir, held, handles)
    whole = [entry for entry in kept if entry in held.entries and checked.get(entry.infohash, {}).get(entry.path)]
    if whole:
        ready = f"from the last run {'is' if len(whole) == 1 else 'are'} checked and ready for others to download"
        ui.say(f"[pirateface] smart-seed: {_count(whole)} {ready}")


def _unfinished(held):
    return [entry for entry in held.entries if entry.full_bytes and not entry.stalled]


def _finish_first(current, held):
    """The plan with the downloads that a stop cut short in front, also those it does not name: it changes at every
    request, and what was fetched already must not be lost to that."""
    named = {(model.infohash, file.path): file for model in current.models for file in model.files}
    first, keys = {}, set()
    for entry in _unfinished(held):
        key = entry.infohash, entry.path
        keys.add(key)
        file = named.get(key) or PlanFile(entry.path, entry.file_root, entry.full_bytes, 0, 0)
        first.setdefault(entry.infohash, (entry.repo_id, []))[1].append(file)
    models = [PlanModel(repo_id, infohash, "unfinished", tuple(files)) for infohash, (repo_id, files) in first.items()]
    for model in current.models:
        files = tuple(file for file in model.files if (model.infohash, file.path) not in keys)
        if files:
            models.append(dataclasses.replace(model, files=files))
    return dataclasses.replace(current, models=tuple(models))


def _loop(args, fleet_dir, held, current, client, live, plan_box, stats, node, name, builder):
    """Apply a plan, wait, fetch the next one and apply that at once: what a plan lets go expires in minutes. After a
    failure the last plan is applied again, without its evictions, and the next one is asked for without the wait."""
    backoff = BACKOFF_START
    wait = builder.wait if builder else time.sleep
    rejected = set()  # infohashes libtorrent refused: later plans skip them, stalls are tried again
    fetched = True  # the first plan was fetched before the loop
    while True:
        try:
            plan_box["plan"] = current = _finish_first(current, held)  # the next beat sees what is in flight
            _apply(
                args.budget,
                current,
                fleet_dir,
                held,
                client,
                stats,
                builder.reserve() if builder else 0,
                rejected=rejected,
                fetched=fetched,
            )
        except (OSError, RuntimeError) as e:  # a local failure (disk, manifest): every held file is kept
            fetched = False
            backoff = _back_off(e, backoff, wait, stats)
            continue
        if fetched:
            backoff = BACKOFF_START
            heartbeat.send(args.budget, held.entries, live, node, name)  # a beat after every rotation
            delay = POLL_SECONDS * random.uniform(1 - JITTER, 1 + JITTER)
            if stats:
                stats.phase("waiting", delay)
            wait(delay)
        if stats:
            stats.phase("refreshing")
        try:
            current = plan.fetch(args.budget, held.held_roots(), node, name, plan.policy_of(args))
            fetched = True
        except (plan.Unavailable, OSError, RuntimeError) as e:
            fetched = False
            backoff = _back_off(e, backoff, wait, stats)


def _back_off(error, backoff, wait, stats):
    """Say what failed and pause. Returns the pause after the next failure."""
    print(
        f"[pirateface] smart-seed: {error}; what is held stays seeded. Asking again in {backoff} s.",
        file=sys.stderr,
    )
    if stats:
        stats.phase("retry", backoff)
    wait(backoff)
    return min(backoff * 2, BACKOFF_CAP)


def _utcnow():
    return datetime.now(UTC)


def _monotonic():
    return time.monotonic()


def _without_stale_evictions(current, fetched):
    """The plan, naming files to evict only when it was just fetched and says that they may still go: a file that had
    enough seeders when the plan was made may have lost them since. A monotonic deadline set from the server's
    generated_at is immune to wall-clock skew and NTP jumps; evict_expires_at is the fallback."""
    if not fetched:
        return dataclasses.replace(current, evict=())
    if current.evict_deadline is not None:
        return current if _monotonic() < current.evict_deadline else dataclasses.replace(current, evict=())
    if current.evict_expires_at is not None:
        return current if _utcnow() < current.evict_expires_at else dataclasses.replace(current, evict=())
    return dataclasses.replace(current, evict=())


def _apply(budget_bytes, current, fleet_dir, held, client, stats=None, reserve=0, rejected=None, fetched=True):
    """One plan applied: prune entries whose files are gone, evict only what frees space for named
    higher-priority files, fetch the missing files, and record what was placed. `rejected` infohashes are not
    fetched again: libtorrent already refused that torrent. fetched is False when the plan is applied again
    after a failure: then no complete file is evicted, and a held magnet torrent is not asked for at the site again
    before a plan arrives."""
    if rejected is None:
        rejected = set()
    held.entries = [entry for entry in held.entries if on_disk(fleet_dir, entry)]
    if isinstance(client, Session):
        client.keep_seeding(held, fetched)
    else:
        client.keep_seeding(held)
    unfinished = [entry for entry in held.entries if entry.full_bytes]
    missing = sum(max(entry.full_bytes - disk_bytes(fleet_dir, entry), 0) for entry in unfinished)
    if unfinished and occupied_bytes(fleet_dir, held.entries) + missing > budget_bytes:
        client.wait_checked({entry.infohash for entry in unfinished})  # one may have to go: know first what is whole
    _demote_unverified(fleet_dir, held, client.handles)
    if isinstance(client, Session):
        client.seed_files(held)
    built = built_here(fleet_dir, held.entries)
    incomplete = _incomplete(held, client.handles)
    parked = _STALLS.parked(time.time())
    # Only now: the checks above can take longer than the plan's evictions are good for.
    current = _without_stale_evictions(current, fetched)
    decision = apply.decide(
        current, held.entries, budget_bytes, fleet_dir, built, reserve, incomplete, parked, rejected
    )
    if stats:
        stats.begin_plan(len(decision.skipped))
    for entry in decision.evictions:
        _evict(entry, fleet_dir, held, client)
    prune_resume(fleet_dir, held)
    if stats and decision.jobs:
        stats.phase("fetching")
    _count_stalls(_fetch_all(decision.jobs, held, client, stats, rejected))
    _say_full(budget_bytes, fleet_dir, held, len(decision.skipped), reserve)
    held.save()
    if isinstance(client, Session):  # a check that finished during this plan is on disk before the next long wait
        with contextlib.suppress(Exception):
            save_checked(fleet_dir, held, client.handles, client.file_handles)


def _say_full(budget_bytes, fleet_dir, held, count, reserve):
    """One line for the wanted files that do not fit, or for a budget below what is here, said again only when it
    changes."""
    occupied = occupied_bytes(fleet_dir, held.entries)
    kept = [entry for entry in held.entries if not entry.partial]
    if occupied > budget_bytes:
        line = f"{ui.gb(occupied)} is here, over the budget of {ui.gb(budget_bytes)}: pf downloads nothing more. Files"
        line += " that are complete, or that it could not check, are deleted only when the plan lets them go"
    elif count:
        line = f"{count} more wanted file{' does' if count == 1 else 's do'} not fit in the {ui.gb(budget_bytes - occupied)}"
        line += " left of the budget" + (", part of which is held for models built here" if reserve else "")
    else:
        return
    if kept:
        line += f". The {_count(kept)} held here go{'es' if len(kept) == 1 else ''} on seeding"
    if ui.once(line):
        print(f"[pirateface] smart-seed: {line}. A bigger --budget makes room")


def _ask(prompt, timeout):
    """One line from the terminal, or None when nothing was entered within timeout seconds (or stdin closed).
    A thread rather than select() so it also works on Windows consoles; an unanswered reader thread is a
    daemon and nothing else reads stdin afterwards."""
    box = {}

    def read():
        # Not input(): it holds a lock that Python waits for when it exits, so Ctrl-C here would hang pf.
        with contextlib.suppress(OSError):
            if line := os.read(sys.stdin.fileno(), 1024):
                box["answer"] = line.decode(errors="replace").strip()

    print(prompt, end="", flush=True)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    return box.get("answer")


def _handle_unrecorded(fleet_dir, held, mode, lane=None):
    """Files in the Smart Seeding directory that the manifest does not list (old-layout leftovers, fetches
    cut short before they were recorded). They always count against the budget; this decides whether they
    stay. mode "delete" removes them, "keep" leaves them for the operator to repair, and "ask" (the default)
    asks on a terminal -- Enter deletes -- and keeps them when there is no terminal, or no answer within
    ASK_SECONDS, so an unattended start never deletes anything. lane: this run's own unfinished build, not listed."""
    found = [path for path in unrecorded(fleet_dir, held.entries) if not (lane and path.is_relative_to(lane))]
    if not found:
        return
    total = sum(allocated_bytes(path) for path in found)
    groups = {}
    for path in found:
        parts = path.relative_to(fleet_dir).parts
        key = "/".join(parts[:2]) if len(parts) > 2 and _INFOHASH.fullmatch(parts[0]) else parts[0]
        count, size = groups.get(key, (0, 0))
        groups[key] = (count + 1, size + allocated_bytes(path))
    print(
        f"[pirateface] smart-seed: {len(found)} files ({ui.gb(total)} on disk) in {fleet_dir} are not in the "
        "manifest; they count against the budget and are never evicted:"
    )
    for key, (count, size) in sorted(groups.items()):
        print(f"[pirateface] smart-seed:   {key}: {count} files, {ui.gb(size)}")
    left = {path.parts[-3] for path in fleet_dir.glob(f"{STAGE}/*/files/*.torrent")}
    if mode == "ask" and not left:
        if not sys.stdin.isatty():
            print(
                "[pirateface] smart-seed: kept them (no terminal to ask on); "
                "rerun with --unrecorded delete to free the space"
            )
            return
        answer = _ask(
            f"Delete them? Keep them only to repair them by hand. No answer in {ASK_SECONDS} s keeps them. [Y/n] ",
            ASK_SECONDS,
        )
        if answer is None:
            print(
                f"\n[pirateface] smart-seed: no answer in {ASK_SECONDS} s; kept them. "
                "Rerun with --unrecorded delete to free the space"
            )
            return
        mode = "keep" if answer.strip().lower() in ("n", "no") else "delete"
    if mode != "keep" and left:
        for folder in sorted(left):
            worker = folder.removeprefix("work").removeprefix("-")
            command = f"pf seed --build --name {worker}" if worker else "pf work --seed"
            print(
                "[pirateface] smart-seed: kept them; a submitted model still has to be moved in. "
                f"Run it once first: {command} --budget SIZE --dir {fleet_dir}"
            )
        return
    if mode == "keep":
        print("[pirateface] smart-seed: kept them; they stay counted against the budget")
        return
    removed, freed = remove_unrecorded(fleet_dir, found)
    print(f"[pirateface] smart-seed: deleted {removed} unrecorded files, freeing {ui.gb(freed)}")


def _resume_held(fleet_dir, held, handles):
    """After a restart: add every held torrent back to the session so its files seed again. One whose files all have
    the size and modification time that saved resume data names is added from that, and its files are not read again.
    libtorrent checks the others in the background, outside any stall timer, and _demote_unverified acts on the
    result. A torrent the site serves no .torrent for is added by magnet without waiting: once a peer sends its
    metadata, libtorrent checks the files on disk and seeds what verifies."""
    repos = {}
    for entry in held.entries:
        # An unfinished download is seeded too, as far as it goes.
        if (not entry.partial or entry.full_bytes) and entry.infohash not in handles and on_disk(fleet_dir, entry):
            repos.setdefault(entry.infohash, entry.repo_id)
    if repos:  # one request each, which can take many seconds together
        print(
            f"[pirateface] smart-seed: looking up {len(repos)} held torrent{'' if len(repos) == 1 else 's'}", flush=True
        )
    trusted = 0
    for infohash, repo_id in repos.items():
        atp = _held_params(fleet_dir, infohash, repo_id)
        if atp is None:
            continue
        if atp.ti is None and (
            unfinished := [entry for entry in held.entries if entry.infohash == infohash and entry.full_bytes]
        ):
            size = ui.gb(sum(disk_bytes(fleet_dir, entry) for entry in unfinished))
            print(
                f"[pirateface] smart-seed: {ui.printable(repo_id)}: its .torrent is not available, so its unfinished "
                f"download keeps {size} of the budget, in {torrent_dir(fleet_dir, infohash)}"
            )
        atp, resumed = prepare(atp, fleet_dir, infohash)
        trusted += resumed
        handles[infohash] = hash_trees.add(atp)
    if trusted:
        print(f"[pirateface] smart-seed: re-added {trusted} of {len(repos)} held torrents from saved resume data")


def _held_params(fleet_dir, infohash, repo_id, retrying=False):
    """Add-torrent params for a held torrent, with its .torrent when this folder or the site has one, else from its
    magnet; None when it must not be added. retrying: its magnet handle is already open and stays in the session."""
    failure = "its magnet stays" if retrying else "not re-added"
    try:
        atp = _torrent_params(SimpleNamespace(infohash=infohash, repo_id=repo_id), torrent_file(fleet_dir, infohash))
    except FetchError as e:
        print(f"[pirateface] smart-seed: {repo_id}: {e}; {failure}")
        return None
    if atp.ti is not None:
        try:
            files_in(lt.bdecode(atp.ti.info_section()))
        except Unsafe as e:
            print(f"[pirateface] smart-seed: {repo_id}: {e}; {failure}")
            return None
    atp.save_path = str(torrent_dir(fleet_dir, infohash))
    atp.flags |= lt.torrent_flags.default_dont_download
    return atp


def _add_missing_torrents(fleet_dir, held, handles):
    """A held torrent that _resume_held could only add from its magnet (the site could not be reached at startup) and
    that no peer has sent the file list of yet seeds nothing: its files are not even checked. Ask the site for its
    .torrent again, and add it with that, so its files are checked and seed."""
    repos = {entry.infohash: entry.repo_id for entry in held.entries}
    for infohash, handle in list(handles.items()):
        if infohash not in repos or not _without_metadata(handle):
            continue
        atp = _held_params(fleet_dir, infohash, repos[infohash], retrying=True)
        if atp is None or atp.ti is None:
            continue
        atp, resumed = prepare(atp, fleet_dir, infohash)
        if hash_trees.add_metadata(handle, atp):
            then = "its files are unchanged" if resumed else "checking its files"
            print(f"[pirateface] smart-seed: {ui.printable(repos[infohash])}: got its .torrent, {then}")
        else:  # a peer sent the file list first, so the check may have begun before the files were recorded
            forget(fleet_dir, infohash)


def _without_metadata(handle):
    """Whether a torrent still waits for its file list; False for a handle mid-removal."""
    with contextlib.suppress(Exception):
        return not handle.status().has_metadata
    return False


def _file_indexes(ti):
    """{path: index} of a torrent's files, by the path the manifest names."""
    fs = ti.files()
    return {_relative(ti, i): i for i in range(fs.num_files())}


def _checked(handle):
    """{path: whether every byte is verified} of a torrent's files, {} until libtorrent has checked them."""
    try:
        st = handle.status()
        if not st.has_metadata or st.state in _CHECKING:
            return {}
        ti, have = handle.torrent_file(), handle.file_progress(lt.torrent_handle.piece_granularity)
        return {path: have[i] >= ti.files().file_size(i) for path, i in _file_indexes(ti).items()}
    except Exception:  # no handle, or one mid-removal
        return {}


def _checking(handle):
    """Whether libtorrent is still checking a torrent's files. A file it cannot read ends that with an error."""
    try:
        st = handle.status()
        return st.has_metadata and st.state in _CHECKING and not st.errc.value()
    except Exception:  # no handle, or one mid-removal
        return False


def _incomplete(held, handles):
    """(infohash, path) of the unfinished downloads that a check without errors found to miss bytes. One pf could not
    read or check, or has no torrent of, may be whole."""
    found = set()
    for entry in held.entries:
        handle = handles.get(entry.infohash)
        if entry.full_bytes and _checked(handle).get(entry.path) is False:
            with contextlib.suppress(Exception):  # a handle mid-removal
                error = getattr(handle.status(), "errc", None)  # qBittorrent: _checked knows nothing of one in error
                if not (error and error.value()):
                    found.add((entry.infohash, entry.path))
    return found


def _demote_unverified(fleet_dir, held, handles):
    """Held files whose torrent finished its check without every byte of the file verified become partials, so
    the heartbeat and the plan stop counting them as held until they are whole again. The other way round, a file that
    arrived whole before a stop cut its model's download short is held from now on."""
    kept, checked = [], {infohash: _checked(h) for infohash, h in handles.items()}
    for entry in held.entries:
        whole = checked.get(entry.infohash, {}).get(entry.path)
        if entry.partial and whole and on_disk(fleet_dir, entry):
            size = file_path(fleet_dir, entry).stat().st_size
            entry = dataclasses.replace(entry, partial=False, size_bytes=size, full_bytes=0)
        short = not entry.partial and whole is False
        try:
            size = allocated_bytes(file_path(fleet_dir, entry)) if short else 0
        except OSError:  # a file gone: the prune on the next cycle handles it
            short = False
        kept.append(dataclasses.replace(entry, partial=True, size_bytes=size) if short else entry)
    held.entries = kept


def _evict(entry, fleet_dir, held, client):
    """Delete one held file the plan named for eviction -- only files this command placed, only inside
    the Smart Seeding directory -- and stop seeding the torrent when its last file is gone."""
    last = not any(other.infohash == entry.infohash for other in held.entries if other is not entry)
    with client.dropping(entry, last):
        # Before the delete: a file that cannot be deleted is not tried again in every cycle, which would stop all
        # downloads. It still counts against the budget. After dropping began: a client that is away loses no entry.
        held.entries.remove(entry)
        size = disk_bytes(fleet_dir, entry)
        if on_disk(fleet_dir, entry):
            client.delete(file_path(fleet_dir, entry))
            what = ui.printable(f"{entry.repo_id} {entry.path}")
            print(f"[pirateface] smart-seed: evicted {what} ({ui.gb(size)})")
    if last:  # pieces it shared with files that were not wanted: of no use now, and they count against the budget
        for path in torrent_dir(fleet_dir, entry.infohash).glob(".*.parts"):
            with contextlib.suppress(OSError):
                path.unlink()


def _record_fetched(held, model, name, placed, partials, started=()):
    """Record the files a fetch placed, its partials and those it is about to fetch, moving each re-recorded file to
    the end."""
    records = [(file, file.size_bytes, False, 0) for file in placed]
    records.extend((file, size, True, 0) for file, size in partials)
    records.extend((file, 0, True, file.size_bytes) for file in started)
    for file, size_bytes, partial, full_bytes in records:
        held.entries = [
            entry for entry in held.entries if not (entry.infohash == model.infohash and entry.path == file.path)
        ]
        held.entries.append(
            HeldFile(
                path=file.path,
                file_root=file.file_root,
                infohash=model.infohash,
                repo_id=model.repo_id,
                torrent_name=name,
                size_bytes=size_bytes,
                partial=partial,
                full_bytes=full_bytes,
            )
        )


def _fetch_all(jobs, held, client, stats=None, rejected=None):
    """Download the jobs' files, client.downloads models at once, started in plan order. Everything runs on this
    thread, one step of each download after the other, so only this thread changes the manifest. A model that is slow
    beside others stops and goes on after them, alone and from what it has: only then is it known whether its peers
    are slow or the connection was shared. `rejected` infohashes are not started: libtorrent already refused that
    torrent, and the same bytes fail again. A refusal is not a stall, so it is not parked. Returns
    [(model, whether any of its attempts got anywhere)], one for each torrent that was tried."""
    if rejected is None:
        rejected = set()
    outcomes = {}  # infohash -> (model, whether any of its attempts in this pass got anywhere)
    waiting, running, alone = list(jobs), {}, []  # running: infohash -> (job, its _fetch)
    in_line = set()  # the infohashes of those that wait for another torrent's hashes; they take none of the places

    def active():
        return len(running) - len(in_line)

    try:
        while waiting or running:
            started = False
            # Those in line come last, so that they get a place that became free before a new one does.
            for infohash, (job, fetch) in sorted(running.items(), key=lambda item: item[0] in in_line):
                if infohash in in_line and active() >= client.downloads:
                    continue
                in_line.discard(infohash)
                try:
                    state = next(fetch)
                except StopIteration as end:
                    state = _DONE
                    # A torrent error is remembered on `rejected` and is not a stall: parking is for a swarm that
                    # may answer later. Leaving it out of outcomes keeps the park count unchanged.
                    if infohash not in rejected:
                        outcomes[infohash] = job.model, end.value or outcomes.get(infohash, (None, False))[1]
                if state is _DONE:
                    del running[infohash]
                    held.save()  # a fetch can take hours: a restart must not lose what earlier ones placed
                    if isinstance(client, Session):
                        client.seed_files(held)
                elif state is WAITS:
                    in_line.add(infohash)
                elif state and active() > 1:
                    fetch.close()
                    del running[infohash]
                    outcomes[infohash] = job.model, True  # slow, not stuck: bytes came
                    alone.append(job)
                    waiting.append(job)
                    repo_id = ui.printable(job.model.repo_id)
                    ui.say(f"[pirateface] smart-seed: {repo_id} is slow; it goes on after the others")
                    break  # the others may be fast enough without it
            for job in list(waiting):
                if job.model.infohash in rejected:
                    waiting.remove(job)
                    continue
                # Two jobs on one torrent take turns: each selects its own files on the one handle.
                free = not running if job in alone else active() < client.downloads
                if free and job.model.infohash not in running:
                    running[job.model.infohash] = job, _fetch(job, held, client, active, stats, rejected)
                    waiting.remove(job)
                    started = True
            held.queued = [*(job for job, _ in running.values()), *waiting]  # what the heartbeat reports as on its way
            if running and not started:
                time.sleep(FETCH_STEP_SECONDS)
    finally:
        held.queued = []
        for _, fetch in running.values():  # an error or Ctrl-C: none may go on downloading unwatched
            fetch.close()
    return list(outcomes.values())


def _fetch(job, held, client, sharing, stats=None, rejected=None):
    """Download one model's missing files, then record them; a generator that yields while it waits. A model whose
    bytes did not arrive keeps whatever files did: libtorrent re-checks them on the next attempt instead of starting
    over. Placed files are recorded complete; files with partial bytes on disk are recorded as partials so the disk
    budget counts them and they can be evicted like any other held file. Returns
    whether the attempt got anywhere: every file placed, or some bytes downloaded."""
    model = job.model
    before = _downloaded(client, model.infohash)

    def started(name, files):
        # Before the first byte: after a stop or a kill, the next start knows these files and finishes them first.
        # Not so what was here already, damaged or kept by the user: it is no new download, and pf never gives it up.
        mine = {entry.path for entry in held.entries if entry.infohash == model.infohash and entry.full_bytes}
        folder = torrent_dir(held.fleet_dir, model.infohash) / name
        old = [file for file in files if file.path not in mine and (folder / file.path).is_file()]
        sizes = [(file, allocated_bytes(folder / file.path)) for file in old]
        _record_fetched(held, model, name, (), sizes, [file for file in files if file not in old])
        held.save()

    try:
        name, placed = yield from client.fetching(model, job.files, sharing, started)
        partials = ()
        failed = False
    except (FetchError, RuntimeError, TimeoutError, OSError) as e:
        failed = True
        if stats:
            stats.failed(e)
        prefix = "" if isinstance(e, FetchError) else f"{model.repo_id}: "
        if rejected is not None and getattr(e, "rejected", False):
            rejected.add(model.infohash)
            again = "and it will not be tried again this run"
        else:
            again = "asking again later"
        ui.say(f"[pirateface] smart-seed: {ui.printable(f'{prefix}{e}')}; its held files are kept, {again}")
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
        partials = getattr(e, "partials", ())
    # Before _release_if_unheld can drop the handle that knows it.
    progressed = not failed or _downloaded(client, model.infohash) > before
    if failed:  # no longer finished first, so that it neither blocks other downloads nor keeps its space from them
        mine = [entry for entry in held.entries if entry.infohash == model.infohash and entry.full_bytes]
        held.entries = [entry for entry in held.entries if entry not in mine] + [
            dataclasses.replace(entry, stalled=True) for entry in mine if on_disk(held.fleet_dir, entry)
        ]
        unfinished = {entry.path for entry in mine}
        partials = [(file, size) for file, size in partials if file.path not in unfinished]
    if not name:
        _release_if_unheld(model.infohash, held, client)
        return progressed
    _record_fetched(held, model, name, placed, partials)
    if failed:
        _release_if_unheld(model.infohash, held, client)
    return progressed


def _downloaded(client, infohash):
    """Bytes the client downloaded for one torrent since pf opened it (0 when it is not open). Payload that came in,
    not space on disk: libtorrent and qBittorrent reserve a file's space before its first byte arrives."""
    handle = client.handles.get(infohash)
    if handle is None:
        return 0
    try:
        return int(handle.status().all_time_download)
    except Exception:  # a handle mid-removal
        return 0


def _online():
    """Whether the site and Hugging Face both answer. A refusal is an answer, so a model that does not arrive while
    both answer is stuck, not cut off. A status of 500 or more is none: a CDN sends it for a server that is down."""
    for url in (f"{config.API}/api/trackers", f"{HF}/"):
        try:
            with request(url, ONLINE_TIMEOUT, method="HEAD"):
                pass
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                return False
        except Exception:  # no connection, a timeout, a DNS failure: offline
            return False
    return True


def _count_stalls(outcomes):
    """Count one pass's fetches toward parking. A failure counts only when another model of the pass downloaded,
    or pf is online: an outage fails every model alike, and must not park them for hours."""
    if not outcomes or not _STALLS.after:  # 0: parking is off
        return
    parked, counted = _STALLS.record_pass([(m.infohash, ok) for m, ok in outcomes], _online, time.time())
    for model, _ok in outcomes:
        if model.infohash in parked:
            until = time.strftime("%H:%M", time.localtime(parked[model.infohash]))
            print(
                f"[pirateface] smart-seed: {ui.printable(model.repo_id)}: {_STALLS.after} fetches in a row "
                f"downloaded nothing; parked until {until} so other planned models can use its share of the budget"
            )
    if not counted:
        print(
            "[pirateface] smart-seed: nothing arrived and the site or Hugging Face did not answer: not held against these models"
        )


def _release_if_unheld(infohash, held, client):
    """Drop a failed fetch's torrent from the session when nothing of it is held. A stalled handle otherwise stays
    for the life of the process with the merkle trees libtorrent allocated for it; the next fetch adds it again."""
    if any(entry.infohash == infohash for entry in held.entries):
        return
    client.release(infohash)

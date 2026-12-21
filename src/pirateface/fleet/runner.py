"""pf smart-seed: the loop. Polls the Smart Seeding plan on a jittered cadence, applies each plan inside the
Smart Seeding directory, and seeds what it holds. The first plan fetch is one-shot -- a missing or failing
endpoint ends the invocation with a clean error -- while a running Smart Seeding node backs off on failures,
keeps every file it holds and deletes nothing when a fetch fails."""

import contextlib
import dataclasses
import random
import re
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt

from pirateface import config, ui
from pirateface.client.files import Unsafe, _file_index, _relative, files_in
from pirateface.client.torrent.session import _get_session
from pirateface.fleet import apply, heartbeat, plan
from pirateface.fleet.download import FetchError, _torrent_params, fetch_model
from pirateface.fleet.node import node_id
from pirateface.fleet.resume import attach_resume, discard_resume, note_verified, prune_resume, save_resume
from pirateface.fleet.stats import reporting
from pirateface.fleet.store import (
    STAGE,
    DirectoryBusy,
    HeldFile,
    Store,
    StoreError,
    allocated_bytes,
    built_here,
    file_path,
    lock,
    on_disk,
    remove_unrecorded,
    torrent_dir,
    torrent_file,
    unrecorded,
)
from pirateface.magnet import _CHECKING

_INFOHASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

POLL_SECONDS = 45 * 60  # the plan is re-asked about every 45 minutes, +/- 25% jitter
JITTER = 0.25
BACKOFF_START = 60  # the first pause after a failed fetch or apply; doubles to the cap
BACKOFF_CAP = 30 * 60
ASK_SECONDS = 120  # the startup question about unrecorded files; no answer keeps them


class _RateSnapshot:
    """Live per-file transfer rates and download progress for the heartbeat: reads h.status() for each open
    handle and maps (infohash, path) to (upload_bps, download_bps) plus a per-file progress in [0.0, 1.0],
    plus the aggregate download rate. A handle that is gone, mid-removal, or unreadable is just absent from
    the snapshot. Held files and the selected-but-still-downloading files the current plan names are listed;
    held files win the dedup over plan files. Upload is split equally across the listed files, download
    equally across the still-incomplete ones (0 when all are complete); the remainder lands on the first
    files, so the per-file sums match the handle totals. The current plan lives in plan_box (a dict with a
    "plan" key), updated by the loop on every rotation."""

    def __init__(self, handles, plan_box=None):
        self._handles = handles
        self._plan_box = plan_box if plan_box is not None else {}
        self._lock = threading.Lock()

    def __call__(self, entries):
        with self._lock:
            handles = dict(self._handles)
            current_plan = self._plan_box.get("plan")
        rates = {}
        live_progress = {}
        pending = []
        total_download = 0
        held_by_hash = {}
        for entry in entries:
            held_by_hash.setdefault(entry.infohash, []).append(entry)
        plan_by_hash = {}
        plan_paths = {}
        if current_plan is not None:
            for model in current_plan.models:
                for plan_file in model.files:
                    plan_by_hash.setdefault(model.infohash, []).append(plan_file)
                    plan_paths.setdefault(model.infohash, set()).add(plan_file.path)
        for infohash, handle in handles.items():
            try:
                status = handle.status()
                torrent = handle.torrent_file()
                torrent_files = torrent.files()
                raw_progress = handle.file_progress(lt.torrent_handle.piece_granularity)
                up_total = int(status.upload_rate)
                down_total = int(status.download_rate)
            except Exception:  # noqa: S112 - a beat must never fail the node
                continue
            held = []
            seen_paths = set()
            for entry in held_by_hash.get(infohash, []):
                if entry.path in seen_paths:
                    continue
                seen_paths.add(entry.path)
                index = _file_index(torrent, entry.path)
                if index is not None:
                    held.append((entry, index))
            held_paths = {entry.path for entry, _i in held}
            plan_files = []
            for plan_file in plan_by_hash.get(infohash, []):
                if plan_file.path in held_paths:
                    continue  # held files win the dedup: a held file is already listed
                index = _file_index(torrent, plan_file.path)
                if index is not None:
                    plan_files.append((plan_file, index))
            if not held and not plan_files:
                continue
            total_download += down_total
            listed = [(entry.path, index) for entry, index in held] + [(pf.path, i) for pf, i in plan_files]
            base_up, extra_up = divmod(up_total, len(listed))
            up_by_path = {}
            per_file_progress = {}
            incomplete = []
            for path, i in listed:
                size = torrent_files.file_size(i)
                p = 1.0 if size == 0 else min(1.0, max(0.0, raw_progress[i] / size))
                per_file_progress[path] = p
                if p < 1.0:
                    incomplete.append(path)
            base_down, extra_down = divmod(down_total, len(incomplete)) if incomplete else (0, 0)
            down_by_path = {}
            for j, path in enumerate(incomplete):
                down_by_path[path] = base_down + (1 if j < extra_down else 0)
            for k, (path, _i) in enumerate(listed):
                up_by_path[path] = base_up + (1 if k < extra_up else 0)
            for entry, _i in held:
                key = (infohash, entry.path)
                rates[key] = (up_by_path[entry.path], down_by_path.get(entry.path, 0))
                # a held file the plan does not name is complete and still reports 1.0
                live_progress[key] = (
                    per_file_progress[entry.path] if entry.path in plan_paths.get(infohash, set()) else 1.0
                )
            for plan_file, _i in plan_files:
                key = (infohash, plan_file.path)
                rates[key] = (up_by_path[plan_file.path], down_by_path.get(plan_file.path, 0))
                live_progress[key] = per_file_progress[plan_file.path]
                pending.append(SimpleNamespace(path=plan_file.path, file_root=plan_file.file_root, infohash=infohash))
        return rates, live_progress, total_download, pending


def fleet_dir_of(args):
    """--dir when given, else a dedicated Smart Seeding subdirectory of the CLI's cache directory."""
    return Path(args.dir) if args.dir else Path(config.CACHE_DIR) / "fleet"


def run(args):
    if args.max_down is not None:
        config.SWARM_DOWNLOAD_RATE = args.max_down
    if args.max_up is not None:
        config.SWARM_UPLOAD_RATE = args.max_up
    fleet_dir = fleet_dir_of(args)
    try:
        fleet_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    try:
        with lock(fleet_dir):
            _run_locked(args, fleet_dir)
    except DirectoryBusy as e:
        sys.exit(f"error: {e}")


def _run_locked(args, fleet_dir):
    try:
        held = Store(fleet_dir)
        held.load()
    except (OSError, StoreError) as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    node = node_id(fleet_dir)
    name = getattr(args, "name", None)
    handles = {}
    with reporting(args.stats_dir, fleet_dir, handles) as stats:
        try:
            _handle_unrecorded(fleet_dir, held, args.unrecorded or "ask")
        except OSError as e:
            sys.exit(f"error: could not clean up the Smart Seeding directory {fleet_dir}: {e}")
        _seed(args, fleet_dir, held, handles, stats, node, name)


def _seed(args, fleet_dir, held, handles, stats, node, name):
    # systemd stops this service with SIGTERM, and Python does not run atexit handlers on that signal.
    # Resume data is saved from finally. A second signal during the save is ignored so the write can finish.
    state = {"stopping": False}
    previous = _install_stop(state)
    try:
        try:
            prune_resume(fleet_dir, held)
            _resume_held(fleet_dir, held, handles)
            note_verified(fleet_dir, handles)
            plan_box = {}
            live = _RateSnapshot(handles, plan_box)
            heartbeat.send(args.budget, held.entries, live, node, name)  # the first beat, before the first plan
            heartbeat.start(args.budget, held, live, node, name)
            try:
                current = plan.fetch(args.budget, held.held_roots(), node, name)
            except plan.Unavailable as e:
                sys.exit(f"error: {e}")
            plan_box["plan"] = current
            ui.aligned(
                [
                    ("smart-seed", "pledged " + ui.gb(args.budget) + f" in {fleet_dir}"),
                    ("plan", f"{len(current.models)} models, {ui.gb(current.allocated_bytes)} allocated"),
                    ("holding", f"{len(held.entries)} files"),
                ]
            )
            _loop(args, fleet_dir, held, current, handles, live, plan_box, stats, node, name)
        except KeyboardInterrupt:
            raise SystemExit(0) from None
    finally:
        state["stopping"] = True
        try:
            save_resume(fleet_dir, held, handles)
        except Exception as e:
            print(f"[pirateface] smart-seed: could not save resume data: {e}", file=sys.stderr)
        _restore_signals(previous)


def _install_stop(state):
    previous = {}

    def _stop(_signum, _frame):
        if state["stopping"]:
            return
        state["stopping"] = True
        raise SystemExit(0)

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, _stop)
    except Exception:
        _restore_signals(previous)
        raise
    return previous


def _restore_signals(previous):
    for sig, handler in previous.items():
        with contextlib.suppress(Exception):
            signal.signal(sig, handler)


def _loop(args, fleet_dir, held, current, handles, live, plan_box, stats, node, name):
    backoff = BACKOFF_START
    while True:
        try:
            note_verified(fleet_dir, handles)
            _apply(args.budget, current, fleet_dir, held, handles, stats)
            note_verified(fleet_dir, handles)
            if stats:
                stats.phase("refreshing")
            nxt = plan.fetch(args.budget, held.held_roots(), node, name)
        except plan.Unavailable as e:
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            if stats:
                stats.phase("retry", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        except (OSError, RuntimeError) as e:
            # A local failure (disk, manifest): every held file is kept; ask again after a pause.
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            if stats:
                stats.phase("retry", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        backoff = BACKOFF_START
        current = nxt
        plan_box["plan"] = nxt  # the next beat sees the new plan's in-flight files
        heartbeat.send(args.budget, held.entries, live, node, name)  # a beat after every rotation
        delay = POLL_SECONDS * random.uniform(1 - JITTER, 1 + JITTER)
        if stats:
            stats.phase("waiting", delay)
        time.sleep(delay)


def _apply(budget_bytes, current, fleet_dir, held, handles, stats=None):
    """One plan applied: prune entries whose files are gone, evict only what frees space for named
    higher-priority files, fetch the missing files, and record what was placed."""
    held.entries = [entry for entry in held.entries if on_disk(fleet_dir, entry)]
    prune_resume(fleet_dir, held)
    _demote_unverified(fleet_dir, held, handles)
    decision = apply.decide(current, held.entries, budget_bytes, fleet_dir, built_here(fleet_dir, held.entries))
    if stats:
        stats.begin_plan(len(decision.skipped))
    for entry in decision.evictions:
        _evict(entry, fleet_dir, held, handles)
    for job in decision.jobs:
        if stats:
            stats.phase("fetching")
        _fetch(job, fleet_dir, held, handles, stats)
        held.save()  # a fetch can take hours: a restart must not lose what earlier ones placed
    for repo_id, path, why in decision.skipped:
        print(f"[pirateface] smart-seed: skipped {repo_id} {path}: {why}")
    held.save()


def _ask(prompt, timeout):
    """One line from the terminal, or None when nothing was entered within timeout seconds (or stdin closed).
    A thread rather than select() so it also works on Windows consoles; an unanswered reader thread is a
    daemon and nothing else reads stdin afterwards."""
    box = {}

    def read():
        with contextlib.suppress(EOFError, OSError):
            box["answer"] = input(prompt)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    return box.get("answer")


def _handle_unrecorded(fleet_dir, held, mode):
    """Files in the Smart Seeding directory that the manifest does not list (old-layout leftovers, fetches
    cut short before they were recorded). They always count against the budget; this decides whether they
    stay. mode "delete" removes them, "keep" leaves them for the operator to repair, and "ask" (the default)
    asks on a terminal -- Enter deletes -- and keeps them when there is no terminal, or no answer within
    ASK_SECONDS, so an unattended start never deletes anything."""
    found = unrecorded(fleet_dir, held.entries)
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
    if mode == "ask":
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
    if mode == "delete" and any(fleet_dir.glob(f"{STAGE}/*/files/*.torrent")):
        print("[pirateface] smart-seed: kept them; pf work --seed has a submitted model to move in. Run it once first")
        return
    if mode == "keep":
        print("[pirateface] smart-seed: kept them; they stay counted against the budget")
        return
    removed, freed = remove_unrecorded(fleet_dir, found)
    print(f"[pirateface] smart-seed: deleted {removed} unrecorded files, freeing {ui.gb(freed)}")


def _resume_held(fleet_dir, held, handles):
    """After a restart: add every held torrent back to the session so its files seed again.

    A clean stop leaves resume data beside the manifest. When every file that data names still has the same
    size and modification time, the torrent is re-added from it and libtorrent does not read the files again.
    Anything else is checked in the background, outside any stall timer, and _demote_unverified acts on the
    result. A torrent the site serves no .torrent for is added by magnet without waiting: once a peer sends
    its metadata, libtorrent checks the files on disk and seeds what verifies.
    """
    repos = {}
    for entry in held.entries:
        if not entry.partial and entry.infohash not in handles and on_disk(fleet_dir, entry):
            repos.setdefault(entry.infohash, entry.repo_id)
    added = trusted = 0
    for infohash, repo_id in repos.items():
        try:
            atp = _torrent_params(
                SimpleNamespace(infohash=infohash, repo_id=repo_id), torrent_file(fleet_dir, infohash)
            )
        except FetchError as e:
            print(f"[pirateface] smart-seed: {repo_id}: {e}; not re-added")
            continue
        ti = atp.ti
        if ti is not None:
            try:
                files_in(lt.bdecode(ti.info_section()))
            except Unsafe as e:
                print(f"[pirateface] smart-seed: {repo_id}: {e}; not re-added")
                continue
        atp.save_path = str(torrent_dir(fleet_dir, infohash))
        atp.flags |= lt.torrent_flags.default_dont_download
        # Resume data is folded in only after the .torrent is known, so its files can be matched first.
        # The returned params are read_resume_data's object, so its hash trees are added with the piece lists.
        resumed = attach_resume(atp, fleet_dir, infohash, held.entries)
        if resumed is not None:
            atp = resumed
            trusted += 1
        h = _get_session().add_torrent(atp)
        handles[infohash] = h
        added += 1
        if resumed is not None:
            note_verified(fleet_dir, {infohash: h})
    if added and trusted == added:
        print(f"[pirateface] smart-seed: re-added {added} held torrents from saved resume data")
    elif added and trusted:
        print(
            f"[pirateface] smart-seed: re-added {added} held torrents; "
            f"{trusted} from saved resume data, {added - trusted} being checked"
        )
    elif added:
        print(f"[pirateface] smart-seed: re-added {added} held torrents; libtorrent is checking their files")


def _file_indexes(ti):
    """{path: index} of a torrent's files, by the path the manifest names."""
    fs = ti.files()
    # A torrent of one file in a folder keeps the folder in what _relative returns.
    return {
        _relative(ti, i).removeprefix(f"{ti.name()}/" if fs.num_files() == 1 else ""): i for i in range(fs.num_files())
    }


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


def _demote_unverified(fleet_dir, held, handles):
    """Held files whose torrent finished its check without every byte of the file verified become partials, so
    the heartbeat and the plan stop counting them as held until they are whole again."""
    kept, checked = [], {infohash: _checked(h) for infohash, h in handles.items()}
    for entry in held.entries:
        short = not entry.partial and checked.get(entry.infohash, {}).get(entry.path) is False
        try:
            size = allocated_bytes(file_path(fleet_dir, entry)) if short else 0
        except OSError:  # a file gone: the prune on the next cycle handles it
            short = False
        kept.append(dataclasses.replace(entry, partial=True, size_bytes=size) if short else entry)
    held.entries = kept


def _evict(entry, fleet_dir, held, handles):
    """Delete one held file the plan named for eviction -- only files this command placed, only inside
    the Smart Seeding directory -- and stop seeding the torrent when its last file is gone."""
    held.entries.remove(entry)
    if on_disk(fleet_dir, entry):
        file_path(fleet_dir, entry).unlink()
        print(f"[pirateface] smart-seed: evicted {entry.repo_id} {entry.path} ({ui.gb(entry.size_bytes)})")
    if not any(other.infohash == entry.infohash for other in held.entries):
        discard_resume(fleet_dir, entry.infohash)
        handle = handles.pop(entry.infohash, None)
        if handle is not None:
            with contextlib.suppress(Exception):
                _get_session().remove_torrent(handle)


def _fetch(job, fleet_dir, held, handles, stats=None):
    """Download one model's missing files, then record them. A model whose bytes did not arrive keeps
    whatever files did: libtorrent re-checks them on the next attempt instead of starting over. Placed
    files are recorded complete; files with partial bytes on disk are recorded as partials so the
    disk budget counts them and they can be evicted like any other held file."""
    model = job.model
    try:
        name, placed = fetch_model(model, job.files, fleet_dir, handles)
        partials = ()
        failed = False
    except FetchError as e:
        if stats:
            stats.failed(e)
        print(f"[pirateface] smart-seed: {e}; its held files are kept, asking again later")
        failed = True
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
        partials = getattr(e, "partials", ())
    except (RuntimeError, TimeoutError, OSError) as e:
        if stats:
            stats.failed(e)
        print(f"[pirateface] smart-seed: {model.repo_id}: {e}; its held files are kept, asking again later")
        failed = True
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
        partials = getattr(e, "partials", ())
    if not name:
        _release_if_unheld(fleet_dir, model.infohash, held, handles)
        return
    for file in placed:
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
                size_bytes=file.size_bytes,
                partial=False,
            )
        )
    for file, actual in partials:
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
                size_bytes=actual,
                partial=True,
            )
        )
    if failed:
        _release_if_unheld(fleet_dir, model.infohash, held, handles)


def _release_if_unheld(fleet_dir, infohash, held, handles):
    """Drop a failed fetch's torrent from the session when nothing of it is held. A stalled handle otherwise stays
    for the life of the process with the merkle trees libtorrent allocated for it; the next fetch adds it again."""
    if any(entry.infohash == infohash for entry in held.entries):
        return
    discard_resume(fleet_dir, infohash)
    h = handles.pop(infohash, None)
    if h is not None:
        with contextlib.suppress(Exception):
            _get_session().remove_torrent(h)

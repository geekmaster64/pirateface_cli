"""pf smart-seed --build: between two plan checks, take queued models one at a time with pf work's own step and keep
them in the Smart Seeding directory while there is room. Without room a model is built and submitted all the same, and
none of its files are written to disk. Everything runs on the plan loop's thread, so only one thread changes the store."""

import contextlib
import hashlib
import math
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

from pirateface import ui
from pirateface._internal.skip import kept_files
from pirateface.client import api
from pirateface.config import API
from pirateface.fleet import store
from pirateface.fleet.node import node_id
from pirateface.seed.submit.helpers import hashing_threads
from pirateface.work import control, drain, keep, site, state
from pirateface.work.renewal import submission_wait
from pirateface.work.runner import LoopState, _spread, _step
from pirateface.work.runner.jobs import _release
from pirateface.work.source import CONNECTIONS

BUILD_SHARE = 0.25  # the most of --budget that built models may take: they are never removed automatically
HOLD_SECONDS = 2 * 3600  # how long downloads leave that share free after the last model that was kept
DEFAULT_MAX_BYTES = 500 << 30  # the site's own limit for a job when the request names none
EXIT_SECONDS = 4  # how long a stop waits for the answer to a job request: docker stop kills after 10


def _lane(args, fleet_dir):
    """The name of this node's lease and checkpoint. The site shows it, so it carries only a hash of the node id."""
    return args.name or "seed-" + hashlib.sha256(node_id(fleet_dir).encode()).hexdigest()[:8]


def work_options(args, name):
    """What pf work's step reads while --build runs. Defaults stay one thread and four connections."""
    connections = getattr(args, "connections", None)
    return SimpleNamespace(
        name=name,
        once=False,
        idle=300,
        connections=CONNECTIONS if connections is None else connections,
        hashing_threads=hashing_threads(getattr(args, "hashing_threads", None)),
    )


class _Keeper(keep.Keeper):
    """Keeps a job's files only within the share of the budget that built models may take."""

    def space(self):
        """(bytes this lane has staged, bytes the next job may take including those)."""
        self.finish()
        if self._submitted():  # it could not be moved in, so another job could not be kept
            return 0, 0
        staged, free, disk = self.room()
        folders = [store.torrent_dir(self.fleet_dir, ih) for ih in store.built_here(self.fleet_dir, self.held.entries)]
        folders.append(self.fleet_dir / store.STAGE)
        files = [path for folder in folders for path in folder.rglob("*") if path.is_file()]
        share = int(self.budget * BUILD_SHARE) - sum(map(store.allocated_bytes, files))
        return staged, min(share, free, disk) + staged

    def prepare(self, torrent_name, files, done, partial):
        if self.budget:
            super().prepare(torrent_name, files, done, partial)
        else:  # nothing is kept, and the startup line said so; a build that was to be kept goes on from its hashes
            self.keeping, self.torrent_name = False, torrent_name
            self._discard()

    def _check_room(self, size):
        need, space = size + api.MAX_TORRENT_BYTES, max(self.space()[1], 0)
        if need > space:
            self.give_up(f"it needs {ui.gb(need)} and built models have {ui.gb(space)} left")


class Builder:
    def __init__(self, args, key, fleet_dir, held, handles):
        self.key, self.name = key, _lane(args, fleet_dir)
        self.keeper = _Keeper(fleet_dir, held, args.budget, self.name)
        self.keeper.handles = handles
        self.max_size = None if args.max_size is None else args.max_size * 1024**3  # 0: any size
        self.max_rate = args.max_down  # already in bytes per second
        self.options = work_options(args, self.name)
        self.locked = getattr(args, "name_locked", False)  # the runner holds the checkpoint's lock already
        self.claims = contextlib.ExitStack()
        self.requested = None  # says whether a drain was requested, once this lane's checkpoint is locked
        self.loop = None  # None: read the saved lease first
        self.leased = None  # the job whose lease may still be open
        self.hold_until = time.monotonic() + HOLD_SECONDS
        self.ready = 0.0  # when the next job may be asked for
        self.said = None

    def _say(self, message, file=None):
        if message != self.said:
            print(message, file=file)
        self.said = message

    def _claim(self):
        """Lock this lane's checkpoint. Another process with the same --name may have it: downloads go on meanwhile."""
        if self.requested is None:
            try:
                if not self.locked:
                    self.claims.enter_context(state.lock(self.name))
            except state.CheckpointLocked:
                self._say(f"[pirateface] smart-seed: not building: another pf process uses the name {self.name}")
                return False
            self.claims.enter_context(control.running(self.name))  # the work step publishes its phase there
            self.requested = self.claims.enter_context(drain.running(self.name))
        if self.loop is None:
            saved = state.load(self.name)
            self.leased = saved["job"] if saved else self.leased
            if saved and self.max_size and not saved.get("submission"):
                size = sum(f.get("size") or 0 for f in kept_files(saved["job"]["files"]))
                if size > self.max_size:
                    self._say(f"[pirateface] smart-seed: giving back {saved['job']['repoId']}: it is over --max-size")
                    self._give_back()
                    saved = state.load(self.name)  # still there when the site did not take it back
            self.loop = LoopState(saved)
        return True

    def _post(self, path, key, body, timeout=120):
        """site.request, noting which lease is open."""
        if path == "/api/work/lease" and "leaseId" not in body:
            return self._ask(path, key, body, timeout)
        status, answer = site.request(path, key, body, timeout)
        if (path == "/api/work/complete" or body.get("release")) and not site.transient(status):
            self.leased = None
        return status, answer

    def _ask(self, *request):
        """Ask for a job. A stop meanwhile still waits briefly for the answer: only it names the lease to give back."""

        def ask():
            answers.append(site.request(*request))
            if answers[0][0] == 200:
                self.leased = answers[0][1]

        answers = []
        asking = threading.Thread(target=ask, daemon=True)
        asking.start()
        try:
            asking.join()
        except KeyboardInterrupt:
            asking.join(EXIT_SECONDS)
            raise
        return answers[0]

    def _post_briefly(self, path, key, body, timeout):
        return self._post(path, key, body, min(timeout, 2))

    def _give_back(self):
        """Release the open lease and keep the progress. A submission without an answer keeps its lease to be resent."""
        with contextlib.suppress(OSError):
            saved = state.load(self.name)
            waiting = saved and saved.get("submission")
            for _ in range(2):  # once more when the site is briefly down, without holding up the exit
                if self.leased and not waiting and _release(self.key, self.leased, post=self._post_briefly):
                    state.clear(self.name, files=False)

    def reserve(self):
        """Bytes new downloads must leave free for builds: none once no model was kept for a while."""
        staged, space = self.keeper.space()
        return space - staged if time.monotonic() < self.hold_until and space > api.MAX_TORRENT_BYTES else 0

    def wait(self, seconds):
        """Take jobs until the next plan check is due. A build that is running is finished first."""
        due = time.monotonic() + seconds
        while (now := time.monotonic()) < due:
            pending = None
            if now >= self.ready:
                try:
                    pause, pending = self._turn()
                except (Exception, SystemExit) as e:  # pf work would stop here: this node goes on seeding
                    self.loop, pause = None, None
                    self._say(f"[pirateface] smart-seed: no more builds until the next plan check: {e}", sys.stderr)
                now = time.monotonic()
                self.ready = max(due, now) if pause is None else now + pause
            nap = max(min(self.ready, due) - now, 0)
            with submission_wait(self.key, pending, self.name, self._post):
                if self.requested is None or self.requested():
                    time.sleep(nap)
                else:
                    drain.wait(math.ceil(nap), self.requested)  # returns early on a drain, to say so at once

    def _turn(self):
        """Take or resume one job. Returns (seconds to pause, or None until the next plan check; the finished
        submission whose lease must be renewed meanwhile)."""
        if not self._claim():
            return None, None
        pending = self.loop.pending
        if not pending and self.requested():
            self._say("Drained. No new job will be claimed.")
            return None, None
        room = self.keeper.space()[1] - api.MAX_TORRENT_BYTES  # the .torrent is saved beside the files
        limit = DEFAULT_MAX_BYTES if self.max_size is None else self.max_size or math.inf
        outcome = None
        if not pending and 0 < room < limit:
            outcome = self._work(room)  # a job that can be kept comes first
        if outcome is None or control.current.get().phase == "idle":
            # A finished submission is only sent again, so no limit may drop it.
            outcome = self._work(None if pending and pending.get("submission") else self.max_size)
        self.loop = outcome.state
        if outcome.message:
            self._say(outcome.message, sys.stderr if outcome.stderr else None)
        if outcome.sleep is None:
            self.said = None
            if self.keeper.keeping:
                self.hold_until = time.monotonic() + HOLD_SECONDS
            return 0, None
        pause = _spread(outcome.sleep) if outcome.spread else outcome.sleep
        return pause, outcome.state.pending if outcome.renew_submission else None

    def _work(self, max_bytes):
        """One step of pf work, asking for a job of at most max_bytes."""
        try:
            trackers = api.trackers(self.key)
            return _step(
                self.options, self.loop, self.key, trackers, max_bytes, self.max_rate, post=self._post, keep=self.keeper
            )
        finally:
            self.keeper.tidy()


@contextlib.contextmanager
def opened(args, key, fleet_dir, held, handles):
    """The Builder for this run. On the way out it gives back a lease that is still open."""
    builder = Builder(args, key, fleet_dir, held, handles)
    print(
        "[pirateface] smart-seed: --build is on: this node also builds queued models from Hugging Face and submits "
        f"them to Pirate Face under your account, as {builder.name}. Terms: {API}/terms#model-torrent-submissions"
    )
    terminated = []

    def stop(signum, _frame):
        terminated.append(signum)
        if len(terminated) == 1:  # a repeat must not cut the way out short
            raise KeyboardInterrupt  # the way out that Ctrl-C takes

    before = signal.signal(signal.SIGTERM, stop)
    try:
        with builder.claims:
            try:
                builder._claim()
                builder.keeper.adopt()
            except OSError as e:
                sys.exit(f"error: could not start building: {e}")
            try:
                yield builder
            finally:
                builder._give_back()
    finally:
        signal.signal(signal.SIGTERM, before)
        if terminated:
            os.kill(os.getpid(), signal.SIGTERM)  # end as a stopped process does without --build

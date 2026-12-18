"""pf work: the loop. Takes a job, builds it, submits it; --once takes one job and exits."""

import random
import sys
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import partial
from typing import Any

from pirateface.client import api
from pirateface.config import API
from pirateface.seed import user
from pirateface.work import checkpoint, site, state
from pirateface.work.errors import LeaseHeld, Oversize, WorkError, WorkUnreachable
from pirateface.work.runner.jobs import _resume_once, _work_once

WORK_BACKOFF_MIN = 30  # the first pause after a failed lease poll or a failed job; doubles to the cap
WORK_BACKOFF_MAX = 300  # cap for a failed poll or job; a lease the account still holds waits longer (LeaseHeld)
# The same +/- 25% as the smart-seed plan poll. Applied to the real clock only, and only to these
# failure pauses: a lease still held has to wait out its full lapse, and the idle interval is the
# caller's. Workers that reach the same cap otherwise wake together, and the first to poll takes the
# site's next Hugging Face allowance.
JITTER = 0.25
# The site drops a lease after 10 minutes without a renewal, which is the number its own recovery message states.
# Waiting past that, in one go, is the only pause a client can guarantee clears a lease it cannot release; see
# LeaseHeld for why it cannot release it. Against another worker it buys nothing but a polite retry cadence.
LEASE_HELD_PAUSE = 660


@dataclass(frozen=True)
class Backoff:
    """The pause both failure arms share. A site answer resets it; a failure doubles it up to the cap."""

    seconds: int = WORK_BACKOFF_MIN

    def reset(self) -> "Backoff":
        return Backoff(WORK_BACKOFF_MIN)

    def escalate(self) -> "Backoff":
        return Backoff(min(self.seconds * 2, WORK_BACKOFF_MAX))


@dataclass(frozen=True)
class LoopState:
    """Everything the loop carries between iterations."""

    pending: dict[str, Any] | None = None  # saved checkpoint to resume, or None to ask for a new job
    backoff: Backoff = field(default_factory=Backoff)


class NextAction(Enum):
    """What the loop does after a poll."""

    RETRY = auto()  # go back to the top of the loop
    EXIT = auto()  # return the exit code carried by the outcome


@dataclass(frozen=True)
class Outcome:
    """Typed verdict of one iteration of the loop; fields are only meaningful for the action shown."""

    action: NextAction
    state: LoopState
    message: str | None = None  # line to print before acting
    exit_code: int | None = None  # exit code when action is EXIT
    sleep: float | None = None  # seconds to sleep before acting; the schedule, before the clock spreads it
    spread: bool = False  # the real clock waits this pause +/- JITTER; a caller-supplied sleep sees the schedule
    stderr: bool = False  # True prints the message to stderr


def _spread(seconds):
    """The scheduled pause, moved by up to JITTER either way. A whole number of seconds, and never zero
    when the schedule is not: the idle wait counts seconds one by one so a drain can cut it short."""
    return max(1, round(seconds * random.uniform(1 - JITTER, 1 + JITTER)))


def _consent():
    print(f"""
==> pf work: you build the torrent for one queued model at a time. Its files are streamed from
    Hugging Face through memory; no model bytes are written to disk. Their hashes and progress are saved
    in a private checkpoint so an interrupted run can resume. Parallel jobs and jobs without resumable
    hashing save progress at file boundaries. Checkpoints have no size limit.
    Block proofs may also use a temporary file. The torrent is listed on Pirate Face under your
    account. Verified work earns points: see {API}/how-it-works.
    Terms: {API}/terms#model-torrent-submissions""")
    if not user.YES and user.ask("    Type yes to start: ") != "yes":
        raise user.SeedError("not started")


def run(args, *, post=None, sleep=None, trackers_of=None):
    """Run the loop. post, sleep and trackers_of are the three things a test needs to hold: every site call the
    loop itself makes goes through post(path, key, body, timeout), every pause goes through sleep(seconds), and
    the tracker list comes from trackers_of(key) instead of a request. The defaults are what production uses, so
    passing none of them changes nothing. They are resolved at call time rather than bound as defaults, so a test
    that patches api.trackers or site.request still sees its patch.

    What the seam does not cover: once a job is leased, its heartbeat (renewal.Lease), the build and the block
    proofs call the API directly, so a test that scripts a 200 job would still reach the network. The cases in
    tests/runner.py stop at the poll boundary for that reason."""
    post = site.request if post is None else post
    # A caller-supplied sleep records the schedule. The real clock spreads failure pauses; lease-lapse
    # and idle waits stay exact because their Outcome.spread is false. sleep itself is left as given:
    # None selects the drain-aware idle wait, and a test's function is both waits.
    clock = sleep is None
    trackers_of = api.trackers if trackers_of is None else trackers_of
    user.YES = args.yes
    try:
        key = user.load_key()
        _consent()
    except user.SeedError as e:
        sys.exit(f"error: {e}")
    if args.clear_progress:
        try:
            checkpoint.clear_files(args.name)
        except OSError as e:
            sys.exit(f"error: could not remove progress checkpoint: {e}")
        print("Discarded saved progress hashes for this worker; the saved lease was not changed.")
    trackers = trackers_of(key)
    max_bytes = None if args.max_size is None else args.max_size * 1024**3
    max_download_rate = None if args.max_download_rate is None else args.max_download_rate * 1_000_000
    try:
        with state.lock(args.name):
            return _run_locked(args, key, trackers, max_bytes, max_download_rate, post=post, sleep=sleep, clock=clock)
    except state.CheckpointLocked:
        label = args.name or "default"
        sys.exit(f"error: worker {label} already has an active checkpoint lock; stop it or choose another --name")


def _step(args, loop, key, trackers, max_bytes, max_download_rate, *, post):
    """Run one poll and turn its result into the next typed verdict. Exits via sys.exit on the failure paths
    exactly as the loop always has; the loop owns the sleep and the print."""
    backoff = loop.backoff
    try:
        if loop.pending:
            listed = _resume_once(
                key,
                trackers,
                args.name,
                loop.pending,
                max_bytes,
                max_download_rate,
                args.connections,
                threads=args.hashing_threads,
                post=post,
            )
            if listed is None:
                # The site answered, so the site is not unreachable: this saved lease cannot be kept
                # (expired, refused, or not renewable). Reset the pause before asking for the next job.
                return Outcome(NextAction.RETRY, LoopState(None, backoff.reset()))
            loop = LoopState(None, backoff)
        else:
            listed = _work_once(
                key,
                trackers,
                args.name,
                max_bytes,
                max_download_rate,
                args.connections,
                threads=args.hashing_threads,
                post=post,
            )
    except LeaseHeld as e:
        if args.once:
            sys.exit(f"error: {e}")
        # A lease poll may count as activity, so retrying inside the lapse can hold the lease open forever: wait
        # it out in one go, sending nothing, so the next poll cannot refresh it. There is no lease checkpoint to
        # carry here: one present at startup is resumed before the loop, so this arm only ever runs without one.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.reset()),
            message=f"error: {e}. Asking again in {LEASE_HELD_PAUSE} s.",
            sleep=LEASE_HELD_PAUSE,
            stderr=True,
        )
    except (WorkUnreachable, Oversize) as e:
        try:
            pending = state.load(args.name)
        except OSError as state_error:
            sys.exit(f"error: {state_error}")
        if args.once:
            sys.exit(f"error: {e}")
        # None is a failed job: the site is down or busy, this lane still holds a lease, or the site offered
        # a row this run won't take. Pause and ask again, doubling up to the cap.
        return Outcome(
            NextAction.RETRY,
            LoopState(pending, backoff.escalate()),
            message=f"error: {e}. Checking again in about {backoff.seconds} s.",
            sleep=backoff.seconds,
            spread=True,
            stderr=True,
        )
    except (OSError, RuntimeError) as e:
        # A local failure (disk full, unreadable files): the lease is already released, the checkpoint is
        # kept; a traceback would only hide the cause. Run `pf work` again once the machine is back.
        sys.exit(f"error: {e}")
    except WorkError as e:
        if args.once:
            sys.exit(f"error: {e}")
        # The lease is cleared and given back on a best-effort release, so the site may offer the same
        # row again at once. Pause before asking, the way the Oversize arm above already does: retrying
        # at once only spins. Both arms share `backoff`, so failures of either kind escalate together.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.escalate()),
            message=f"error: {e}. Taking the next job in about {backoff.seconds} s.",
            sleep=backoff.seconds,
            spread=True,
            stderr=True,
        )
    except user.SeedError as e:
        sys.exit(
            f"error: {e}. The lease lapses after 10 minutes without renewal; the request then returns to the queue."
        )
    if listed is None:
        if args.once:
            return Outcome(
                NextAction.EXIT, LoopState(None, backoff.reset()), message="No work is queued right now.", exit_code=0
            )
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.reset()),
            message=f"Nothing queued. Checking again in {args.idle} s.",
            sleep=args.idle,
        )
    if listed is False:
        if args.once:
            return Outcome(NextAction.EXIT, LoopState(None, backoff.reset()), exit_code=1)
        # A clean run that did not list the job (a refused complete, an expired saved lease): the site
        # answered, so the pause resets only on a listed job. Pause before asking for the next job.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.escalate()),
            message=f"Job not listed. Taking the next job in about {backoff.seconds} s.",
            sleep=backoff.seconds,
            spread=True,
            stderr=True,
        )
    # A listed job answered the site: the pause resets.
    if args.once:
        return Outcome(NextAction.EXIT, LoopState(None, backoff.reset()), exit_code=0)
    return Outcome(NextAction.RETRY, LoopState(None, backoff.reset()))


def _run_locked(args, key, trackers, max_bytes, max_download_rate, *, post, sleep, clock):
    from pirateface.work import drain

    try:
        with drain.running(args.name) as requested:
            idle = partial(drain.wait, requested=requested) if sleep is None else sleep
            retry = time.sleep if sleep is None else sleep
            return _loop(args, key, trackers, max_bytes, max_download_rate, post, idle, retry, requested, clock)
    except OSError as e:
        sys.exit(f"error: {e}")


def _loop(args, key, trackers, max_bytes, max_download_rate, post, idle, retry, requested, clock):
    loop = LoopState(pending=state.load(args.name))
    while True:
        if not loop.pending and requested():
            print("Drained. No new job will be claimed.")
            return 0
        outcome = _step(args, loop, key, trackers, max_bytes, max_download_rate, post=post)
        sleep = retry if outcome.state.pending else idle
        if outcome.message:
            print(outcome.message, file=sys.stderr if outcome.stderr else None)
        if outcome.sleep is not None:
            wait = _spread(outcome.sleep) if clock and outcome.spread else outcome.sleep
            sleep(wait)
        if outcome.action is NextAction.EXIT:
            return outcome.exit_code
        loop = outcome.state

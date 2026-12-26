"""pf work: the loop. Takes a job, builds it, submits it; --once takes one job and exits."""

import contextlib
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
from pirateface.work import checkpoint, control, site, state
from pirateface.work.errors import LeaseHeld, Oversize, WorkError, WorkUnreachable
from pirateface.work.renewal import submission_wait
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
    renew_submission: bool = False  # a deliberate wait for a lease to lapse must never refresh it


def _spread(seconds):
    """The scheduled pause, moved by up to JITTER either way. A whole number of seconds, and never zero
    when the schedule is not: the idle wait counts seconds one by one so a drain can cut it short."""
    return max(1, round(seconds * random.uniform(1 - JITTER, 1 + JITTER)))


def _consent(seeding=False):
    kept = (
        "through memory and kept in the Smart Seeding directory within --budget"
        if seeding
        else "through memory; no model bytes are written to disk"
    )
    print(f"""
==> pf work: you build the torrent for one queued model at a time. Its files are streamed from
    Hugging Face {kept}. Their hashes and progress are saved
    in a private checkpoint so an interrupted run can resume. Parallel jobs and jobs without resumable
    hashing save progress at file boundaries. Checkpoints have no size limit.
    Block proofs may also use a temporary file. The torrent is listed on Pirate Face under your
    account. Verified work earns points: see {API}/how-it-works.
    Terms: {API}/terms#model-torrent-submissions""")
    if not user.YES and user.ask("    Type yes to start: ") != "yes":
        raise user.SeedError("not started")


def run(args, *, post=None, sleep=None, trackers_of=None, events=None):
    """Run the loop. post, sleep and trackers_of are the three things a test needs to hold: every site call the
    loop itself makes goes through post(path, key, body, timeout), every pause goes through sleep(seconds), and
    the tracker list comes from trackers_of(key) instead of a request. The defaults are what production uses, so
    passing none of them changes nothing. They are resolved at call time rather than bound as defaults, so a test
    that patches api.trackers or site.request still sees its patch.

    A leased job's Hub reads, block proofs and public listing lookup still use the network."""
    post = site.request if post is None else post
    # A caller-supplied sleep records the schedule. The real clock spreads failure pauses; lease-lapse
    # and idle waits stay exact because their Outcome.spread is false. sleep itself is left as given:
    # None selects the drain-aware idle wait, and a test's function is both waits.
    clock = sleep is None
    trackers_of = api.trackers if trackers_of is None else trackers_of
    user.YES = args.yes
    try:
        key = user.load_key()
        _consent(getattr(args, "seed", False))
    except user.SeedError as e:
        sys.exit(f"error: {e}")
    trackers = trackers_of(key)
    max_bytes = None if args.max_size is None else args.max_size * 1024**3
    max_download_rate = None if args.max_download_rate is None else args.max_download_rate * 1_000_000
    try:
        with state.lock(args.name):
            if args.clear_progress:
                try:
                    checkpoint.clear_files(args.name)
                except OSError as e:
                    sys.exit(f"error: could not remove progress checkpoint: {e}")
                print("Discarded saved progress hashes for this worker; the saved lease was not changed.")
            with control.running(args.name, events), _keeper(args) as keep:
                return _run_locked(
                    args, key, trackers, max_bytes, max_download_rate, post=post, sleep=sleep, clock=clock, keep=keep
                )
    except WorkError as e:
        sys.exit(f"error: {e}")
    except state.CheckpointLocked:
        label = args.name or "default"
        sys.exit(f"error: worker {label} already has an active checkpoint lock; stop it or choose another --name")


def _keeper(args):
    """What keeps and seeds the built files with --seed, else None. Imported only then: it opens a libtorrent session."""
    if not getattr(args, "seed", False):
        return contextlib.nullcontext()
    from pirateface.work import keep

    return keep.opened(args)


def _step(args, loop, key, trackers, max_bytes, max_download_rate, *, post, keep=None):
    """Run one poll. Let --once failures reach the status writer before converting them to CLI exits."""
    backoff = loop.backoff
    lane = control.current.get()
    try:
        if loop.pending:
            result = _resume_once(
                key,
                trackers,
                args.name,
                loop.pending,
                max_bytes,
                max_download_rate,
                args.connections,
                threads=args.hashing_threads,
                post=post,
                keep=keep,
            )
            if result is None:
                # The site answered, so the site is not unreachable: this saved lease cannot be kept
                # (expired, refused, or not renewable). Reset the pause before asking for the next job.
                return Outcome(NextAction.RETRY, LoopState(None, backoff.reset()))
        else:
            result = _work_once(
                key,
                trackers,
                args.name,
                max_bytes,
                max_download_rate,
                args.connections,
                threads=args.hashing_threads,
                post=post,
                keep=keep,
            )
    except (WorkError, OSError, RuntimeError, user.SeedError) as e:
        if args.once and isinstance(e, WorkError):
            raise
        outcome = _failure(args, backoff, e)
        lane.failure(e, delay=outcome.sleep)
        return outcome
    return _result(args, lane, backoff, result)


def _failure(args, backoff, e):
    if isinstance(e, LeaseHeld):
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
    if isinstance(e, (WorkUnreachable, Oversize)):
        pending = state.load(args.name)
        # None is a failed job: the site is down or busy, this lane still holds a lease, or the site offered
        # a row this run won't take. Pause and ask again, doubling up to the cap.
        # Renewing sooner could keep an inaccessible repo leased indefinitely if release keeps failing.
        lapse = isinstance(e, WorkUnreachable) and e.allow_lapse
        pause = LEASE_HELD_PAUSE if lapse else backoff.seconds
        message = (
            f"error: {e}. Checking again in {pause} s." if lapse else f"error: {e}. Checking again in about {pause} s."
        )
        return Outcome(
            NextAction.RETRY,
            LoopState(pending, backoff.escalate()),
            message=message,
            sleep=pause,
            spread=not lapse,
            renew_submission=not lapse,
            stderr=True,
        )
    if isinstance(e, (OSError, RuntimeError)):
        # A local failure (disk full, unreadable files): the lease is already released, the checkpoint is
        # kept; a traceback would only hide the cause. Run `pf work` again once the machine is back.
        sys.exit(f"error: {e}")
    if isinstance(e, WorkError):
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
    sys.exit(f"error: {e}. The lease lapses after 10 minutes without renewal; the request then returns to the queue.")


def _result(args, lane, backoff, result):
    if result is None:
        lane.publish("idle", delay=None if args.once else args.idle)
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
    unlisted = result.phase in ("refused", "unconfirmed")
    delay = backoff.seconds if unlisted and not args.once else None
    lane.publish(result.phase, lane.repo, delay=delay, status=result.http_status)
    if unlisted:
        if args.once:
            return Outcome(NextAction.EXIT, LoopState(None, backoff.reset()), exit_code=1)
        # The worker got no confirmation. Pause before asking for the next job.
        return Outcome(
            NextAction.RETRY,
            LoopState(None, backoff.escalate()),
            message=f"Listing not confirmed. Taking the next job in about {backoff.seconds} s.",
            sleep=backoff.seconds,
            spread=True,
            stderr=True,
        )
    if args.once:
        return Outcome(NextAction.EXIT, LoopState(None, backoff.reset()), exit_code=0)
    return Outcome(NextAction.RETRY, LoopState(None, backoff.reset()))


def _run_locked(args, key, trackers, max_bytes, max_download_rate, *, post, sleep, clock, keep=None):
    from pirateface.work import drain

    try:
        with drain.running(args.name) as requested:
            idle = partial(drain.wait, requested=requested) if sleep is None else sleep
            retry = time.sleep if sleep is None else sleep
            return _loop(args, key, trackers, max_bytes, max_download_rate, post, idle, retry, requested, clock, keep)
    except OSError as e:
        sys.exit(f"error: {e}")


def _loop(args, key, trackers, max_bytes, max_download_rate, post, idle, retry, requested, clock, keep):
    loop = LoopState(pending=state.load(args.name))
    while True:
        if not loop.pending and requested():
            print("Drained. No new job will be claimed.")
            return 0
        try:
            outcome = _step(args, loop, key, trackers, max_bytes, max_download_rate, post=post, keep=keep)
        finally:
            if keep is not None:
                keep.tidy()
        sleep = retry if outcome.state.pending else idle
        if outcome.message:
            print(outcome.message, file=sys.stderr if outcome.stderr else None)
        if outcome.sleep is not None:
            wait = _spread(outcome.sleep) if clock and outcome.spread else outcome.sleep
            pending = outcome.state.pending if outcome.renew_submission else None
            with submission_wait(key, pending, args.name, post):
                sleep(wait)
        if outcome.action is NextAction.EXIT:
            return outcome.exit_code
        loop = outcome.state

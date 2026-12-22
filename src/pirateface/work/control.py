"""Local worker status. Only the runner writes status, under the lane lock."""

import json
import os
import re
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import InitVar, asdict, dataclass, field
from typing import TextIO

from pirateface.work import checkpoint, state
from pirateface.work.errors import LeaseHeld, Oversize, WorkError, WorkUnreachable

SCHEMA = 1
_REPO = re.compile(r"[\w.-]{1,96}/[\w.-]{1,96}", re.ASCII)
_ERRORS = {LeaseHeld: "lease_held", Oversize: "oversize", WorkUnreachable: "unreachable"}
current = ContextVar("worker_status")


@dataclass
class Lane:
    name: str | None
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    phase: str = "starting"
    repo: str | None = None
    last_result: str | None = None
    last_repo: str | None = None
    retry_seconds: int | None = None
    error: str | None = None
    updated_at: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    retries: int = 0
    http_status: int | None = None
    stream: InitVar[TextIO | None] = None

    def __post_init__(self, stream):
        self.events = stream

    @property
    def live_path(self):
        return checkpoint._path(self.name, f"live-{self.run_id}", ".lock")

    def publish(self, phase, repo=None, *, delay=None, error=None, status=None):
        if phase == "polling":
            self.bytes_done = self.bytes_total = 0
        if phase in ("idle", "listed", "pending"):
            self.retries = 0
        if phase == "retrying" or (phase in ("refused", "unconfirmed") and delay is not None):
            self.retries += 1
        self.http_status = status
        self.phase = phase
        self.repo = repo if isinstance(repo, str) and _REPO.fullmatch(repo) else None
        if phase in ("listed", "pending", "refused", "unconfirmed"):
            self.last_result, self.last_repo = phase, self.repo
        self.retry_seconds = delay
        self.error = error
        self.updated_at = int(time.time())
        data = asdict(self)
        try:
            checkpoint._write(checkpoint._path(self.name, "status"), data)
        except OSError as e:
            # Observability failures must not turn an accepted submission into another POST.
            print(f"Could not save worker status: {e}", file=sys.stderr)
        if self.events is not None:
            data.pop("run_id")
            try:
                print(json.dumps({"schema": SCHEMA, **data}), file=self.events, flush=True)
            except (OSError, ValueError) as e:
                # Prevent a second flush of a broken stdout pipe at interpreter shutdown.
                with suppress(OSError, ValueError):
                    self.events.close()
                self.events = None
                print(f"Worker event output disabled: {e}", file=sys.stderr)

    def failure(self, exc, *, delay=None):
        self.publish(
            "failed" if delay is None else "retrying",
            self.repo,
            delay=delay,
            error=_ERRORS.get(type(exc), "work_failed"),
            status=exc.status if isinstance(exc, WorkError) else None,
        )

    def progress(self, done, total):
        self.bytes_done, self.bytes_total = done, total
        if time.time() - self.updated_at >= 10:
            self.publish(self.phase, self.repo)


def _remove_live(path):
    with suppress(OSError):
        path.unlink()


@contextmanager
def running(name, events=None):
    lane = Lane(name, stream=events)
    # The checkpoint lock excludes other writers. Remove a marker left by a killed run.
    previous = _snapshot(name)
    if previous:
        _remove_live(previous.live_path)
    # Publish the run ID only after locking its private file. Readers never touch the checkpoint lock.
    with ExitStack() as stack:
        stack.callback(_remove_live, lane.live_path)
        try:
            stack.enter_context(state.lock_file(lane.live_path))
        except (OSError, state.CheckpointLocked) as e:
            print(f"Could not mark worker as running: {e}", file=sys.stderr)
        lane.publish("starting")
        token = current.set(lane)
        try:
            yield lane
        except (WorkError, SystemExit) as e:
            lane.failure(e)
            raise
        finally:
            current.reset(token)


def _active(lane):
    try:
        with lane.live_path.open("rb", buffering=0) as live:
            try:
                if os.name == "nt":
                    # Windows byte-range locks prevent reads of the locked byte.
                    live.read(1)
                else:
                    import fcntl

                    fcntl.flock(live, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError):
                return True
    except FileNotFoundError:
        pass
    return False


def _read(path):
    try:
        with path.open("rb") as stream:
            return json.loads(stream.read(4096))
    except (OSError, ValueError, RecursionError):
        return None


def _snapshot(name):
    data = _read(checkpoint._path(name, "status"))
    if not isinstance(data, dict) or data.get("name") != name or "run_id" not in data or "stream" in data:
        return None
    try:
        lane = Lane(**data)
    except TypeError:
        return None
    if not isinstance(lane.run_id, str) or not re.fullmatch("[a-f0-9]{32}", lane.run_id):
        return None
    if any(
        type(value) is not int or not 0 <= value < 2**64
        for value in (lane.bytes_done, lane.bytes_total, lane.retries, lane.updated_at)
    ):
        return None
    if any(value is not None and type(value) is not int for value in (lane.retry_seconds, lane.http_status)):
        return None
    if any(
        value is not None and (not isinstance(value, str) or not _REPO.fullmatch(value))
        for value in (lane.repo, lane.last_repo)
    ):
        return None
    if any(
        value is not None and (not isinstance(value, str) or not re.fullmatch("[a-z_]+", value))
        for value in (lane.phase, lane.last_result, lane.error)
    ):
        return None
    return lane


def _rows(selected):
    for path in sorted(checkpoint.STATE_FILE.parent.glob("work-status*.json")):
        match = re.fullmatch(r"work-status(?:-([A-Za-z0-9._-]{1,24}))?\.json", path.name)
        if not match or (selected is not None and match[1] != selected):
            continue
        if not (lane := _snapshot(match[1])):
            continue
        row = asdict(lane)
        row.pop("run_id")
        yield dict(row, active=_active(lane))


def _summary(row):
    status = "running" if row["active"] else "stopped"
    parts = [row["name"] or "(unnamed)", status, row["phase"], row["repo"], row["error"]]
    if row["bytes_total"]:
        parts.append(f"{row['bytes_done'] / row['bytes_total']:.1%}")
    if row["http_status"]:
        parts.append(f"HTTP {row['http_status']}")
    if row["retries"]:
        parts.append(f"retries {row['retries']}")
    if row["active"] and row["retry_seconds"] is not None:
        parts.append(f"retry delay {row['retry_seconds']} s")
    if row["last_result"] and row["last_result"] != row["phase"]:
        parts.extend(["last:", row["last_result"], row["last_repo"]])
    return "  ".join(str(part) for part in parts if part)


def run(args):
    rows = list(_rows(args.name))
    if args.json:
        print(json.dumps({"schema": SCHEMA, "lanes": rows}))
    elif not rows:
        print("No local workers.")
    else:
        for row in rows:
            print(_summary(row))
    return 0

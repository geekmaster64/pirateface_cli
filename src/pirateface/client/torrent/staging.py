"""Per-process torrent staging: locked dirs, cleanup at exit and stale sweep."""

import contextlib
import os
import re
import shutil
import socket
import threading
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_state = {}  # (pid, normalized cache root) -> (stage dir, lock fd, lock path)
_state_lock = threading.Lock()


def _try_lock(fd):
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        return msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _close(fd):
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)


def _drop(stage, fd, lock_path):
    shutil.rmtree(stage, ignore_errors=True)
    _close(fd)
    if not stage.exists():
        with contextlib.suppress(OSError):
            lock_path.unlink(missing_ok=True)


def _scan(downloads, host, own=None, pattern=r"(?s)stage-.*"):
    entries = []
    with contextlib.suppress(OSError):
        entries = sorted(downloads.iterdir())
    for entry in entries:
        if entry.name == own or not re.fullmatch(pattern, entry.name) or not entry.is_dir():
            continue
        lock_path = downloads / f".{entry.name}.lock"
        fd = None
        try:
            if lock_path.read_bytes().decode("utf-8", "replace").split("\n", 1)[0].strip() != host:
                continue
            fd = os.open(lock_path, os.O_RDWR)
            _try_lock(fd)
            if entry.is_dir() and lock_path.exists():
                yield entry, fd, lock_path
            else:
                _close(fd)
        except (OSError, UnicodeError):
            _close(fd)


def stage_dir(cache_dir):
    downloads = Path(cache_dir).resolve() / "downloads"
    key = (os.getpid(), str(downloads.parent))
    with _state_lock:
        if key in _state:
            return _state[key][0]
        downloads.mkdir(parents=True, exist_ok=True)
        host = socket.gethostname()
        if (state := next(_scan(downloads, host, pattern=r"stage-[0-9a-f]{32}"), None)) is None:
            stage = downloads / f"stage-{os.urandom(16).hex()}"
            lock_path = downloads / f".{stage.name}.lock"
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, f"{host}\n".encode())
                with contextlib.suppress(OSError):
                    _try_lock(fd)  # lockless filesystem: stay unlocked; sweep skips our name
                stage.mkdir()
            except BaseException:
                _close(fd)
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)
                raise
            state = (stage, fd, lock_path)
        return _state.setdefault(key, state)[0]


def sweep(cache_dir):
    downloads = Path(cache_dir).resolve() / "downloads"
    with _state_lock:
        own = _state.get((os.getpid(), str(downloads.parent)))
    for entry, fd, lock_path in _scan(downloads, socket.gethostname(), own=own and own[0].name):
        _drop(entry, fd, lock_path)


def cleanup(cache_dir):
    with _state_lock:
        state = _state.pop((os.getpid(), str(Path(cache_dir).resolve())), None)
    if state is not None:
        _drop(*state)

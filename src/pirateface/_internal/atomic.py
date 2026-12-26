"""One way to write a file atomically: a temp file in the same folder, then a rename."""

import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

REPLACE_SECONDS = 2


def _replace(tmp, dest):
    """Rename tmp to dest. Windows refuses that while another program has one of them open, as a virus scanner or
    `pf status` does for a moment: try again for up to REPLACE_SECONDS."""
    deadline = time.monotonic() + REPLACE_SECONDS
    while True:
        try:
            return tmp.replace(dest)
        except PermissionError:
            if time.monotonic() > deadline:
                raise
        time.sleep(0.05)


@contextmanager
def _temp_dest(dest):
    """Yield the temp file path for dest (same folder, unique per write); replace it with dest on success.

    Any failure before the rename removes the temp file, so a crash or a full disk leaves no half-written
    file behind.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{uuid.uuid4().hex}.part")
    try:
        yield tmp
        _replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_bytes(path, data, mode=None):
    """Write bytes to path atomically, so a crash or a full disk leaves no half-written file behind.

    mode: the temp file's permission bits (e.g. 0o600 for a file readable by this user only); None keeps the
    default umask.
    """
    with _temp_dest(path) as tmp:
        if mode is None:
            tmp.write_bytes(data)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "wb") as f:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, mode)
                f.write(data)


def copy_file(src, dest):
    """Copy a file into place atomically: a temp file in dest's folder, then a rename.

    The temp name is unique per call, so concurrent copies cannot share one; a failure removes the temp file,
    so a crash or a full disk leaves no half-written file behind.
    """
    with _temp_dest(dest) as tmp:
        shutil.copyfile(src, tmp)

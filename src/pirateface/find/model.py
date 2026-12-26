"""sha256 -> listed model lookup: what does this file hash to, and which listed models hold it?

The site indexes listed uploads by SHA-256 (>= 1 MiB, Hugging Face backed) behind a POST
/api/files/by-sha256 endpoint, so the whole lookup is one request. A file the site does not
list (or is too small to identify honestly by SHA-256) reports no match -- that is the honest limit,
and never a guess.
"""

import sys
from pathlib import Path

from pirateface import ui
from pirateface._internal.hash import sha256_file
from pirateface.client.api import Unreachable, Unreadable, rows_by_sha256
from pirateface.config import MIN_FILE_BYTES


def find(path, out=sys.stdout):
    """Print every listed model whose sha256 the file matches. Exit code: 0 if any found, 1 otherwise."""
    path = Path(path)
    if not _identifiable(path):
        return 1
    digest = _digest(path)
    if digest is None:
        return 1
    print(f"hash: {digest}", file=sys.stderr)

    try:
        rows = rows_by_sha256([digest])[digest]
    except (Unreachable, Unreadable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not rows:
        print("no listed model holds this file", file=sys.stderr)
        return 1
    for row in rows:
        print(_match_line(row), file=out)
    return 0


def _identifiable(path):
    """Whether path is a file large enough to identify by sha256; says why when it is not."""
    if not path.is_file():
        print(f"error: {path} is not a file", file=sys.stderr)
        return False
    try:
        file_size = path.stat().st_size
    except OSError as e:
        print(f"error: {path} is not a file ({e})", file=sys.stderr)
        return False
    if file_size < MIN_FILE_BYTES:
        print(
            f"error: {path} is under {MIN_FILE_BYTES // (1 << 20)} MiB; too small to identify by sha256",
            file=sys.stderr,
        )
        return False
    return True


def _digest(path):
    """The file's sha256, or None after saying why it could not be read."""
    try:
        return sha256_file(path)
    except OSError as e:
        print(f"error: {path} could not be read ({e})", file=sys.stderr)
        return None


def _match_line(row):
    """One listed file as printed: repo, path, size and short infohash."""
    row_size = row.get("length")
    size_s = ui.gb(row_size) if isinstance(row_size, int) and row_size >= 0 else "?"
    info = str(row.get("infohash") or "")
    info_s = info[:12] if info else "?"
    return f"{row['repoId']}  {row['path']}  ({size_s}, {info_s})"

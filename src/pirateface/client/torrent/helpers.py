"""Pure helpers for the torrent download path. Split from torrent.py."""

import time


def _torrent_error(errc):
    """The RuntimeError for a libtorrent torrent error, carrying the error code so callers can tell a rejected
    torrent from a storage or filesystem error that a retry may get past."""
    error = RuntimeError(f"torrent error: {errc.message()}")
    error.errc = errc
    return error


def _wait_until(condition, timeout, on_timeout, *, sleep):
    """Poll until condition() is true or timeout passes, raising or calling on_timeout at the deadline."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            on_timeout()
        time.sleep(sleep)


def _pieces_for(ti, files):
    """Piece priorities that download exactly the pieces these files touch."""
    fs, length = ti.files(), ti.piece_length()
    prio = [0] * ti.num_pieces()
    for f in files:
        start, size = fs.file_offset(f), fs.file_size(f)
        for p in range(start // length, (start + size - 1) // length + 1 if size else 0):
            prio[p] = 4
    return prio

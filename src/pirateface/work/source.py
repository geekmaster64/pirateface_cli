"""Feeds a file from Hugging Face to the builder, in reads of any size, and hashes it on the way."""

import hashlib
import threading
import time
import urllib.parse

from pirateface.seed import hub
from pirateface.work import hf_file

CONNECTIONS = 4
MAX_CONNECTIONS = 8


class RateLimiter:
    """Paces streamed bytes to a shared maximum rate."""

    def __init__(self, bytes_per_second):
        self._bytes_per_second = bytes_per_second
        self._started = None
        self._bytes_read = 0
        self._lock = threading.Lock()

    def wait(self, count):
        # Reserve a slot in the shared byte budget, then sleep outside the lock.
        with self._lock:
            if self._started is None:
                self._started = time.monotonic()
            self._bytes_read += count
            deadline = self._started + self._bytes_read / self._bytes_per_second
        delay = deadline - time.monotonic()
        if delay > 0:
            time.sleep(delay)


class Stream:
    """One file. read(n) returns exactly n bytes until the end (the builder hashes each read as one
    16 KiB leaf), hashes what it returns, and reports the total when it ends. chunks: the file's bytes in order,
    from offset on."""

    def __init__(self, chunks, path, on_read, on_end, rate_limiter, offset, sha):
        self._chunks, self.path, self.on_read, self.on_end = chunks, path, on_read, on_end
        self.rate_limiter = rate_limiter
        self.sink = None  # set by pf work --seed: also gets every byte read() returns, in order
        self.sha, self.size, self.ended = sha or hashlib.sha256(), offset, False
        self._chunk = memoryview(b"")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._chunks.close()
        if self.sink is not None:
            self.sink.close()

    def _next_chunk(self):
        """Make the next chunk current. False at the end of the file."""
        self._chunk = memoryview(b"")  # drop the used chunk before waiting for the next
        self._chunk = memoryview(next(self._chunks, b""))
        if self.rate_limiter is not None:
            self.rate_limiter.wait(len(self._chunk))
        return bool(self._chunk)

    def read(self, n):
        buf = bytearray()
        while len(buf) < n and (self._chunk or self._next_chunk()):
            take = n - len(buf)
            buf += self._chunk[:take]
            self._chunk = self._chunk[take:]
        if buf:
            self.size += len(buf)
            self.sha.update(buf)
            if self.sink is not None:
                self.sink.write(buf)
            self.on_read(len(buf))
        elif not self.ended:
            self.ended = True
            self.on_end(self.path, self.sha.hexdigest(), self.size)
        return bytes(buf)


def open_file(
    repo,
    revision,
    path,
    on_read,
    on_end,
    rate_limiter=None,
    offset=0,
    sha=None,
    expected_size=None,
    connections=CONNECTIONS,
):
    """A Stream for one file. expected_size: the leased file size in bytes. A file of another size fails loudly
    instead of being hashed as if it were complete."""
    url = f"{hub.HF}/{repo}/resolve/{urllib.parse.quote(revision)}/{urllib.parse.quote(path)}"
    chunks = iter(hf_file.Download(url, hub.headers(), path, offset, expected_size, connections))
    return Stream(chunks, path, on_read, on_end, rate_limiter, offset, sha)

"""Reads a file from Hugging Face at a pinned revision, as a stream of exact 16 KiB blocks."""

import collections
import concurrent.futures
import contextlib
import hashlib
import http.client
import mmap
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from pirateface._internal.http import SAME_HOST_AUTH
from pirateface._internal.http import open_request as _http_open_request
from pirateface._internal.http import request_json as _http_request_json
from pirateface._internal.http import user_agent as _user_agent
from pirateface.seed import hub
from pirateface.work.errors import WorkError, WorkUnreachable

HF = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
ATTEMPTS = 3
# Waiting is the whole answer for these: the same set client/api.py treats as "an outage, not an answer".
WAIT_FOR = {408, 425, 429, 503}
MAX_WAIT = 300.0
TIMEOUT = 60
CDN_TIMEOUT = 5
CONNECTIONS = 4
MAX_CONNECTIONS = 8
CHUNK = 1 << 20
SPAN = 32 << 20
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


def ensure_public_repo(repo, revision):
    """Refuse a gated or private repo before any file bytes are downloaded.

    The check is unauthenticated on purpose: the worker's HF_TOKEN must never decide whether a repo
    is refusable, so the request carries no Authorization header at all. A clean unauthenticated read
    that reports neither gated nor private lets the stream start. Anything else -- a 4xx or 429 from
    Hugging Face, a network failure, a body that is not an object -- means the repo could not be
    verified, not that it is public, so that raises WorkUnreachable (transient) rather than letting
    the bytes flow.
    """
    rev = urllib.parse.quote(revision or "main", safe="")
    url = f"{HF}/api/models/{repo}/revision/{rev}"
    headers = {"User-Agent": _user_agent()}  # never hub.headers(): no Authorization, ever
    try:
        _, data = _http_request_json(url, TIMEOUT, headers=headers, policy=SAME_HOST_AUTH)
    except urllib.error.HTTPError as e:
        raise WorkUnreachable(
            f"could not verify {repo} is public (HTTP {e.code}); refusing to stream unverified",
            status=e.code,
        ) from e
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError) as e:
        raise WorkUnreachable(f"could not verify {repo} is public ({e}); refusing to stream unverified") from e
    if not isinstance(data, dict):
        raise WorkUnreachable(f"could not verify {repo} is public (unexpected body); refusing to stream unverified")
    if data.get("gated") or data.get("private"):
        raise WorkError(f"{repo} is gated or private; refusing to stream it")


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


class _Refused(WorkError):
    """A 4xx that waiting will not change."""


class _Stopped(Exception):
    """The stream was closed while a fetch thread was waiting."""


def _backoff(attempt):
    """The plain exponential wait before a retry: 1 s, 2 s, 4 s, ..."""
    return float(2**attempt)


def _wait(error, attempt):
    """Seconds to wait before trying again: Retry-After when Hugging Face sends one, else backoff."""
    header = getattr(error, "headers", None)
    after = header.get("Retry-After") if header is not None else None
    if after:
        try:
            secs = float(after)
        except (TypeError, ValueError):
            secs = 0.0  # an HTTP date, or junk
        if secs > 0:
            return min(secs, MAX_WAIT)
    return _backoff(attempt)


def _checked(resp, path, start, end):
    """The file's full length, after checking that resp serves bytes start..end."""
    if resp.status != 206:
        raise WorkError(f"{path}: Hugging Face would not serve the download from byte {start}")
    match = _CONTENT_RANGE.fullmatch(resp.headers.get("Content-Range") or "")
    first, last, total = map(int, match.groups()) if match else (None, None, None)
    if first != start or last != min(end, total - 1):
        raise WorkError(f"{path}: Hugging Face returned an unexpected download range")
    return total


def _open_once(url, headers, path, start, end, timeout):
    """(response, the file's full length) from one request."""
    resp = _http_open_request(url, timeout, headers=headers, policy=SAME_HOST_AUTH)
    try:
        return resp, _checked(resp, path, start, end)
    except WorkError:
        resp.close()
        raise


def _retry_delay(error, attempt, path):
    """Seconds to wait before trying again. A 4xx other than a waitable one is raised, since retrying will not
    change it."""
    if not isinstance(error, urllib.error.HTTPError):
        return _backoff(attempt)
    if error.code not in WAIT_FOR and 400 <= error.code < 500:
        raise _Refused(f"{path}: Hugging Face refused the request ({error.code})") from error
    return _wait(error, attempt)


def _gave_up(path, last):
    """The error for a request that failed every attempt."""
    if isinstance(last, urllib.error.HTTPError) and last.code in WAIT_FOR:
        why = "is rate limiting this run" if last.code == 429 else "is temporarily unavailable"
        return WorkUnreachable(f"{path}: Hugging Face {why} ({last.code}) after {ATTEMPTS} attempts")
    return WorkUnreachable(f"could not open {path} on Hugging Face: {last}")


def _open(url, headers, path, start, end, timeout, pause):
    """(response, the file's full length) for bytes start..end, retrying the connection."""
    headers = headers | {"Range": f"bytes={start}-{end}"}
    for attempt in range(ATTEMPTS):
        try:
            return _open_once(url, headers, path, start, end, timeout)
        except (OSError, http.client.HTTPException) as e:
            # urllib can raise RemoteDisconnected directly while waiting for the response headers.
            last = e
            delay = _retry_delay(e, attempt, path)
            if attempt < ATTEMPTS - 1:  # the last attempt has nothing left to wait for
                pause(delay)
    raise _gave_up(path, last) from last


def _read_into(resp, view):
    """(bytes of resp read into view, None), or (0, the error that cut it short)."""
    try:
        return resp.readinto(view), None
    except (OSError, http.client.HTTPException) as e:  # reset, timeout, IncompleteRead
        # Without its traceback: those frames hold view, and while they live the span's map stays exported,
        # so closing it when the fetch gives up would raise BufferError instead of WorkUnreachable (#480).
        # Without its context too: a chunked read chains the IncompleteRead it caught, traceback and all.
        e = e.with_traceback(None)
        e.__context__ = None
        return 0, e


def _direct(url, resp, headers):
    """(the URL resp was served from, the headers for it): no token for another host."""
    final = resp.geturl()
    if urllib.parse.urlsplit(final)[:2] != urllib.parse.urlsplit(url)[:2]:
        headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
    return final, headers


def _discover(url, headers, path, offset, expected_size, pause):
    """(direct CDN URL and headers, file length) from a probe request for the first span."""
    if expected_size is not None and offset >= expected_size:
        return (url, headers), expected_size
    resp, length = _open(url, headers, path, offset, offset + SPAN - 1, TIMEOUT, pause)
    resp.close()
    return _direct(url, resp, headers), length


def _span_ranges(offset, length):
    """Yield (start, end) inclusive byte ranges of SPAN-sized pieces covering offset..length."""
    for start in range(offset, length, SPAN):
        yield start, min(start + SPAN, length) - 1


def _anonymous_map(size):
    """An anonymous map of size bytes, private to this process where the platform takes flags (fileno -1 makes
    it anonymous; without MAP_PRIVATE, Unix would map it shared)."""
    if hasattr(mmap, "MAP_PRIVATE"):
        return mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE)
    return mmap.mmap(-1, size)


class Stream:
    """One file. read(n) returns exactly n bytes until the end (the builder hashes each read as one
    16 KiB leaf), hashes what it returns, and reports the total when it ends. connections threads fetch it as
    SPAN-sized HTTP Range requests from the CDN link the first request was redirected to, up to connections
    spans ahead of read(). A connection that drops part way is reopened where it stopped."""

    def __init__(
        self,
        url,
        headers,
        path,
        on_read,
        on_end,
        rate_limiter=None,
        offset=0,
        sha=None,
        expected_size=None,
        connections=CONNECTIONS,
    ):
        self.url, self.headers, self.path, self.on_read, self.on_end = url, headers, path, on_read, on_end
        self.rate_limiter = rate_limiter
        self.sink = None  # set by pf work --seed: also gets every byte read() returns, in order
        self.sha, self.size, self.ended = sha or hashlib.sha256(), offset, False
        self.expected = expected_size
        self._stop = threading.Event()
        self._direct, self.length = _discover(url, headers, path, offset, expected_size, self._pause)
        self._spans = _span_ranges(offset, self.length)
        self._pool = concurrent.futures.ThreadPoolExecutor(connections, thread_name_prefix="pf-fetch")
        self._ahead = collections.deque()
        for _ in range(connections):
            self._submit()
        self._chunk, self._at, self._error = b"", 0, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
        if self.sink is not None:
            self.sink.close()

    def _pause(self, seconds):
        if self._stop.wait(seconds):
            raise _Stopped

    def _submit(self):
        span = next(self._spans, None)
        if span is not None:
            self._ahead.append(self._pool.submit(self._fetch, *span))

    def _connect(self, start, end):
        """A response for bytes start..end, from the CDN link while it lasts."""
        url, headers = self._direct
        if url != self.url:
            with contextlib.suppress(_Refused):
                return _open(url, headers, self.path, start, end, CDN_TIMEOUT, self._pause)[0]
        resp, _ = _open(self.url, self.headers, self.path, start, end, TIMEOUT, self._pause)
        self._direct = _direct(self.url, resp, self.headers)
        return resp

    def _fetch(self, start, end):
        """Bytes start..end of the file, read in place into an anonymous map (only written pages are resident).
        A connection that drops is reopened where it stopped."""
        buf, filled, drops, resp = _anonymous_map(end - start + 1), 0, 0, None
        try:
            with memoryview(buf) as view:
                while filled < len(buf):
                    if self._stop.is_set():
                        raise _Stopped
                    if resp is None:
                        resp = self._connect(start + filled, end)
                    received, error = _read_into(resp, view[filled : filled + CHUNK])
                    if received:
                        filled += received
                        drops = 0
                        self._throttle(received)
                        continue
                    drops += 1
                    self._reopen(resp, error, drops)
                    resp = None
        except Exception:
            buf.close()  # the future keeps the traceback, and with it this frame and the span
            raise
        finally:
            if resp is not None:
                resp.close()
        return buf

    def _reopen(self, resp, error, drops):
        """Close a response that ended early and back off before the next connection."""
        resp.close()
        self._after_drop(drops, error)

    def _throttle(self, count):
        if self.rate_limiter is not None:
            self.rate_limiter.wait(count)

    def _after_drop(self, drops, error):
        """Give up after ATTEMPTS drops in a row; else wait before reopening, except after a stall."""
        if drops > ATTEMPTS:
            raise WorkUnreachable(
                f"{self.path}: the connection to Hugging Face kept dropping ({error or 'ended early'})"
            )
        if not isinstance(error, TimeoutError):
            self._pause(_backoff(drops))

    def _next_chunk(self):
        """The next span in file order, or None at the end of the file."""
        if not self._ahead:
            return None
        future = self._ahead.popleft()
        self._submit()
        try:
            return future.result()
        except Exception as e:
            self._error = e
            raise

    def _fill(self, buf, n):
        """Append up to n bytes from fetched spans into buf, stopping at the end of the file."""
        while len(buf) < n:
            if self._at == len(self._chunk):
                self._chunk = b""  # drop the used span before waiting for the next
                self._chunk, self._at = self._next_chunk(), 0
                if self._chunk is None:
                    self._chunk = b""
                    break
            take = min(n - len(buf), len(self._chunk) - self._at)
            buf += memoryview(self._chunk)[self._at : self._at + take]
            self._at += take

    def _account(self, buf):
        """Record delivered bytes, or finish the file once a read returns no bytes."""
        if buf:
            self.size += len(buf)
            self.sha.update(buf)
            if self.sink is not None:
                self.sink.write(buf)
            self.on_read(len(buf))
        elif not self.ended:
            self._finish()

    def _finish(self):
        if self.expected is not None and self.size < self.expected:
            raise WorkError(
                f"{self.path}: short read from Hugging Face: expected {self.expected} bytes, got {self.size}"
            )
        self.ended = True
        self.on_end(self.path, self.sha.hexdigest(), self.size)

    def read_span(self):
        """The rest of the current fetched span, or the next one, hashed and reported like read() but not
        copied: for a reader that takes any length. Empty at the end."""
        if self._error is not None:
            raise self._error
        if self._at == len(self._chunk):
            self._chunk = b""  # drop the used span before waiting for the next
            self._chunk, self._at = self._next_chunk() or b"", 0
        view = memoryview(self._chunk)[self._at :]
        self._at = len(self._chunk)
        self._account(view)
        return view

    def read(self, n):
        if self._error is not None:
            raise self._error
        buf = bytearray()
        self._fill(buf, n)
        self._account(buf)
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
    """A Stream for one file. expected_size: the leased file size in bytes, checked against the end of the
    stream so a truncated download fails loudly instead of being hashed as if it were complete."""
    url = f"{HF}/{repo}/resolve/{urllib.parse.quote(revision)}/{urllib.parse.quote(path)}"
    return Stream(url, hub.headers(), path, on_read, on_end, rate_limiter, offset, sha, expected_size, connections)

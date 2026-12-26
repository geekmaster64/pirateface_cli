"""Everything pf work asks Hugging Face: whether a repo is public, and the bytes of a file from an offset to its end.

Two routes: Xet, the storage behind Hugging Face, read with its own client hf_xet; and the plain download link, for
files that are not in Xet and when Xet does not answer. Every failure goes through _verdict, and one budget limits
the time without progress. HF_TOKEN goes to Hugging Face's own host only, and never with the check that a repo is
public."""

import contextlib
import enum
import http.client
import importlib.metadata
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse

from pirateface import config, ui
from pirateface._internal.http import NO_REDIRECTS, SAME_HOST_AUTH, open_request, request_json, user_agent
from pirateface.seed import hub
from pirateface.work.errors import WorkError, WorkUnreachable

BUDGET = 180.0  # the longest time without progress before the file is given up for this round
STALL = 60.0  # how long Xet may send nothing: its client can wait forever, and below about 1 MB/s it is too slow
FIRST_WAIT = 5.0  # how long the plain link may send nothing while Xet is still to be tried
LONG_WAIT = 60.0  # the same when it is the only way left, and for Hugging Face itself
WINDOW = 60.0  # progress is config.MIN_RATE_BPS for this long, shared by the files read at the same time
XET_REST = 3600.0  # after Xet failed, how long new files start with the plain link
XET_VERSION = (1, 7)  # hf_xet 1.6 holds Python's global lock while it waits: a stall stops every thread and Ctrl-C
XET_BUFFER = 64_000_000  # bytes hf_xet may hold for all files together; its default is several GB
ATTEMPTS = 3  # for the check that a repo is public
PUBLIC_CHECK_WAIT = 30.0  # the longest pause before asking again whether a repo is public: the job is leased meanwhile
PIECE = 1 << 30  # the plain link serves no more than 50 GB in one answer
CHUNK = 1 << 20
WAIT_FOR = {408, 425, 429}
_REDIRECTS = {301, 302, 303, 307, 308}
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_XET_AUTH = re.compile(r'<([^>]+)>\s*;\s*rel="xet-auth"')


class Verdict(enum.Enum):
    ELSEWHERE = enum.auto()  # try the other route now
    WAIT = enum.auto()  # wait, then try again
    NEW_LINK = enum.auto()  # ask Hugging Face for a new download link
    GIVE_UP = enum.auto()  # nothing here will change the answer


def _verdict(error, asking, renewed):
    """What to do about a failure. asking: Hugging Face itself answered, not a download. renewed: the link that
    failed is already a new one."""
    if isinstance(error, WorkError):
        return Verdict.GIVE_UP
    code = getattr(error, "code", None)
    if code in WAIT_FOR or (code or 0) >= 500:
        return Verdict.WAIT
    if code:
        return Verdict.GIVE_UP if asking or renewed else Verdict.NEW_LINK
    return Verdict.WAIT if asking else Verdict.ELSEWHERE


def backoff(failures):
    """The plain exponential wait before a retry: 1 s, 2 s, 4 s, ... 32 s."""
    return float(2 ** min(failures, 5))


def wait_for(error, failures):
    """Seconds to wait before trying again: Retry-After when Hugging Face sends one, else backoff."""
    headers = getattr(error, "headers", None)
    try:
        seconds = float(headers.get("Retry-After")) if headers is not None else 0.0
    except (TypeError, ValueError):
        seconds = 0.0  # none, an HTTP date, or junk
    return seconds if seconds > 0 else backoff(failures)


class _Xet:
    """One hf_xet session for the process, so that one memory limit covers all files."""

    def __init__(self):
        self._lock = threading.Lock()
        self._auth_url = self._session = self._group = None
        self.resting_until = 0.0

    def _open(self, auth_url, connections):
        """The session for auth_url, which names a repo and its revision."""
        import hf_xet

        settings = {
            "telemetry.enabled": False,
            "client.ac_initial_download_concurrency": connections,
            "client.ac_max_download_concurrency": connections,
            "reconstruction.min_prefetch_buffer": XET_BUFFER,
            "reconstruction.download_buffer_size": XET_BUFFER,
            "reconstruction.download_buffer_perfile_size": XET_BUFFER,
            "reconstruction.download_buffer_limit": XET_BUFFER,
        }
        with self._lock:
            if self._auth_url != auth_url:
                self._session = hf_xet.XetSession(hf_xet.XetConfig().with_config(settings))
                self._auth_url, self._group = auth_url, None
            return self._session

    def _stream(self, session, source, start, size):
        """The client's iterator over bytes start..size. Asks for a read token when session has none yet."""
        import hf_xet

        digest, auth_url, headers = source
        with self._lock:
            group = self._group if self._session is session else None
        if group is None:  # outside the lock: this waits for the network
            group = session.new_download_stream_group(token_refresh_url=auth_url, token_refresh_headers=headers)
            with self._lock:
                if self._session is session:
                    self._group = group
        return group.download_stream(hf_xet.XetFileInfo(digest, size), start=start, end=size)

    def _drop(self, session):
        """End a session whose reader may be blocked inside the client. Other files in it go on in a new one."""
        with self._lock:
            if self._session is session:
                self._auth_url = self._session = self._group = None
        session.sigint_abort()

    def read(self, source, start, size, connections, wait):
        """Yield bytes start..size, waiting up to wait seconds for the next. The client blocks where neither a timeout nor Ctrl-C reaches it, so a thread
        of its own does the reading."""
        try:
            session = self._open(source[1], connections)
        except Exception as e:  # such as a client that does not know one of the settings
            raise ConnectionError(f"Xet: {e}") from e
        chunks, closed = queue.Queue(1), threading.Event()

        def put(item):
            while not closed.is_set():
                with contextlib.suppress(queue.Full):
                    return chunks.put(item, timeout=0.5)

        def pump():
            try:
                for chunk in self._stream(session, source, start, size):
                    put(chunk)
                    if closed.is_set():
                        return
                put(None)
            except BaseException as e:  # the client's panics are not Exceptions
                put(ConnectionError(f"Xet: {e}"))

        def take():
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                with contextlib.suppress(queue.Empty):
                    return chunks.get(timeout=0.5)  # short: on Windows Ctrl-C waits for it
            raise TimeoutError("Xet sent nothing")

        threading.Thread(target=pump, name="pf-xet", daemon=True).start()
        ended = False
        try:
            while (chunk := take()) is not None:
                if isinstance(chunk, Exception):
                    raise chunk
                chunk = memoryview(chunk)
                for at in range(0, len(chunk), CHUNK):
                    yield chunk[at : at + CHUNK]
            ended = True
        finally:
            closed.set()
            if not ended:
                self._drop(session)


_xet = _Xet()


def _usable_xet():
    """Whether this machine has an hf_xet that can be imported and is known to be new enough."""
    try:
        import hf_xet  # noqa: F401

        version = re.fullmatch(r"(\d+)\.(\d+)(\.\d+)*", importlib.metadata.version("hf-xet"))
        return (int(version[1]), int(version[2])) >= XET_VERSION
    except Exception:  # a broken install can raise anything, and the plain link needs none of it
        return False


def _xet_source(redirect, headers, host):
    """What hf_xet needs to read the file a redirect stands for, or None when the file is not in Xet, its size is
    not known or this machine has no usable hf_xet. headers may hold the token, so the address that takes them must be on host."""
    link, digest = _XET_AUTH.search(redirect.get("Link") or ""), redirect.get("X-Xet-Hash")
    if not (link and digest and redirect.get("X-Linked-Size")) or urllib.parse.urlsplit(link[1])[:2] != host:
        return None
    if os.environ.get("HF_HUB_DISABLE_XET", "").upper() in ("1", "ON", "YES", "TRUE"):
        return None
    return (digest, link[1], headers) if _usable_xet() else None


_reading = set()  # the downloads running now


class Download:
    def __init__(self, url, headers, path, offset, size, connections):
        self.url, self.headers, self.path, self.at, self.size = url, headers, path, offset, size
        self.connections = connections
        self._link = self._source = None  # the plain download link, and what hf_xet needs
        self._plain = time.monotonic() < _xet.resting_until  # which route is next
        self._asking = False
        self._progress()

    def _progress(self):
        """Enough arrived: everything that counts failures starts again."""
        self._since = time.monotonic()
        self._deadline = self._since + BUDGET
        self._got = 0  # since the last progress or failure, from self._since on
        self._failures, self._renewed, self._xet_failed = 0, False, False

    def _count(self, size):
        """size more bytes arrived. A few at a time are not progress, or a trickle would never end."""
        if not self._got:
            self._since = time.monotonic()
        self._got += size
        if self._got >= config.MIN_RATE_BPS * WINDOW / len(_reading):
            self._progress()
        elif time.monotonic() - self._since > WINDOW:
            raise TimeoutError(f"only {self._got} bytes in {WINDOW:.0f} s")

    def __iter__(self):
        _reading.add(self)
        try:
            yield from self._chunks()
        finally:
            _reading.discard(self)

    def _chunks(self):
        while self.at < self.size:
            before = self.at
            try:
                for chunk in self._route():
                    self.at += len(chunk)
                    if self.at > self.size:  # an answer that did not say its length
                        raise WorkError(f"{self.path} is more than {self.size} bytes from Hugging Face.")
                    arrived = time.monotonic()
                    yield chunk
                    paused = time.monotonic() - arrived  # hashing and --max-download-rate: not Hugging Face's time
                    self._deadline += paused
                    self._since += paused
                    if self.at < self.size:
                        self._count(len(chunk))
                if self.at < self.size and self.at - before < CHUNK:
                    raise ConnectionError("the answer ended early")
            except (OSError, http.client.HTTPException, WorkError) as e:
                self._recover(e)

    def _route(self):
        """The bytes from here on, by the route that is next."""
        if self._link is None:
            self._asking = True
            answer = self._ask()
            self._asking = False
            if answer is not None:
                return self._body(answer)
        if self._source and not self._plain:
            return _xet.read(self._source, self.at, self.size, self.connections, self._left(STALL))
        wait = FIRST_WAIT if self._source and not self._xet_failed else LONG_WAIT
        headers = {"User-Agent": user_agent(), **self._range()}
        return self._body(open_request(self._link, self._left(wait), headers=headers, policy=SAME_HOST_AUTH))

    def _left(self, seconds):
        return max(min(seconds, self._deadline - time.monotonic()), 0.1)

    def _range(self):
        if self.at == 0 and self.size <= PIECE:
            return {}  # a range that ends a small file can stall before its last byte on Hugging Face
        return {"Range": f"bytes={self.at}-{min(self.at + PIECE, self.size) - 1}"}

    def _ask(self):
        """Ask Hugging Face for the file. Returns the answer when it serves the file itself; else keeps the link
        it redirects to. Redirects are followed here, so that the token stays on its host."""
        url, host = self.url, urllib.parse.urlsplit(self.url)[:2]
        for _ in range(5):
            try:
                return open_request(
                    url, self._left(LONG_WAIT), headers=self.headers | self._range(), policy=NO_REDIRECTS
                )
            except urllib.error.HTTPError as e:
                if e.code not in _REDIRECTS:
                    raise
                e.close()
                url = urllib.parse.urljoin(url, e.headers.get("Location"))
                if urllib.parse.urlsplit(url)[:2] != host:
                    linked = e.headers.get("X-Linked-Size")
                    try:
                        size = int(linked) if linked else self.size
                    except ValueError:
                        raise WorkError(
                            f"{self.path}: Hugging Face gave its size as {linked!r}, not a number."
                        ) from None
                    self._check_size(size)
                    self._link, self._source = url, _xet_source(e.headers, self.headers, host)
                    return None
        raise WorkError(f"{self.path}: Hugging Face redirected the download in a circle")

    def _body(self, answer):
        with answer:
            self._check(answer)
            while chunk := answer.read1(CHUNK):
                yield chunk

    def _check(self, answer):
        """Refuse an answer that is not the bytes from here on of a file of the leased size."""
        if answer.status == 200 and self.at == 0:
            raw = answer.headers.get("Content-Length")
            try:
                total = int(raw) if raw else self.size
            except ValueError:
                raise WorkError(f"{self.path}: Hugging Face gave its size as {raw!r}, not a number.") from None
        else:
            match = _CONTENT_RANGE.fullmatch(answer.headers.get("Content-Range") or "")
            if answer.status != 206 or not match or int(match[1]) != self.at:
                raise WorkError(f"{self.path}: Hugging Face would not serve the download from byte {self.at}")
            total = int(match[3])
        self._check_size(total)

    def _check_size(self, total):
        if total != self.size:
            raise WorkError(f"{self.path} is {total} bytes from Hugging Face, not {self.size}.")

    def _recover(self, error):
        """Return when the next try may start, or raise."""
        verdict = _verdict(error, self._asking, self._renewed)
        self._failures, self._got = self._failures + 1, 0
        delay = wait_for(error, self._failures - 1)
        if self._source and self._link and verdict in (Verdict.ELSEWHERE, Verdict.WAIT):
            if not self._plain:
                self._xet_failed, _xet.resting_until = True, time.monotonic() + XET_REST
            self._plain = not self._plain
            if ui.once(("hugging-face-switch", time.monotonic() // 3600)):  # not per file: a line an hour at most
                ui.say("    The download from Hugging Face is stuck, trying another way")
        if verdict is Verdict.ELSEWHERE:
            delay = delay if self._failures > 1 else 0.0
        else:
            self._link = None
        if verdict is Verdict.NEW_LINK:
            self._renewed, delay = True, 0.0
        if verdict is Verdict.GIVE_UP or time.monotonic() + delay >= self._deadline:
            raise self._gave_up(error, verdict) from error
        time.sleep(delay)

    def _gave_up(self, error, verdict):
        if isinstance(error, WorkError):
            return error
        code = getattr(error, "code", None)
        if verdict is Verdict.GIVE_UP:
            return WorkError(f"{self.path}: Hugging Face refused the request ({code})")
        if code == 429:
            return WorkUnreachable(f"{self.path}: Hugging Face is rate limiting this run (429)")
        return WorkUnreachable(f"could not read {self.path} from Hugging Face: {error}")


def _check_public(repo, revision):
    """Refuse a gated or private repo before any file bytes are downloaded.

    The check is unauthenticated on purpose: the worker's HF_TOKEN must never decide whether a repo
    is refusable, so the request carries no Authorization header at all. A clean unauthenticated read
    that reports neither gated nor private lets the stream start. Anything else -- a 4xx or 429 from
    Hugging Face, a network failure, a body that is not an object -- means the repo could not be
    verified, not that it is public, so that raises WorkUnreachable (transient) rather than letting
    the bytes flow. Returns the paths the repo has at this revision.
    """
    rev = urllib.parse.quote(revision or "main", safe="")
    url = f"{hub.HF}/api/models/{repo}/revision/{rev}"
    headers = {"User-Agent": user_agent()}  # never hub.headers(): no Authorization, ever
    try:
        _, data = request_json(url, LONG_WAIT, headers=headers, policy=SAME_HOST_AUTH)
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
    siblings = data.get("siblings")
    names = [s.get("rfilename") for s in siblings if isinstance(s, dict)] if isinstance(siblings, list) else []
    return [name for name in names if isinstance(name, str)]


def ensure_public_repo(repo, revision):
    """_check_public(), tried up to ATTEMPTS times when the failure is temporary. A Retry-After longer than
    PUBLIC_CHECK_WAIT is not waited out: the failure is raised at once."""
    deadline = time.monotonic() + ATTEMPTS * LONG_WAIT  # nothing renews the lease during this check
    for attempt in range(ATTEMPTS):
        try:
            return _check_public(repo, revision)
        except WorkUnreachable as e:
            delay = wait_for(e.__cause__, attempt)
            refused = _verdict(e.__cause__, True, False) is Verdict.GIVE_UP
            late = delay > PUBLIC_CHECK_WAIT or time.monotonic() + delay > deadline
            if refused or late or attempt == ATTEMPTS - 1:
                raise
            print(f"    {e}. Checking again in {delay:g} s.")
        time.sleep(delay)

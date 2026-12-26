"""Raw magnet/infohash targets: no site, no Pirate Face trackers or index.

A magnet or a bare infohash never calls the site API, the rescue request, the cached index or Hugging Face.
A magnet is added to the shared libtorrent session and its trackers and web seeds run alongside the DHT; a bare infohash uses the DHT only.
Metadata is waited for, the unsafe-path refusal is the same as the site path's, then every file is downloaded.
"""

import contextlib
import re
import sys
import time
import urllib.error
from pathlib import Path

import libtorrent as lt

from pirateface import config, ui
from pirateface._internal.atomic import write_bytes
from pirateface.client import alerts
from pirateface.client.files import files_in, real_files
from pirateface.client.torrent.helpers import _wait_until
from pirateface.client.torrent.session import _get_session, apply_torrent_flags

MAGNET_RE = re.compile(r"magnet:\?", re.IGNORECASE)
INFOHASH_V1_RE = re.compile(r"[0-9a-fA-F]{40}")
INFOHASH_V2_RE = re.compile(r"[0-9a-fA-F]{64}")
# libtorrent hashing files already on disk: no payload moves, and none is expected to.
_CHECKING = (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data)


def target_magnet(target):
    """A magnet URI for `target`, or None if it is not a magnet or a bare infohash."""
    t = (target or "").strip()
    if any(ord(c) < 32 for c in t):
        return None
    if MAGNET_RE.match(t):
        try:
            lt.parse_magnet_uri(t)
        except RuntimeError:
            return None  # libtorrent refuses a bad magnet URI
        return t
    if INFOHASH_V1_RE.fullmatch(t):
        return f"magnet:?xt=urn:btih:{t.lower()}"
    if INFOHASH_V2_RE.fullmatch(t):
        return f"magnet:?xt=urn:btmh:1220{t.lower()}"
    return None


NOT_A_TARGET = (
    "{target} is neither a repo id (author/model), a valid magnet URI or a bare infohash (40-hex v1, 64-hex v2)"
)


def _wait_metadata(h):
    def _timeout():
        raise TimeoutError("no peer sent the file list in time")

    _wait_until(lambda: h.status().has_metadata, config.METADATA_TIMEOUT, _timeout, sleep=0.2)


class StallClock:
    """When a download counts as stuck: no new payload for STALL_TIMEOUT and, for Smart Seeding, an average below
    min_rate_bps once min_rate_window has passed, or a total past deadline_seconds. Downloads that run at the same
    time share the connection, so for as long as they do each needs only its share of min_rate_bps, and only its share
    of the time counts towards the deadline."""

    def __init__(self, received, min_rate_bps=None, min_rate_window=None, deadline_seconds=None):
        self.start = self.last_change = time.monotonic()
        self.start_received, self.last_received = received, None
        self.last_check, self.needed = self.start, 0.0  # needed: the bytes min_rate_bps asks for so far
        self.used = 0.0  # the seconds that count towards the deadline
        self.min_rate_bps, self.min_rate_window = min_rate_bps, min_rate_window
        self.deadline_seconds = deadline_seconds

    def check(self, received, checking, sharing=1):
        """Raises TimeoutError when the download, with this much payload received so far, is stuck. sharing: how many
        downloads run now, this one included."""
        now = time.monotonic()
        share = (now - self.last_check) / sharing
        self.needed, self.used = self.needed + share * (self.min_rate_bps or 0), self.used + share
        self.last_check = now
        if checking:
            # A hash check is not a stall: the stall clock, the rate window and the deadline start once it ends.
            # ponytail: this also extends the deadline by the check time; a separate clock if that ever matters.
            self.start = self.last_change = now
            self.start_received, self.needed, self.used = received, 0.0, 0.0
        elif received < (self.last_received or 0):  # the torrent was added again, and counts from 0
            self.start_received -= self.last_received - received
        if received != self.last_received:
            self.last_received, self.last_change = received, now
        elif now - self.last_change > config.STALL_TIMEOUT:
            raise TimeoutError(f"stalled for {config.STALL_TIMEOUT:.0f}s")
        elapsed = now - self.start
        if self.deadline_seconds is not None and self.used > self.deadline_seconds:
            raise TimeoutError(f"exceeded a {self.deadline_seconds / 3600:.1f} h deadline")
        if self.min_rate_bps is not None and elapsed > self.min_rate_window:
            got = received - self.start_received
            if got < self.needed:
                raise TimeoutError(f"averaged {got / elapsed / 1024:.1f} KiB/s over {elapsed:.0f}s")

    def slow(self):
        """Whether it averages less than all of min_rate_bps: enough for its share, but not on its own."""
        elapsed = self.last_check - self.start
        if self.min_rate_bps is None or elapsed <= self.min_rate_window:
            return False
        return self.last_received - self.start_received < self.min_rate_bps * elapsed


def _wait_download(h, ti, real, total):
    """Block until every real file has its full bytes, showing the same status line the site path uses."""
    for _ in watch_download(h, ti, real, total):
        time.sleep(0.25)


def watch_download(
    h, ti, real, total, min_rate_bps=None, min_rate_window=None, deadline_seconds=None, sharing=lambda: 1
):
    """One look at the download per step, until every real file has its full bytes: the caller waits between steps,
    so it can watch several downloads at once. Yields whether the download is slow (see StallClock).

    A trickle (a few KB/s on a multi-GB file) would otherwise reset the 60s zero-byte stall timer forever,
    so the smart-seed path can pass a minimum sustained average rate and/or an overall deadline: both are
    opt-out and off by default, so the plain `pf download` path is unchanged.
    """
    fs = ti.files()
    clock = StallClock(h.status().total_payload_download, min_rate_bps, min_rate_window, deadline_seconds)

    def progress():
        return h.file_progress(lt.torrent_handle.piece_granularity)

    if total == 0:
        return
    bar = ui.repo_progress(ti.name())
    try:
        while True:
            progress_now = progress()
            done = sum(min(progress_now[i], fs.file_size(i)) for i in real)
            finished = all(progress_now[i] >= fs.file_size(i) for i in real)
            files_done = sum(progress_now[i] >= fs.file_size(i) for i in real)
            st = h.status()
            if not finished:
                if st.errc.value():
                    raise RuntimeError(f"torrent error: {st.errc.message()}")
                clock.check(st.total_payload_download, st.state in _CHECKING, sharing())
            bar.total, bar.n = total, done
            ui.set_status(
                bar,
                f"{files_done}/{len(real)} files · {done / 1e6:.1f}/{total / 1e6:.1f} MB · {st.download_rate / 1e6:.1f} MB/s",
            )
            if finished:
                return
            yield clock.slow()
    finally:
        bar.close()


@contextlib.contextmanager
def with_metadata(magnet, save_path):
    """The magnet added with no piece wanted, once a peer has sent its file list; removed on exit."""
    atp = lt.parse_magnet_uri(magnet)
    atp.save_path = save_path
    atp.flags |= lt.torrent_flags.default_dont_download  # the refusal waits for metadata before any piece moves
    h = _get_session().add_torrent(apply_torrent_flags(atp))
    try:
        _wait_metadata(h)
        yield h
    finally:
        _get_session().remove_torrent(h)


def download(magnet, local_dir, save_torrent=None):
    save_path = str(local_dir) if local_dir else "."
    with with_metadata(magnet, save_path) as h:
        info = lt.bdecode(h.torrent_file().info_section())
        files_in(info)  # the decoded info dict: no re-encode, and the result is only used to refuse
        ti = h.torrent_file()
        fs = ti.files()
        real = real_files(fs)
        total = sum(fs.file_size(i) for i in real)
        ui.banner(ti.name(), len(real), total, "the DHT")
        h.prioritize_files([4] * ti.num_files())
        h.prioritize_pieces([4] * ti.num_pieces())
        _wait_download(h, ti, real, total)
        alerts.flush_to_disk(h)
        if save_torrent:
            try:
                write_bytes(save_torrent, lt.bencode({"info": lt.bdecode(h.torrent_file().info_section())}))
            except OSError as e:  # the download is complete: a bad --save-torrent path must not undo it
                print(f"[pirateface] no .torrent saved: {e}", file=sys.stderr, flush=True)
        print(Path(save_path) / ti.name())


def seed(magnet, folder):
    from pirateface.seed import clients, user

    folder = Path(folder).resolve()  # relative paths otherwise resolve under the client's default save path
    client = clients.v2_client_or_fail()
    try:
        client.add_magnet(magnet, str(folder))
    except urllib.error.HTTPError as e:
        if e.code == 409:  # qBittorrent 5.x refuses an add, such as a torrent it already has, with 409
            raise user.SeedError(f"{client.name} refused the magnet (it may already have this torrent)") from e
        raise user.SeedError(str(e)) from e
    except (RuntimeError, OSError) as e:
        raise user.SeedError(str(e)) from e
    hashes = lt.parse_magnet_uri(magnet).info_hashes
    infohash = str(hashes.v1) if hashes.has_v1() else str(hashes.v2)
    print(
        f"==> {infohash} added to {client.name} with the files in {folder}. "
        f"{client.name} fetches the file list over the DHT, checks the files, then seeds."
    )
    print("    a bare infohash is seeded over the DHT only; a magnet also uses its own trackers and web seeds.")

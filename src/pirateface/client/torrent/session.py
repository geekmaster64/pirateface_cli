"""libtorrent session lifecycle: creation, alert pump, exit cleanup and handle forgetting.

Split from torrent.py.
"""

import atexit
import contextlib
import signal
import sys
import threading

import libtorrent as lt

from pirateface import config
from pirateface._internal.http import user_agent as _user_agent
from pirateface.client import alerts
from pirateface.client.torrent import staging
from pirateface.client.torrent.state import CACHE_DIR, _handles, _lock

_session = None
_session_lock = threading.Lock()
_closing = False


def _alert_mask(debug):
    if debug:
        return lt.alert.category_t.all_categories
    return (
        lt.alert.category_t.storage_notification
        | lt.alert.category_t.dht_notification
        | lt.alert.category_t.error_notification  # a port that could not be opened
    )


def _user_limits():
    """The settings the user's configuration asks for: transfer rates and no DHT."""
    limits = {}
    # Only when asked for: 0 leaves libtorrent's own unlimited default in place.
    if config.SWARM_NO_UPLOAD:
        limits["upload_rate_limit"] = 1  # libtorrent's slowest setting: nothing meaningful leaves
    elif config.SWARM_UPLOAD_RATE:
        limits["upload_rate_limit"] = config.SWARM_UPLOAD_RATE
    if config.SWARM_DOWNLOAD_RATE:
        limits["download_rate_limit"] = config.SWARM_DOWNLOAD_RATE
    if config.SWARM_NO_DHT:
        limits["enable_dht"] = False
        limits["max_pex_peers"] = 0
    return limits


def _session_settings(debug):
    return {
        "listen_interfaces": config.LISTEN,
        "user_agent": _user_agent(),
        "alert_mask": _alert_mask(debug),
        # The torrent goes "finished" between files and drops the web seed; reconnect in 2s, not 30s.
        # Keep close_redundant_connections on: idle web seeds otherwise never request the next file.
        "urlseed_wait_retry": 2,
        # libtorrent keeps 5 active seeds by default and pauses the others, even in the middle of an upload.
        "active_seeds": -1,
        # It also runs only 3 downloads at once and pauses the others, which then look stalled.
        "active_downloads": -1,
        # The tracker hands out a 60s interval to peers that are moving data; libtorrent's default floor is 300s.
        "min_announce_interval": 60,
        # The session destructor waits on UPnP unmapping the router port, which can take 20s+ and outlast Ctrl-C.
        "enable_upnp": False,
        # NAT-PMP opens the same router port by the other protocol, and libtorrent leaves it on. The
        # README promises no port is opened for a downloading client; UPnP alone did not deliver that.
        "enable_natpmp": False,
        # LAN multicast peer discovery is unused (swarms use the site tracker + web seed) and leaks infohashes.
        "enable_lsd": False,
        # Bound the session's anonymous heap: multi-gigabyte models use 64 MiB pieces whose in-flight
        # partial buffers and queued writes otherwise pile up across a long-running Smart Seeding fleet.
        "cache_size": 1024,  # 16 MiB of 16 KiB blocks
        "cache_size_volatile": 128,
        "max_out_request_queue": 250,
        "max_queued_disk_bytes": 64 * 1024 * 1024,
        "send_buffer_watermark": 256 * 1024,
        **_user_limits(),
    }


def _get_session():
    global _session
    session = _session
    if session is not None:
        return session
    with _session_lock:
        if _session is not None:
            return _session
        if _closing:
            raise RuntimeError("libtorrent session is shutting down")
        if config.SWARM_UPLOAD_RATE_ERROR:
            raise SystemExit(f"error: {config.SWARM_UPLOAD_RATE_ERROR}")
        debug = config.flag("PF_DEBUG")
        settings = _session_settings(debug)
        staging.stage_dir(CACHE_DIR)
        staging.sweep(CACHE_DIR)
        session = lt.session(settings)
        try:
            alerts.start_pump(session, debug)
            _session = session
        except BaseException:
            _session = None
            with contextlib.suppress(BaseException):
                alerts.stop_pump()
            raise
        return _session


def apply_torrent_flags(atp):
    """Apply session-level peer-discovery flags (disable PEX/DHT when PF_NO_DHT is set) before add_torrent."""
    if config.SWARM_NO_DHT:
        atp.flags |= lt.torrent_flags.disable_pex | lt.torrent_flags.disable_dht
    return atp


@atexit.register
def _cleanup():
    global _closing
    with _session_lock:
        _closing = True
        session = _session
    if session is not None:
        # Never block interpreter exit behind a fetch thread holding _lock: give up on the snapshot and let
        # the OS reclaim the files. close() still runs below, whether or not the snapshot was taken: a session
        # left alive with its daemon pump thread blocked aborts the interpreter in finalization, which is the
        # one thing this hook exists to prevent.
        handles = []
        if _lock.acquire(timeout=1):
            try:
                handles = [h for h in _handles.values() if isinstance(h, lt.torrent_handle)]
            finally:
                _lock.release()
        for h in handles:
            with contextlib.suppress(Exception):
                session.remove_torrent(h)
        close()
    staging.cleanup(CACHE_DIR)


def close():
    """Stop the alert pump, then drop the session so it is destroyed in the main thread at exit.

    A live session with a blocked daemon pump thread aborts the interpreter in finalization.
    """
    global _session
    with _session_lock:
        if _session is None:
            return
        try:
            alerts.stop_pump()
        except KeyboardInterrupt:
            pass  # Ctrl-C landing in the pump join at exit
        finally:
            _session = None


def goodbye():
    """After Ctrl-C, before pf says it stopped: end the session here, where the wait can be explained. libtorrent tells
    every tracker that its torrents stop, and gives a slow tracker 5 seconds."""
    with _session_lock:
        session = _session
    if session is None:
        return
    with contextlib.suppress(ValueError):  # not in the main thread
        # Python runs no handler of its own while libtorrent shuts down: this lets a second Ctrl-C end the process.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    if session.get_torrents():
        print(
            "\nStopping: telling the trackers, which can take some seconds. Complete files and pieces are kept; "
            "press Ctrl-C again to stop at once.",
            file=sys.stderr,
        )
    close()


def _forget(repo_id, handle):
    """Forget a repo: remove its handle (best effort) and drop its state."""
    with _lock:
        with contextlib.suppress(Exception):
            _get_session().remove_torrent(handle)
        _handles.pop(repo_id, None)

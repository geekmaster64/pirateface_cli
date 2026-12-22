"""libtorrent session lifecycle: creation, alert pump, exit cleanup and handle forgetting.

Split from torrent.py.
"""

import atexit
import contextlib
import shutil
from pathlib import Path

import libtorrent as lt

from pirateface import config
from pirateface._internal.http import user_agent as _user_agent
from pirateface.client import alerts
from pirateface.client.torrent.state import CACHE_DIR, _handles, _lock

_session = None


def _get_session():
    global _session
    if _session is None:
        if config.SWARM_UPLOAD_RATE_ERROR:
            raise SystemExit(f"error: {config.SWARM_UPLOAD_RATE_ERROR}")
        debug = config.flag("PF_DEBUG")
        settings = {
            "listen_interfaces": config.LISTEN,
            "user_agent": _user_agent(),
            "alert_mask": lt.alert.category_t.all_categories
            if debug
            else lt.alert.category_t.storage_notification | lt.alert.category_t.dht_notification,
            # The torrent goes "finished" between files and drops the web seed; reconnect in 2s, not 30s.
            # Keep close_redundant_connections on: idle web seeds otherwise never request the next file.
            "urlseed_wait_retry": 2,
            # libtorrent keeps 5 active seeds by default and pauses the others, even in the middle of an upload.
            "active_seeds": -1,
            # The tracker hands out a 60s interval to peers that are moving data; libtorrent's default floor is 300s.
            "min_announce_interval": 60,
            # libtorrent announces only the first tier that answers, and only one tracker in that tier.
            # Smart Seeding puts the account tracker on its own tier; without these it is never contacted,
            # and of the two public trackers only one would be.
            "announce_to_all_tiers": True,
            "announce_to_all_trackers": True,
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
        }
        # Only when asked for: 0 leaves libtorrent's own unlimited default in place.
        if config.SWARM_NO_UPLOAD:
            settings["upload_rate_limit"] = 1  # libtorrent's slowest setting: nothing meaningful leaves
        elif config.SWARM_UPLOAD_RATE:
            settings["upload_rate_limit"] = config.SWARM_UPLOAD_RATE
        if config.SWARM_DOWNLOAD_RATE:
            settings["download_rate_limit"] = config.SWARM_DOWNLOAD_RATE
        if config.SWARM_NO_DHT:
            settings["enable_dht"] = False
        _session = lt.session(settings)
        alerts.start_pump(_session, debug)
    return _session


@atexit.register
def _cleanup():
    if _session is None:
        return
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
    downloads = CACHE_DIR / "downloads"
    for h in handles:
        with contextlib.suppress(Exception):
            save_path = Path(h.status().save_path)
            _session.remove_torrent(h)
            if save_path.parent == downloads:
                shutil.rmtree(save_path, ignore_errors=True)
    close()


def close():
    """Stop the alert pump, then drop the session so it is destroyed in the main thread at exit.

    A live session with a blocked daemon pump thread aborts the interpreter in finalization.
    """
    global _session
    if _session is None:
        return
    try:
        alerts.stop_pump()
    except KeyboardInterrupt:
        pass  # Ctrl-C landing in the pump join at exit
    finally:
        _session = None


def _forget(repo_id, handle):
    """Forget a repo: remove its handle (best effort) and drop its state."""
    with _lock:
        with contextlib.suppress(Exception):
            _get_session().remove_torrent(handle)
        _handles.pop(repo_id, None)

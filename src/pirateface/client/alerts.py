"""The libtorrent alert pump and the disk-flush/resume-data waits.

One process-wide pump thread is the only reader of libtorrent's alerts; the waiters pair a call with the
alert it proves. Split from torrent.py so the alert stream stays apart from the handle bookkeeping."""

import sys
import threading
import time

import libtorrent as lt

# libtorrent reports pieces done before they're written, so files can read as zeros until flushed.
# cache_flushed_alert doesn't say which flush it answers, so only one runs at a time.
_flush = threading.Condition()
_flush_one_at_a_time = threading.Lock()
_flush_done = {}

_resume = {}  # infohash -> bencoded resume data captured from the alert pump
_resume_cv = threading.Condition()

_hash_requests = 0  # sent by the whole session, as of its last statistics

_NOISY = ("PIECE", "HAVE", "REQUEST", "picker", "ALLOWED_FAST", "dht", "portmap", "stats", "block")

# BEP 44 mutable items (pf keep), keyed by (public key, salt). The pump keeps the highest seq a get has seen.
_dht = threading.Condition()
_dht_ready = False
_dht_items = {}  # (public key, salt) -> (seq, item, authoritative)
_dht_puts = {}  # (public key, salt) -> (seq, nodes stored)

LISTEN_RETRIES = 200  # programs hold ports in blocks of a hundred, and each retry gets the next port or so

_pump_stop = threading.Event()
_pump_thread = None


def start_pump(session, debug):
    global _pump_thread
    _pump_thread = threading.Thread(target=_pump, args=(session, debug), daemon=True)
    _pump_thread.start()


def stop_pump(timeout=3):
    """Stop the pump thread, so the session can be destroyed in the main thread at exit."""
    global _pump_thread
    _pump_stop.set()
    if _pump_thread is not None:
        _pump_thread.join(timeout)
    _pump_thread = None
    _pump_stop.clear()


def _pump(session, debug):
    """The only reader of libtorrent's alerts."""
    global _hash_requests
    retries = 0
    while not _pump_stop.is_set():
        session.wait_for_alert(500)
        popped = session.pop_alerts()
        # Windows picks a free TCP port, but another program can have the UDP port of that number to itself. libtorrent
        # then gives up on the address, and no peer can be reached from it: open what is missing on another port.
        if retries < LISTEN_RETRIES and any(isinstance(a, lt.listen_failed_alert) for a in popped):
            retries += 1
            session.reopen_network_sockets(0)
        for a in popped:
            if isinstance(a, lt.cache_flushed_alert):
                with _flush:
                    key = _key(a.handle)
                    _flush_done[key] = _flush_done.get(key, 0) + 1
                    _flush.notify_all()
            if isinstance(a, lt.save_resume_data_alert):
                with _resume_cv:
                    _resume[_key(a.handle)] = lt.bencode(a.resume_data)
                    _resume_cv.notify_all()
            if isinstance(a, lt.session_stats_alert):
                _hash_requests = a.values["ses.num_outgoing_hash_request"]
            if isinstance(a, (lt.dht_bootstrap_alert, lt.dht_mutable_item_alert, lt.dht_put_alert)):
                _dht_alert(a)
            if debug:
                msg = a.message()
                if not any(k in msg or k in type(a).__name__ for k in _NOISY):
                    print(f"[lt] {msg[:220]}", file=sys.stderr, flush=True)


def _key(handle):
    """The torrent's own key for the flush and resume waits: the best infohash (v1 for a v1-only
    torrent, the v2 hash for anything v2). Keying by v1 alone files every v2-only torrent (each
    per-file swarm is one) under the same all-zeros hash, so one torrent's flush alert or resume
    data could answer another's wait."""
    return str(handle.info_hashes().get_best())


def flush_to_disk(h, timeout=30):
    key = _key(h)
    with _flush_one_at_a_time, _flush:
        before = _flush_done.get(key, 0)
        h.flush_cache()
        if not _flush.wait_for(lambda: _flush_done.get(key, 0) > before, timeout):
            raise TimeoutError("libtorrent didn't confirm the file was written to disk")


def resume_data(h, timeout=10, flags=0):
    """Bencoded resume data, so a re-added handle trusts what is already on disk instead of re-hashing it.

    flags is passed through to save_resume_data. Callers that omit it keep the previous behavior."""
    key = _key(h)
    with _resume_cv:
        _resume.pop(key, None)
        h.save_resume_data(flags)
        if not _resume_cv.wait_for(lambda: key in _resume, timeout):
            return None
        return _resume.pop(key)


def hash_requests(session):
    """How often peers were asked for hashes, as of the last call."""
    session.post_session_stats()
    return _hash_requests


def _dht_alert(a):
    global _dht_ready
    with _dht:
        if isinstance(a, lt.dht_bootstrap_alert):
            _dht_ready = True
        elif isinstance(a, lt.dht_put_alert):
            _dht_puts[(a.public_key, a.salt)] = (a.seq, a.num_success)
        else:
            key = (a.key, a.salt)
            seq, item, authoritative = _dht_items.get(key, (-1, b"", False))
            if a.item and a.seq > seq:
                seq, item = a.seq, a.item
            _dht_items[key] = (seq, item, authoritative or a.authoritative)
        _dht.notify_all()


def dht_get(session, public_key, salt, timeout):
    """(seq, item) of the newest mutable item the DHT answered within timeout, or None."""
    key, deadline = (public_key, salt), time.monotonic() + timeout
    with _dht:
        _dht.wait_for(lambda: _dht_ready, timeout)  # a get sent before bootstrap finds nothing
        _dht_items.pop(key, None)
        session.dht_get_mutable_item(public_key, salt)
        _dht.wait_for(lambda: _dht_items.get(key, (0, b"", False))[2], max(0, deadline - time.monotonic()))
        seq, item, _ = _dht_items.pop(key, (-1, b"", False))
    return (seq, item) if item else None


def dht_put(session, private_key, public_key, data, salt, timeout):
    """(seq, nodes stored) once the put completes, or None. libtorrent signs it and picks the next seq."""
    key, deadline = (public_key, salt), time.monotonic() + timeout
    with _dht:
        _dht.wait_for(lambda: _dht_ready, timeout)
        _dht_puts.pop(key, None)
        session.dht_put_mutable_item(private_key, public_key, data, salt)
        _dht.wait_for(lambda: key in _dht_puts, max(0, deadline - time.monotonic()))
        return _dht_puts.pop(key, None)

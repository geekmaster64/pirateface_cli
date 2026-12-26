"""Peer and stat introspection: progress thread and the download wait. Split from torrent.py."""

import time

import libtorrent as lt

from pirateface import ui
from pirateface.client.torrent.helpers import _torrent_error
from pirateface.client.torrent.state import _handles, _lock, _wanted


def _wanted_progress(h, wanted):
    """(files done, bytes done, bytes in total) over the wanted files."""
    fs = h.torrent_file().files()
    progress = h.file_progress(lt.torrent_handle.piece_granularity)
    total = sum(fs.file_size(i) for i in wanted)
    done = sum(min(progress[i], fs.file_size(i)) for i in wanted)
    files_done = sum(progress[i] >= fs.file_size(i) for i in wanted)
    return files_done, done, total


def _note_senders(h, sent, last_seen, now):
    """Update sent (connection -> bytes) and, for each source that sent more since, last_seen."""
    for p in h.get_peer_info():
        conn = tuple(p.ip)
        if p.total_download > sent.get(conn, 0):
            last_seen[(conn[0], p.connection_type != lt.peer_info.standard_bittorrent)] = now
        sent[conn] = p.total_download


def _recent_sources_label(last_seen, now, recent):
    active = [web for (_, web), t in last_seen.items() if now - t < recent]
    return ui.sources_label(any(active), active.count(False))


def _close_bar(bar):
    if bar is not None:
        bar.close()


def _show_status(repo_id, h, every=0.5, recent=3.0):
    """Sources = who sent bytes recently, not who is connected: the web seed reconnects per file and flickers."""
    sent = {}
    last_seen = {}
    bar = None
    while True:
        time.sleep(every)
        try:
            with _lock:
                wanted = list(_wanted.get(repo_id, ()))
                current = _handles.get(repo_id)
            # Stop if this handle was replaced (e.g. re-added after going finished).
            if current is not h:
                _close_bar(bar)
                return
            files_done, done, total = _wanted_progress(h, wanted)
            if not wanted or files_done == len(wanted):
                _close_bar(bar)
                bar = None
                continue
            now = time.monotonic()
            _note_senders(h, sent, last_seen, now)
            label = _recent_sources_label(last_seen, now, recent)
            if bar is None:
                bar = ui.repo_progress(repo_id)
            bar.total, bar.n = total, done
            ui.set_status(
                bar,
                f"{files_done}/{len(wanted)} files · {done / 1e6:.1f}/{total / 1e6:.1f} MB · {label} · {h.status().download_rate / 1e6:.1f} MB/s",
            )
        except Exception:
            # The handle can disappear while this thread is reading it; the download
            # thread reports real failures, so stop quietly here.
            _close_bar(bar)
            return


def _wait_for_download(h, i, size, stall_timeout):
    """Block until file i has size bytes; fail on a torrent error or on no bytes arriving (a stall -- not
    on no piece finishing, which a slow but live swarm can exceed)."""
    last_received, last_change = -1, time.monotonic()
    while h.file_progress(lt.torrent_handle.piece_granularity)[i] < size:
        st = h.status()
        if st.errc.value():
            raise _torrent_error(st.errc)
        if st.total_payload_download != last_received:
            last_received, last_change = st.total_payload_download, time.monotonic()
        elif time.monotonic() - last_change > stall_timeout:
            raise TimeoutError(f"stalled for {stall_timeout:.0f}s")
        time.sleep(0.25)

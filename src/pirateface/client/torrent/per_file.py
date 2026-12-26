"""A v2 file fetched through its per-file torrent (/api/files/<root>): the peers of every upload with the file."""

import time

import libtorrent as lt

from pirateface import ui
from pirateface.client import alerts, api
from pirateface.client.files import real_files
from pirateface.client.torrent.helpers import _torrent_error
from pirateface.client.torrent.session import _get_session, apply_torrent_flags
from pirateface.config import MIN_FILE_BYTES


def _shared(listed, model_ti):
    """True when another listed upload also has the file: otherwise the model's swarm has every peer."""
    own = {str(model_ti.info_hashes().v1), str(model_ti.info_hashes().v2)}
    return any(s.get("infohash") not in own for s in listed.get("siblings") or ())


def _torrent(root, size, model_ti):
    """The file's per-file torrent and its file index, or None when the site does not list exactly this file
    or no other upload has it."""
    listed = api.file_root(root)
    if not listed or not _shared(listed, model_ti):
        return None
    data = api.download(listed["torrent"])
    if not data:
        return None
    ti = lt.torrent_info(data)
    fs = ti.files()
    real = real_files(fs)
    if len(real) != 1 or str(fs.root(real[0])) != root or fs.file_size(real[0]) != size:
        return None
    return ti, real[0]


def _wait(h, i, size, label, stall_timeout):
    """Block until file i is whole; raise TimeoutError when no bytes arrive for stall_timeout."""
    bar = ui.repo_progress(label)
    last, changed = -1, time.monotonic()
    try:
        while (done := h.file_progress(lt.torrent_handle.piece_granularity)[i]) < size:
            st = h.status()
            if st.errc.value():
                raise _torrent_error(st.errc)
            if st.total_payload_download != last:
                last, changed = st.total_payload_download, time.monotonic()
            elif time.monotonic() - changed > stall_timeout:
                raise TimeoutError(f"stalled for {stall_timeout:.0f}s")
            bar.total, bar.n = size, done
            ui.set_status(
                bar, f"per-file swarm · {done / 1e6:.1f}/{size / 1e6:.1f} MB · {st.download_rate / 1e6:.1f} MB/s"
            )
            time.sleep(0.25)
    finally:
        bar.close()


def fetch(model_ti, i, save_path, label, stall_timeout):
    """Write file i of the model torrent under save_path from its per-file swarm. False when the file has
    no per-file torrent (v1 only, under 1 MiB, not listed, no other upload) or its swarm stalled: the model torrent takes it."""
    fs = model_ti.files()
    size, root = fs.file_size(i), fs.root(i)
    if size < MIN_FILE_BYTES or root.is_all_zeros():
        return False
    h = None
    try:
        found = _torrent(str(root), size, model_ti)
        if found is None:
            return False
        ti, j = found
        atp = lt.add_torrent_params()
        atp.ti = ti
        atp.save_path = str(save_path)
        atp.renamed_files = {j: fs.file_path(i)}  # where the model torrent would have written it
        atp.flags |= lt.torrent_flags.duplicate_is_error  # a parallel fetch of the same file takes the model's swarm
        h = _get_session().add_torrent(apply_torrent_flags(atp))
        _wait(h, j, size, label, stall_timeout)
        alerts.flush_to_disk(h)
        return True
    except (KeyError, TypeError, RuntimeError, TimeoutError) as e:
        print(f"[pirateface] {label}: per-file swarm: {e}; trying the model's swarm")
        return False
    finally:
        if h is not None:
            _get_session().remove_torrent(h)

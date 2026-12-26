"""BitTorrent download path: session/handle lifecycle, metainfo, peer stats, pure helpers.

Split from torrent.py; the public surface (fetch_file, swarm_files and the names other modules import)
stays here. Bodies are unchanged; only imports and re-exports moved.
"""

import contextlib
from pathlib import Path

import libtorrent as lt

from pirateface import config
from pirateface._internal.atomic import write_bytes
from pirateface.client import alerts
from pirateface.client.files import NotInTorrent, Unavailable, Unsafe, _file_index, _relative, files_in, real_files
from pirateface.client.torrent import per_file
from pirateface.client.torrent.handle import _handle, _revive_if_finished
from pirateface.client.torrent.helpers import _pieces_for
from pirateface.client.torrent.session import _cleanup
from pirateface.client.torrent.state import _active, _idle_cv, _lock, _setup_lock, _wanted
from pirateface.client.torrent.stats import _wait_for_download

__all__ = [
    "NotInTorrent",
    "Unavailable",
    "Unsafe",
    "_cleanup",
    "fetch_file",
    "files_in",
    "real_files",
    "save_torrent",
    "swarm_files",
]


def swarm_files(repo_id, magnet=None, where=None, accept_terms=None):
    """(path, size) for each real file in the repo's torrent, BEP 47 pad files left out.

    Opens (or reuses) the handle, so this is how a caller finds out what a swarm actually carries before
    promising a download from it: a repo can be in the index while its torrent holds only some files.
    """
    with _setup_lock(repo_id):
        h = _handle(repo_id, magnet=magnet, where=where, accept_terms=accept_terms)
        ti = h.torrent_file()
        fs = ti.files()
        return [(_relative(ti, i), fs.file_size(i)) for i in real_files(fs)]


def save_torrent(path, repo_id=None, magnet=None, accept_terms=None):
    """Write the swarm's metainfo to path, the info dict only: no announce list. The handle has to exist
    already (this runs after a download), so a repo that is not on Pirate Face saves nothing."""
    h = _handle(repo_id, magnet=magnet, accept_terms=accept_terms)
    write_bytes(path, lt.bencode({"info": lt.bdecode(h.torrent_file().info_section())}))


def _open(repo_id, filename, magnet, accept_terms):
    """(handle, torrent info, file index, size, path) of one file of the repo's torrent. Callers hold _setup_lock."""
    h = _handle(repo_id, magnet=magnet, accept_terms=accept_terms)
    h = _revive_if_finished(repo_id, h, magnet, accept_terms=accept_terms)
    ti = h.torrent_file()
    i = _file_index(ti, filename)
    if i is None:
        raise NotInTorrent("not in the torrent")
    fs = ti.files()
    return h, ti, i, fs.file_size(i), Path(h.status().save_path) / fs.file_path(i)


def _begin_fetch(repo_id, h, ti, i):
    """Ask the swarm for file i and count one more fetch in flight. Callers hold _setup_lock."""
    # Set all priorities in one call (all-skipped for a moment drops the web seed), from our own set:
    # libtorrent applies them lazily, so reading them back across threads loses updates.
    # Keep accumulating wanted files: from_pretrained fetches several files in parallel.
    with _lock:
        wanted = _wanted.setdefault(repo_id, set())
        wanted.add(i)
        h.prioritize_pieces(_pieces_for(ti, wanted))
        # Counted only after the priorities are in place: an exception above
        # must not leave a phantom in-flight fetch behind.
        _active[repo_id] = _active.get(repo_id, 0) + 1


def _unwant(repo_id, h, ti, i):
    """Stop asking for file i after its fetch failed, unless another fetch of the repo is in flight."""
    # A failed fetch must not leave its file wanted forever: at priority 4 the
    # torrent never reaches "finished" again, which would disable the re-add path.
    with _idle_cv:
        wanted = _wanted[repo_id]
        if i in wanted and _active.get(repo_id, 0) <= 1:
            wanted.discard(i)
            with contextlib.suppress(Exception):
                h.prioritize_pieces(_pieces_for(ti, wanted))


def _end_fetch(repo_id):
    """Count one fetch less in flight and wake whoever waits for the repo to go idle."""
    with _idle_cv:
        _active[repo_id] -= 1
        _idle_cv.notify_all()


def fetch_file(repo_id, filename, stall_timeout=config.STALL_TIMEOUT, magnet=None, accept_terms=None):
    with _setup_lock(repo_id):
        h, ti, i, size, path = _open(repo_id, filename, magnet, accept_terms)
    done = h.file_progress(lt.torrent_handle.piece_granularity)[i] >= size
    if not done and per_file.fetch(ti, i, h.status().save_path, filename, stall_timeout):
        return path  # the model's handle shows the file at 0% until it rechecks: it does not seed it yet

    with _setup_lock(repo_id):
        h, ti, i, size, path = _open(repo_id, filename, magnet, accept_terms)
        _begin_fetch(repo_id, h, ti, i)
    try:
        _wait_for_download(h, i, size, stall_timeout)
        alerts.flush_to_disk(h)
        return path
    except BaseException:
        _unwant(repo_id, h, ti, i)
        raise
    finally:
        _end_fetch(repo_id)

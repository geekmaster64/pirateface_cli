"""Files recorded complete in the manifest also seed through their per-file torrent (/api/files/<root>), which every upload of the file shares.
They are added once the model's torrent has verified the file, and hash-checked unless saved resume data still matches it."""

import contextlib
import time

import libtorrent as lt

from pirateface import ui
from pirateface.client import api
from pirateface.client.api import transport as api_transport
from pirateface.client.files import _file_index, real_files
from pirateface.client.torrent.per_file import shared_upload, single_file_torrent
from pirateface.client.torrent.session import _get_session
from pirateface.config import MIN_FILE_BYTES
from pirateface.fleet import hash_trees
from pirateface.fleet.resume import forget, prepare
from pirateface.fleet.store import torrent_dir

NOT_SHARED_FOR = 6 * 3600  # a file the site does not list, or lists for no other upload, is looked up again after this
_not_shared = {}  # (infohash, path) -> time.monotonic() before which the entry's file is not looked up again


def _wanted(entry):
    return not entry.partial and len(entry.file_root) == 64 and entry.size_bytes >= MIN_FILE_BYTES


def _verified(entry, handles):
    """True when the model's torrent has verified the whole file."""
    h = handles.get(entry.infohash)
    if h is None or not h.status().has_metadata:
        return False
    ti = h.torrent_file()
    if ti is None:
        return False
    i = _file_index(ti, entry.path)
    if i is None:  # a torrent of one file in a folder keeps the folder in the name
        i = _file_index(ti, f"{ti.name()}/{entry.path}")
    return i is not None and h.file_progress(lt.torrent_handle.piece_granularity)[i] == ti.files().file_size(i)


def _load(listed, entry):
    """The per-file torrent, or None when it does not describe exactly the manifest entry's file."""
    found = single_file_torrent(listed, entry.file_root, entry.size_bytes)
    return found[0] if found else None


def _params(ti, entry, fleet_dir):
    atp = lt.add_torrent_params()
    atp.ti = ti
    atp.save_path = str(torrent_dir(fleet_dir, entry.infohash) / entry.torrent_name)
    atp.renamed_files = {real_files(ti.files())[0]: entry.path}  # the site may name the file differently
    # Never download: the file on disk belongs to the model's torrent too. No seed mode: the site's per-file
    # torrents carry no piece layers, so only a hash check, or resume data saved after one, gives libtorrent the
    # hashes downloaders ask for. A torrent the session already has belongs to something else: leave() must not remove it.
    atp.flags |= lt.torrent_flags.upload_mode | lt.torrent_flags.duplicate_is_error
    return atp


def _join(entry, fleet_dir, model_ti):
    if model_ti is None:
        return None
    key = (entry.infohash, entry.path)  # per entry: whether another upload has the file depends on the model's own
    if time.monotonic() < _not_shared.get(key, 0):
        return None
    listed = api.file_root(entry.file_root)
    if listed is None and time.monotonic() < api_transport._down_until:
        return None  # the site did not answer: look it up again on the next sync
    if not listed or not shared_upload(listed, model_ti):
        _not_shared[key] = time.monotonic() + NOT_SHARED_FOR
        return None
    ti = _load(listed, entry)
    if ti is None:
        return None
    atp, _resumed = prepare(_params(ti, entry, fleet_dir), fleet_dir, entry)
    try:
        # The same watcher as a model torrent. A per-file .torrent has no piece layers, so libtorrent
        # builds a hash tree for the file. On a node with hundreds of files that is gigabytes, unwatched.
        return hash_trees.add(atp)
    except BaseException:  # not in file_handles, so leave() would never drop its record
        forget(fleet_dir, key)
        raise


def leave(key, fleet_dir, file_handles):
    """Remove one per-file torrent from the session. Call it before deleting the file."""
    forget(fleet_dir, key)
    _not_shared.pop(key, None)
    h = file_handles.pop(key, None)
    if h is None:
        return
    with contextlib.suppress(RuntimeError):  # already removed from the session
        if isinstance(h, hash_trees.Handle):
            hash_trees.remove(h)  # also tells the watcher this torrent is gone
        else:
            _get_session().remove_torrent(h)


def sync(entries, fleet_dir, handles, file_handles):
    """Remove the per-file torrents of files no longer complete in the manifest, and add one per pieces root
    for verified files. file_handles maps (infohash, path) to a handle."""
    complete = {(entry.infohash, entry.path): entry for entry in entries if _wanted(entry)}
    for key in set(file_handles) - set(complete):
        leave(key, fleet_dir, file_handles)
    joined_roots = {complete[key].file_root for key in file_handles}
    for key, entry in complete.items():
        if key in file_handles or entry.file_root in joined_roots:
            continue
        try:
            h = _verified(entry, handles) and _join(entry, fleet_dir, handles[entry.infohash].torrent_file())
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
            what = f"{ui.printable(entry.repo_id)} {ui.printable(entry.path)}"
            print(f"[pirateface] smart-seed: {what}: per-file swarm not joined: {e}")
            continue
        if h:
            file_handles[key] = h
            joined_roots.add(entry.file_root)

"""Resume data for a clean Smart Seeding restart.

libtorrent's resume data records which pieces are done, not each file's size or modification time. It is saved
behind a list of those, taken before libtorrent checked the files, and used only while every file still matches."""

import json
import sys
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface._internal.atomic import write_bytes
from pirateface.client import alerts
from pirateface.fleet.store import RESUME_DIR, is_resume_data, torrent_dir

_COMPLETE = (lt.torrent_status.seeding, lt.torrent_status.finished)
_MIN_CAP = 8 * 1024 * 1024
_UNSURE = "unsure"  # in place of a file's size and time: equal to no file on disk
_expected = {}  # (fleet dir, infohash) -> the files as they were before libtorrent checked them, or once it had fetched them


def expect(fleet_dir, infohash, ti):
    """Record the files as they are now. Call it before libtorrent checks them, so a later change shows."""
    _expected[fleet_dir, infohash] = _snapshot(fleet_dir, infohash, ti)


def forget(fleet_dir, infohash):
    """Drop the record of a torrent that left the session, or whose check may begin before a new one is taken."""
    _expected.pop((fleet_dir, infohash), None)


def expect_fetched(fleet_dir, infohash, ti, fetched=(), unsure=()):
    """After a fetch, add the files it created to the record. What was recorded before stays as it is, also for a part
    file, and also when it is gone: if it differs now, the fetch may have written it or something else changed it, so
    the next start checks the torrent.
    fetched: the indexes of the files a fetch got whole. unsure: those that a fetch which ended early has bytes of.
    These, and any file such a fetch left behind, may have changed or gone since their bytes were verified, so nothing
    on disk counts as good for them."""
    files = _expected.get((fleet_dir, infohash))
    if files is None:
        return
    now, fs = _snapshot(fleet_dir, infohash, ti), ti.files()
    if not fetched:
        files.update((_name(fs, i), _UNSURE) for i in unsure)
        files.update((path, _UNSURE) for path, record in now.items() if record and not files.get(path))
        return
    for i in fetched:
        path = _name(fs, i)
        if not files.get(path):
            files[path] = now[path] or (_UNSURE if fs.file_size(i) else None)  # gone already, or empty and never made
    for path in now.keys() - files.keys():  # a part file: every file of the torrent is in the record
        files[path] = now[path]


def _name(fs, i):
    return Path(fs.file_path(i)).as_posix()


def save_resume(fleet_dir, held, handles):
    """Write resume data for every complete held torrent whose files did not change since they were checked."""
    infohashes = {entry.infohash for entry in held.entries if not entry.partial} & handles.keys()
    saved, failures = 0, []
    for infohash in infohashes:
        try:
            saved += _save_one(fleet_dir, infohash, handles[infohash])
        except Exception as e:
            failures.append(f"[pirateface] smart-seed: no resume data for {infohash}: {e}")

    def report():
        for line in failures:
            print(line, file=sys.stderr)
        print(
            f"[pirateface] smart-seed: saved resume data for {saved} of {len(infohashes)} held torrents; "
            "the next start checks any others",
            flush=True,
        )

    if infohashes:
        ui.briefly(report)
    return saved


def _save_one(fleet_dir, infohash, handle):
    files = _expected.get((fleet_dir, infohash))
    with handle.lock:  # hash_trees may be saving resume data of the same torrent, to add it again
        if files is None or handle.status().state not in _COMPLETE:
            return False
        ti = handle.torrent_file()
        blob = alerts.resume_data(handle, flags=int(lt.save_resume_flags_t.flush_disk_cache))
    if not blob or _snapshot(fleet_dir, infohash, ti) != files:
        return False
    data = json.dumps(files).encode() + b"\n" + blob
    if len(data) > _cap(ti):
        raise ValueError(f"{len(data)} bytes is over the {_cap(ti)} byte limit")
    # 0600: the trackers can include this account's own announce URL.
    write_bytes(_path(fleet_dir, infohash), data, mode=0o600)
    return True


def prepare(atp, fleet_dir, infohash):
    """(the params to add a held torrent with, whether saved resume data spares its files the check)."""
    if atp.ti is None:
        forget(fleet_dir, infohash)
        return atp, False
    if resumed := attach_resume(atp, fleet_dir, infohash):
        return resumed, True
    expect(fleet_dir, infohash, atp.ti)
    return atp, False


def attach_resume(atp, fleet_dir, infohash):
    """The params to add when saved resume data still matches the files, else None. They are read_resume_data's own
    object, so its hash trees stay with the piece list: without them one bad byte fails every piece."""
    path = _path(fleet_dir, infohash)
    try:
        if path.stat().st_size > _cap(atp.ti):
            return None
        head, _, blob = path.read_bytes().partition(b"\n")
        files = json.loads(head)
        if files != _snapshot(fleet_dir, infohash, atp.ti):
            return None
        parsed = lt.read_resume_data(blob)
        if str(parsed.info_hashes.get_best()) != str(atp.ti.info_hashes().get_best()):
            return None
    except Exception:  # missing or damaged: the files are checked instead
        return None
    parsed.ti, parsed.save_path, parsed.flags, parsed.trackers = atp.ti, atp.save_path, atp.flags, list(atp.trackers)
    _expected[fleet_dir, infohash] = files
    return parsed


def prune_resume(fleet_dir, held):
    """Delete resume files of torrents no longer held, and temp files a killed save left."""
    folder = fleet_dir / RESUME_DIR
    if folder.is_symlink():  # what is behind it is the user's
        return
    keep = {_path(fleet_dir, entry.infohash) for entry in held.entries}
    for path in folder.glob("*"):
        if path not in keep and is_resume_data(fleet_dir, path):
            path.unlink(missing_ok=True)


def _path(fleet_dir, infohash):
    return fleet_dir / RESUME_DIR / f"{infohash}.resume"


def _cap(ti):
    """Resume data is about 0.2% of a torrent."""
    return max(_MIN_CAP, ti.total_size() // 100)


def _snapshot(fleet_dir, infohash, ti):
    """{path: [size, mtime] or None} of every torrent file and libtorrent's part file."""
    root, fs = torrent_dir(fleet_dir, infohash), ti.files()
    files = {}
    for path in [root / fs.file_path(i) for i in range(fs.num_files())] + list(root.glob(".*.parts")):
        try:
            st = path.stat()
            record = [st.st_size, st.st_mtime_ns]
        except OSError:
            record = None
        files[path.relative_to(root).as_posix()] = record
    return files

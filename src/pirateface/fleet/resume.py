"""Resume data for a Smart Seeding restart.

libtorrent's resume data records which pieces are done, not each file's size or modification time. It is saved
behind a list of those, taken before libtorrent checked the files, and used only while every file still matches.
A torrent that has finished its check is saved while pf is still running: a kill does not reach the save on the
way out, and the next start would otherwise read every file again.

A held torrent is named here by its infohash. The per-file torrent of a held file (fleet/per_file.py) is named by that
file's manifest entry, and its record by the entry's (infohash, path): it reads the one file in the model's folder."""

import contextlib
import json
import os
import stat
import sys
import threading
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface._internal.atomic import write_bytes
from pirateface._internal.files import is_link
from pirateface.client import alerts
from pirateface.fleet.store import RESUME_DIR, file_path, is_resume_data, torrent_dir

_COMPLETE = (lt.torrent_status.seeding, lt.torrent_status.finished)
_MIN_CAP = 8 * 1024 * 1024
# libtorrent's bdecode refuses a buffer larger than this with bdecode:6, "bencoded item count limit exceeded".
# Resume data for a large v2 torrent holds hash trees and can exceed it. A higher token limit does not help.
_BDECODE_MAX = (1 << 29) - 1
_UNSURE = "unsure"  # in place of a file's size and time: equal to no file on disk
_expected = {}  # (fleet dir, infohash or (infohash, path)) -> the files as they were before libtorrent checked them, or once it had fetched them
_saved_record = {}  # (fleet dir, record key) -> token of the record last written, or ("error", token)
_save_lock = threading.Lock()  # one save at a time: two waiters would take each other's resume alert


class _OverCapError(ValueError):
    """The resume data is over the size limit, so the next save will not fit either."""


def _record_key(torrent):
    return torrent if isinstance(torrent, str) else (torrent.infohash, torrent.path)


def expect(fleet_dir, torrent, ti):
    """Record the files as they are now. Call it before libtorrent checks them, so a later change shows."""
    _expected[fleet_dir, _record_key(torrent)] = _snapshot(fleet_dir, torrent, ti)


def forget(fleet_dir, key):
    """Drop the record of a torrent that left the session, or whose check may begin before a new one is taken.
    key: its infohash, or the (infohash, path) of a per-file torrent."""
    _expected.pop((fleet_dir, key), None)
    _saved_record.pop((fleet_dir, key), None)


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
            record, size = now[path], fs.file_size(i)
            if record and record[0] == size:
                files[path] = record
            else:
                files[path] = _UNSURE if size or record else None  # gone, wrong size, or empty and never made
    for path in now.keys() - files.keys():  # a part file: every file of the torrent is in the record
        files[path] = now[path]


def _discard(dest):
    """Remove a resume file that no longer matches the files. A symlink is left alone."""
    if dest is None or is_link(dest):
        return
    with contextlib.suppress(OSError):
        if dest.is_file():
            dest.unlink()


def _safe_dest(fleet_dir, torrent):
    """Target path when it stays inside fleet_dir/resume and neither folder nor file is a symlink or junction."""
    folder, dest = fleet_dir / RESUME_DIR, _path(fleet_dir, torrent)
    if dest.parent != folder or "\\" in dest.name or is_link(folder) or is_link(dest):
        return None
    return dest


def _name(fs, i):
    return Path(fs.file_path(i)).as_posix()


def _complete_handles(held, handles, file_handles):
    """(torrent, handle) of every complete held torrent and of the per-file torrent of each complete held file."""
    file_handles = file_handles or {}
    whole = {(entry.infohash, entry.path): entry for entry in held.entries if not entry.partial}
    torrents = [(infohash, handles[infohash]) for infohash in {infohash for infohash, _ in whole} & handles.keys()]
    torrents += [(entry, file_handles[key]) for key, entry in whole.items() if key in file_handles]
    return torrents


def save_resume(fleet_dir, held, handles, file_handles=None):
    """Write resume data for every complete held torrent whose files did not change since they were checked, and for
    the per-file torrents (file_handles) of complete held files."""
    with _save_lock:  # the way out waits for a check that is being saved, instead of sharing its alert
        torrents = _complete_handles(held, handles, file_handles)
        saved, failures = 0, []
        for torrent, handle in torrents:
            try:
                saved += _save_one(fleet_dir, torrent, handle)
            except Exception as e:
                failures.append(f"[pirateface] smart-seed: no resume data for {_path(fleet_dir, torrent).stem}: {e}")

        def report():
            for line in failures:
                print(line, file=sys.stderr)
            print(
                f"[pirateface] smart-seed: saved resume data for {saved} of {len(torrents)} held torrents; "
                "the next start checks any others",
                flush=True,
            )

        if torrents:
            ui.briefly(report)
        return saved


def save_checked(fleet_dir, held, handles, file_handles=None):
    """Save resume data for held torrents whose check has finished, while pf is still running.

    A kill never reaches save_resume. One that already finished is written here, and a later start skips its
    files. A file that has changed since the check is not kept. Returns how many were written this call.
    Does nothing if a save is already in progress, so the way out is not blocked on this call."""
    if not _save_lock.acquire(blocking=False):
        return 0
    saved, failures, saved_lines = 0, [], []
    try:
        for torrent, handle in _complete_handles(held, handles, file_handles):
            key = (fleet_dir, _record_key(torrent))
            record = _expected.get(key)
            if record is None:
                continue
            token = json.dumps(record, sort_keys=True)
            dest = _safe_dest(fleet_dir, torrent)
            previous = _saved_record.get(key)
            if previous == ("error", token) or (previous == token and dest is not None and dest.is_file()):
                continue
            try:
                wrote = _save_one(fleet_dir, torrent, handle)
            except Exception as e:
                if isinstance(e, _OverCapError):  # over the cap will not succeed on the next pass
                    _saved_record[key] = ("error", token)
                failures.append(f"[pirateface] smart-seed: no resume data for {_path(fleet_dir, torrent).stem}: {e}")
                continue
            if not wrote:
                if dest is not None and not dest.is_file():
                    _saved_record.pop(key, None)  # it was dropped, or never written: try again once the check is done
                continue
            _saved_record[key] = token
            saved += 1
            if isinstance(torrent, str):
                repo = next((entry.repo_id for entry in held.entries if entry.infohash == torrent), torrent)
            else:
                repo = torrent.repo_id
            saved_lines.append(
                f"[pirateface] smart-seed: saved resume data for {ui.printable(repo)}; a restart can skip its check"
            )
    finally:
        _save_lock.release()
        for line in failures:
            print(line, file=sys.stderr)
        for line in saved_lines:
            ui.say(line)
    return saved


def _save_one(fleet_dir, torrent, handle):
    dest = _safe_dest(fleet_dir, torrent)
    if dest is None:
        return False
    files = _expected.get((fleet_dir, _record_key(torrent)))
    # hash_trees may be saving resume data of the same torrent, to add it again. It never touches a per-file one,
    # whose handle is libtorrent's own.
    with handle.lock if isinstance(torrent, str) else contextlib.nullcontext():
        if files is None:
            return False
        status = handle.status()
        errc = getattr(status, "errc", None)
        if status.state not in _COMPLETE or (errc and errc.value()):
            return False
        ti = handle.torrent_file()
        if ti is None:
            return False
        if _snapshot(fleet_dir, torrent, ti) != files:
            _discard(dest)  # a file changed after an earlier save: that resume data would skip a check it must not
            return False
        blob = alerts.resume_data(handle, flags=int(lt.save_resume_flags_t.flush_disk_cache))
    if _snapshot(fleet_dir, torrent, ti) != files:
        _discard(dest)  # a file changed during the save: that resume data would skip a check it must not
        return False
    if not blob:
        return False
    blob = _readable_resume(blob)
    if blob is None:
        return False
    data = json.dumps(files).encode() + b"\n" + blob
    if len(data) > _cap(ti):
        raise _OverCapError(f"{len(data)} bytes is over the {_cap(ti)} byte limit")
    # 0600: the trackers can include this account's own announce URL.
    write_bytes(dest, data, mode=0o600)
    return True


def prepare(atp, fleet_dir, torrent):
    """(the params to add a held torrent with, whether saved resume data spares its files the check)."""
    if atp.ti is None:
        forget(fleet_dir, _record_key(torrent))
        return atp, False
    if resumed := attach_resume(atp, fleet_dir, torrent):
        return resumed, True
    expect(fleet_dir, torrent, atp.ti)
    return atp, False


def attach_resume(atp, fleet_dir, torrent):
    """The params to add when saved resume data still matches the files, else None. They are read_resume_data's own
    object, so its hash trees stay with the piece list when the blob fits: without them one bad byte fails every piece.
    A blob over libtorrent's decode limit is loaded without those trees, which is the only way that blob can be read."""
    path = _safe_dest(fleet_dir, torrent)
    limit = _cap(atp.ti)
    try:
        if path is None:
            return None
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size > limit:
                return None
            with os.fdopen(fd, "rb") as f:
                fd = None
                raw = f.read(limit + 1)
        finally:
            if fd is not None:
                os.close(fd)
        if len(raw) > limit:
            return None
        head, _, blob = raw.partition(b"\n")
        files = json.loads(head)
        if files != _snapshot(fleet_dir, torrent, atp.ti) or not _opens(fleet_dir, torrent, files):
            return None
        blob = _readable_resume(blob)
        if blob is None:
            return None
        parsed = lt.read_resume_data(blob)
        if str(parsed.info_hashes.get_best()) != str(atp.ti.info_hashes().get_best()):
            return None
    except Exception:  # missing or damaged: the files are checked instead
        return None
    parsed.ti, parsed.save_path, parsed.flags = atp.ti, atp.save_path, atp.flags
    parsed.trackers, parsed.tracker_tiers = list(atp.trackers), list(atp.tracker_tiers)
    parsed.total_uploaded = parsed.total_downloaded = 0
    parsed.renamed_files = atp.renamed_files  # where a per-file torrent finds its file
    _expected[fleet_dir, _record_key(torrent)] = files
    return parsed


def prune_resume(fleet_dir, held):
    """Delete resume files of torrents no longer held, and temp files a killed save left."""
    folder = fleet_dir / RESUME_DIR
    with contextlib.suppress(OSError):
        if is_link(folder):  # what is behind it is the user's
            return
        keep = {_path(fleet_dir, entry.infohash) for entry in held.entries}
        keep |= {_path(fleet_dir, entry) for entry in held.entries if not entry.partial}
        for path in folder.glob("*"):
            with contextlib.suppress(OSError):
                if path not in keep and not is_link(path) and is_resume_data(fleet_dir, path):
                    path.unlink(missing_ok=True)


def _path(fleet_dir, torrent):
    """A per-file torrent's is named by the pieces root: one is open per root, whichever held copy it reads."""
    name = torrent if isinstance(torrent, str) else f"{torrent.file_root}.file"
    return fleet_dir / RESUME_DIR / f"{name}.resume"


def _cap(ti):
    """Resume data is about 0.2% of a torrent."""
    return max(_MIN_CAP, ti.total_size() // 100)


def _readable_resume(blob):
    """The resume blob libtorrent can decode, or None. A blob over the bdecode limit is kept only when dropping
    its hash trees brings it under that limit. The piece list stays, so a restart can skip the file check."""
    if len(blob) <= _BDECODE_MAX:
        return blob
    blob = _drop_trees(blob)
    return blob if len(blob) <= _BDECODE_MAX else None


def _drop_trees(blob):
    """The same resume dict without its trees entry. Walks the bencode so a blob over the decode limit can still
    be rewritten: libtorrent cannot parse that blob at all."""
    if not blob.startswith(b"d"):
        raise ValueError("resume data is not a bencoded dict")
    out = bytearray(b"d")
    at = 1
    while blob[at] != ord("e"):
        key_end = _bencode_end(blob, at)
        value_end = _bencode_end(blob, key_end)
        if blob[at:key_end].split(b":", 1)[1] != b"trees":
            out += blob[at:value_end]
        at = value_end
    out += b"e"
    return bytes(out)


def _bencode_end(data, at):
    """Offset just past the bencoded value that starts at `at`."""
    kind = data[at]
    if kind == ord("i"):
        return data.index(b"e", at) + 1
    if kind in (ord("l"), ord("d")):
        at += 1
        while data[at] != ord("e"):
            at = _bencode_end(data, at)
        return at + 1
    colon = data.index(b":", at)
    return colon + 1 + int(data[at:colon])


def _opens(fleet_dir, torrent, files):
    """False when a file the resume data names cannot be opened. Its size and modification time can still match,
    and trusting the data would skip the check that has to see the failure."""
    root = torrent_dir(fleet_dir, torrent) if isinstance(torrent, str) else Path(fleet_dir)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    for name, record in files.items():
        if record is None:
            continue
        try:
            fd = os.open(root / name, flags)
        except OSError:
            return False
        os.close(fd)
    return True


def _snapshot(fleet_dir, torrent, ti):
    """{path: [size, mtime] or None} of every torrent file and libtorrent's part file. Of a per-file torrent: the held
    file it reads, by its path in the Smart Seeding directory, so that another copy of the file is not taken for it."""
    if isinstance(torrent, str):
        root, fs = torrent_dir(fleet_dir, torrent), ti.files()
        paths = [root / fs.file_path(i) for i in range(fs.num_files())] + list(root.glob(".*.parts"))
    else:
        root, paths = Path(fleet_dir), [file_path(fleet_dir, torrent)]
    files = {}
    for path in paths:
        try:
            st = path.stat()
            record = [st.st_size, st.st_mtime_ns]
        except OSError:
            record = None
        files[path.relative_to(root).as_posix()] = record
    return files

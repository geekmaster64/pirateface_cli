"""Resume data for a clean Smart Seeding restart.

libtorrent 2.1 resume data records which pieces are done, not each file's size or modification time, so a
same-length overwrite would still look finished. The blob is saved next to a list of those sizes and times,
taken when the torrent finished verification. It is used only when every recorded file still matches.
Anything else is left for the ordinary check.

The on-disk record is raw resume bytes, not base64. A piece bitfield is about 0.2% of the torrent, so an
8 MiB cap would skip anything past a few gigabytes. The cap is 1% of the torrent, and at least 8 MiB.
Older base64 JSON records are still read.
"""

import base64
import contextlib
import json
import re
import sys
from pathlib import Path

import libtorrent as lt

from pirateface._internal.atomic import write_bytes
from pirateface.client import alerts
from pirateface.fleet.store import RESUME_DIR, file_path, on_disk, torrent_dir

_INFOHASH = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PART_FILE = re.compile(r"\.[0-9a-f]{40,64}\.parts")
_MAGIC = b"PFR1"
_MAX_RESUME_BYTES = 8 * 1024 * 1024  # floor for a small torrent; larger torrents scale with their size
_HEADER_SLACK = 1024 * 1024  # the file list in front of the blob; rejected before the blob is read
_COMPLETE = (lt.torrent_status.seeding, lt.torrent_status.finished)

# (fleet dir, infohash) -> file list snapshotted once the torrent was seeding or finished.
# save_resume compares against this and does not take its own: a file replaced during the run
# would otherwise be recorded as checked.
_verified = {}


def note_verified(fleet_dir, handles):
    """Remember each file's size and mtime once libtorrent is seeding or finished.

    The first time a torrent is in one of those states is the snapshot save_resume will trust.
    A later call does not refresh it."""
    noted = 0
    for infohash, handle in list(handles.items()):
        key = _vkey(fleet_dir, infohash)
        if key in _verified:
            continue
        try:
            status = handle.status()
            if not status.has_metadata or status.state not in _COMPLETE:
                continue
            files = _snapshot(fleet_dir, infohash, handle)
        except Exception:  # noqa: S112 - one unreadable handle is skipped; the others are still recorded
            continue
        if not files:
            continue
        _verified[key] = files
        noted += 1
    return noted


def save_resume(fleet_dir, held, handles):
    """Write resume data for every seeding or finished held torrent whose files still match the
    verified snapshot. A torrent that does not answer, or whose files changed, is skipped; the next
    start checks it."""
    groups = {}
    for entry in list(held.entries):
        if entry.partial or not on_disk(fleet_dir, entry):
            continue
        groups.setdefault(entry.infohash, []).append(entry)
    saved = 0
    for infohash, entries in groups.items():
        handle = handles.get(infohash)
        if handle is None:
            continue
        try:
            if _save_one(fleet_dir, infohash, entries, handle):
                saved += 1
        except Exception:
            print(
                f"[pirateface] smart-seed: no resume data for {infohash}; the next start will check it",
                file=sys.stderr,
            )
    if saved:
        print(f"[pirateface] smart-seed: saved resume data for {saved} held torrents")
    return saved


def _save_one(fleet_dir, infohash, entries, handle):
    status = handle.status()
    # Downloading, queued, allocating, or still checking: the piece list is not one to trust on the
    # next start. A clean stop leaves those for a full check.
    if not status.has_metadata or status.state not in _COMPLETE:
        return False
    verified = _verified.get(_vkey(fleet_dir, infohash))
    if verified is None:
        print(
            f"[pirateface] smart-seed: {infohash} was not verified; the next start will check it",
            file=sys.stderr,
        )
        return False
    if not _same_files(_snapshot(fleet_dir, infohash, handle), verified):
        print(
            f"[pirateface] smart-seed: {infohash} changed since it was verified; the next start will check it",
            file=sys.stderr,
        )
        return False
    cap = _resume_cap(_torrent_bytes(handle.torrent_file()))
    blob = alerts.resume_data(handle, flags=int(lt.save_resume_flags_t.flush_disk_cache))
    # The flush can update a modification time. A size change means the file was replaced, not
    # flushed, and must not be blessed.
    files = _snapshot(fleet_dir, infohash, handle)
    if not _same_sizes(files, verified):
        print(
            f"[pirateface] smart-seed: {infohash} changed since it was verified; the next start will check it",
            file=sys.stderr,
        )
        return False
    if not blob or not _covers(fleet_dir, infohash, files, entries):
        print(
            f"[pirateface] smart-seed: no resume data for {infohash}; the next start will check it",
            file=sys.stderr,
        )
        return False
    if len(blob) > cap:
        print(
            f"[pirateface] smart-seed: resume data for {infohash} is {len(blob)} bytes, "
            f"over the {cap} byte cap; the next start will check it",
            file=sys.stderr,
        )
        return False
    path = _resume_path(fleet_dir, infohash)
    if path is None:
        return False
    try:
        write_bytes(path, _encode(files, blob))
        legacy = _legacy_path(fleet_dir, infohash)
        if legacy is not None:
            legacy.unlink(missing_ok=True)
    except (OSError, ValueError) as e:
        print(f"[pirateface] smart-seed: could not save resume data for {infohash}: {e}", file=sys.stderr)
        return False
    return True


def attach_resume(atp, fleet_dir, infohash, entries):
    """The params to add when saved resume data still matches, else None.

    Those params are the object `read_resume_data` built, with this add's torrent info, save path,
    flags and trackers set on it. The hash trees stay with the piece lists. Copying the lists alone
    makes a later download reject every piece after one byte changes. False-shaped callers get None,
    so the torrent is added for a full check."""
    if atp.ti is None:
        return None
    loaded = _load(fleet_dir, infohash, entries, atp.ti)
    if loaded is None:
        return None
    blob, _files = loaded
    try:
        parsed = lt.read_resume_data(blob)
    except (RuntimeError, TypeError, ValueError, OverflowError):
        _reject(fleet_dir, infohash, "ignoring unreadable resume data")
        return None
    if not _same_torrent(parsed, atp.ti):
        _reject(fleet_dir, infohash, "ignoring resume data for a different torrent")
        return None
    parsed.ti = atp.ti
    parsed.save_path = atp.save_path
    parsed.flags = atp.flags
    parsed.trackers = list(atp.trackers)
    return parsed


def discard_resume(fleet_dir, infohash):
    """Drop saved resume data once nothing of this torrent is held."""
    paths = [
        path for path in (_resume_path(fleet_dir, infohash), _legacy_path(fleet_dir, infohash)) if path is not None
    ]
    if not paths:
        return
    for path in paths:
        path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        paths[0].parent.rmdir()
    _verified.pop(_vkey(fleet_dir, infohash), None)


def prune_resume(fleet_dir, held):
    """Delete resume files for infohashes the manifest does not hold.

    The resume directory is not part of the unrecorded-file sweep, so a torrent that was evicted or
    never recorded would otherwise leave its file there."""
    root = Path(fleet_dir) / RESUME_DIR
    if not root.is_dir():
        return 0
    keep = {entry.infohash for entry in held.entries}
    removed = 0
    try:
        names = list(root.iterdir())
    except OSError:
        return 0
    seen = set()
    for path in names:
        if not path.is_file():
            continue
        infohash = _infohash_of(path.name)
        if infohash is None or infohash in keep or infohash in seen:
            continue
        seen.add(infohash)
        discard_resume(fleet_dir, infohash)
        removed += 1
    return removed


def _resume_cap(torrent_bytes):
    """1% of the torrent, and at least 8 MiB. Measured resume data was about 0.2%."""
    return max(_MAX_RESUME_BYTES, torrent_bytes // 100)


def _torrent_bytes(ti):
    fs = ti.files()
    return sum(fs.file_size(i) for i in range(fs.num_files()))


def _encode(files, blob):
    meta = json.dumps({"files": files}).encode()
    if len(meta) > _HEADER_SLACK:
        raise ValueError("resume file list is too long")
    return _MAGIC + len(meta).to_bytes(4, "big") + meta + blob


def _parse_record(data):
    if data.startswith(_MAGIC):
        if len(data) < 8:
            raise ValueError
        meta_len = int.from_bytes(data[4:8], "big")
        if meta_len <= 0 or meta_len > _HEADER_SLACK or 8 + meta_len > len(data):
            raise ValueError
        body = json.loads(data[8 : 8 + meta_len])
        blob = data[8 + meta_len :]
        files = body["files"]
    else:
        body = json.loads(data)
        files = body["files"]
        blob = base64.b64decode(body["resume"], validate=True)
    if not isinstance(files, list) or not files or not blob or not all(_valid(item) for item in files):
        raise ValueError
    if len({item["path"] for item in files}) != len(files):
        raise ValueError
    return blob, files


def _load(fleet_dir, infohash, entries, ti):
    """(blob, files) when the saved record parses and every file still matches, else None.

    A missing file is the ordinary first start. A record that does not parse is removed. A record that
    parses but does not match the disk is kept; the next clean stop overwrites it, and this start checks.
    """
    binary = _resume_path(fleet_dir, infohash)
    legacy = _legacy_path(fleet_dir, infohash)
    if binary is not None and binary.is_file():
        path = binary
    elif legacy is not None and legacy.is_file():
        path = legacy
    else:
        return None
    cap = _resume_cap(_torrent_bytes(ti))
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > cap + _HEADER_SLACK:
        print(
            f"[pirateface] smart-seed: resume data for {infohash} is too large; checking its files",
            file=sys.stderr,
        )
        return None
    try:
        blob, files = _parse_record(path.read_bytes())
    except (OSError, ValueError, KeyError, TypeError):
        _reject(fleet_dir, infohash, "ignoring unreadable resume data")
        return None
    try:
        matched = _matches(fleet_dir, infohash, files, entries)
    except ValueError:
        _reject(fleet_dir, infohash, "ignoring resume data that names a path outside the torrent")
        return None
    if not matched:
        print(
            f"[pirateface] smart-seed: resume data for {infohash} does not match the files on disk; checking them",
            file=sys.stderr,
        )
        return None
    return blob, files


def _matches(fleet_dir, infohash, files, entries):
    root = torrent_dir(fleet_dir, infohash)
    present = []
    for item in files:
        path = _safe(root, item["path"])
        if path is None:
            raise ValueError
        try:
            is_file = path.is_file()
            st = path.stat() if is_file else None
        except OSError:
            return False
        if item["size"] is None:
            if is_file:
                return False
            continue
        if st is None or st.st_size != item["size"] or st.st_mtime_ns != item["mtime_ns"]:
            return False
        present.append(item)
    return _covers(fleet_dir, infohash, present, entries)


def _covers(fleet_dir, infohash, files, entries):
    """True when every completed on-disk held file of this torrent is one of the recorded present files."""
    root = torrent_dir(fleet_dir, infohash).resolve()
    present = {item["path"] for item in files if item["size"] is not None}
    saw = False
    for entry in entries:
        if entry.infohash != infohash or entry.partial or not on_disk(fleet_dir, entry):
            continue
        saw = True
        try:
            rel = file_path(fleet_dir, entry).resolve().relative_to(root).as_posix()
        except ValueError:
            return False
        if rel not in present:
            return False
    return saw


def _snapshot(fleet_dir, infohash, handle):
    """Every torrent file, present or absent, plus libtorrent's part file. An absent file has to stay
    absent: a file that appears later shares pieces with the ones this resume data would skip checking."""
    root = torrent_dir(fleet_dir, infohash)
    fs = handle.torrent_file().files()
    files = []
    seen = set()
    for i in range(fs.num_files()):
        rel = _rel_key(fs.file_path(i))
        if rel is None or rel in seen:
            continue
        seen.add(rel)
        files.append(_stat_record(root, rel))
    part = None
    if root.is_dir():
        for child in root.iterdir():
            if child.is_file() and _PART_FILE.fullmatch(child.name):
                part = child.name
                break
    if part is not None and part not in seen:
        files.append(_stat_record(root, part))
    elif f".{infohash}.parts" not in seen:
        files.append({"path": f".{infohash}.parts", "size": None, "mtime_ns": None})
    return files


def _same_files(left, right):
    return _keyed(left) == _keyed(right)


def _same_sizes(left, right):
    return {path: size for path, (size, _mtime) in _keyed(left).items()} == {
        path: size for path, (size, _mtime) in _keyed(right).items()
    }


def _keyed(files):
    return {item["path"]: (item["size"], item["mtime_ns"]) for item in files}


def _stat_record(root, rel):
    path = _safe(root, rel)
    if path is None or not path.is_file():
        return {"path": rel, "size": None, "mtime_ns": None}
    st = path.stat()
    return {"path": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _valid(item):
    if not isinstance(item, dict) or _rel_key(item.get("path")) != item.get("path"):
        return False
    size, mtime = item.get("size"), item.get("mtime_ns")
    if size is None and mtime is None:
        return True
    return _whole(size) and _whole(mtime)


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _rel_key(rel):
    if not isinstance(rel, str) or not rel:
        return None
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts:
        return None
    key = path.as_posix()
    return None if key in ("", ".") else key


def _safe(root, rel):
    key = _rel_key(rel)
    if key is None:
        return None
    root_resolved = root.resolve()
    path = (root / key).resolve()
    if not path.is_relative_to(root_resolved):
        return None
    return path


def _same_torrent(parsed, ti):
    try:
        left, right = parsed.info_hashes, ti.info_hashes()
        same_v1 = left.has_v1() and right.has_v1() and str(left.v1) == str(right.v1)
        same_v2 = left.has_v2() and right.has_v2() and str(left.v2) == str(right.v2)
    except Exception:
        return False
    return same_v1 or same_v2


def _vkey(fleet_dir, infohash):
    return (str(Path(fleet_dir).resolve()), infohash)


def _resume_path(fleet_dir, infohash):
    if not isinstance(infohash, str) or not _INFOHASH.fullmatch(infohash):
        return None
    return Path(fleet_dir) / RESUME_DIR / f"{infohash}.resume"


def _legacy_path(fleet_dir, infohash):
    if not isinstance(infohash, str) or not _INFOHASH.fullmatch(infohash):
        return None
    return Path(fleet_dir) / RESUME_DIR / f"{infohash}.json"


def _infohash_of(name):
    for suffix in (".resume", ".json"):
        if name.endswith(suffix) and _INFOHASH.fullmatch(name[: -len(suffix)]):
            return name[: -len(suffix)]
    return None


def _reject(fleet_dir, infohash, reason):
    print(f"[pirateface] smart-seed: {reason} for {infohash}; checking its files", file=sys.stderr)
    discard_resume(fleet_dir, infohash)

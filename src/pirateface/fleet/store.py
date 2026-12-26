"""The Smart Seeding directory's state: which files this command placed there, and what it may evict.

The manifest is the only record of ownership: eviction deletes files only when a manifest entry names
them and the plan's evict list also names them, so nothing outside the node's own placements is ever
touched. Files inside the directory that no entry names are counted against the budget and deleted only
when the operator chooses to at startup. Every path is re-checked against the Smart Seeding directory at
delete time."""

import contextlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from pirateface._internal.atomic import write_bytes
from pirateface.fleet.node import NODE_FILE

MANIFEST = "state.json"
LOCK_FILE = ".lock"
STAGE = (
    ".building"  # pf work --seed keeps each worker's unfinished files in files/ here, with the .torrent once submitted
)
LOCK_SLOTS = 64  # Windows has no shared lock: a sharing process takes one of these bytes, an exclusive one takes all
RESUME_DIR = "resume"  # saved libtorrent resume data. The user may have a folder of that name: see is_resume_data


class StoreError(Exception):
    """The Smart Seeding directory's manifest could not be read: the command refuses to run rather than guess
    what it owns."""


class DirectoryBusy(Exception):
    """Another process is using the Smart Seeding directory in a way this one cannot share."""


def _try_lock(fd, exclusive):
    if os.name == "nt":
        import msvcrt

        for first, count in [(0, LOCK_SLOTS)] if exclusive else [(slot, 1) for slot in range(LOCK_SLOTS)]:
            os.lseek(fd, first, os.SEEK_SET)
            with contextlib.suppress(OSError):
                msvcrt.locking(fd, msvcrt.LK_NBLCK, count)
                return
        raise BlockingIOError
    import fcntl

    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)


@contextlib.contextmanager
def lock(fleet_dir, *, exclusive=False):
    """Hold the Smart Seeding directory until the context exits. pf work --seed takes it exclusively, because each
    process keeps the manifest in memory and would overwrite the other's. pf smart-seed shares it, so it only
    refuses to start next to pf work --seed, and it still runs where the directory cannot be locked."""
    fd = None
    try:
        try:
            fd = os.open(Path(fleet_dir) / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
            _try_lock(fd, exclusive)
        except BlockingIOError as e:
            raise DirectoryBusy(f"{fleet_dir} is in use by another pf process; stop it or choose another --dir") from e
        except OSError:
            if exclusive:
                raise
        yield
    finally:
        if fd is not None:
            os.close(fd)  # closing releases the lock


@dataclass(frozen=True)
class HeldFile:
    path: str  # the file's path inside its torrent (what the plan names)
    file_root: str
    infohash: str
    repo_id: str
    torrent_name: str  # the folder the torrent writes under the Smart Seeding directory
    size_bytes: int
    partial: bool = False  # True when the file is only partly on disk: size_bytes is the actual on-disk size
    full_bytes: int = 0  # the whole size of a new download that pf has not finished, whatever later plans name
    stalled: bool = False  # that download got nowhere in this run. Not saved: a restart tries it once more


@dataclass
class Store:
    fleet_dir: Path
    entries: list = field(default_factory=list)
    queued: list = field(default_factory=list)  # the fetch jobs this cycle has not finished; never saved

    def load(self):
        """The manifest's entries; an empty Smart Seeding directory holds nothing."""
        manifest = self.fleet_dir / MANIFEST
        if not manifest.exists():
            return
        try:
            body = json.loads(manifest.read_text())
            # Beside the entries, not in them: pf 0.3.14 and older refuse an entry with a key they do not know.
            unfinished = body.get("unfinished", {})
            self.entries = [
                HeldFile(**{"full_bytes": unfinished.get(f"{entry['infohash']}/{entry['path']}", 0), **entry})
                for entry in body["entries"]
            ]
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise StoreError(f"could not read the Smart Seeding directory's manifest ({manifest}): {e}") from e
        self._migrate()

    def _migrate(self):
        """Move held files from the old shared layout, <fleet>/<info.name>/<path>, to their torrent's own folder.
        When two entries claim one old path the first takes it; the others are pruned and refetched, and
        libtorrent's check at startup demotes the first to a partial if the bytes were the other torrent's."""
        root = self.fleet_dir.resolve()
        moved = 0
        for entry in self.entries:
            new = file_path(self.fleet_dir, entry)
            old = self.fleet_dir / entry.torrent_name / entry.path
            if new.exists() or not old.is_file():
                continue
            source = old.resolve()
            if not (source.is_relative_to(root) and new.resolve().is_relative_to(root)) or _in_build(root, source):
                continue
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
            moved += 1
        if moved:
            print(f"[pirateface] smart-seed: moved {moved} held files into per-torrent folders")

    def save(self):
        entries = [asdict(entry) for entry in self.entries]
        full = {f"{entry['infohash']}/{entry['path']}": entry.pop("full_bytes") for entry in entries}
        for entry in entries:
            del entry["stalled"]
        unfinished = {key: size for key, size in full.items() if size}
        write_bytes(
            self.fleet_dir / MANIFEST, json.dumps({"entries": entries, "unfinished": unfinished}, indent=1).encode()
        )

    def held_roots(self):
        """The distinct file roots held, falling back to the infohash when a plan carried no file root:
        what the plan's holding parameter asks with. Partials are not reported: they are not usable
        files, and the plan must ask the worker to fetch them again."""
        return list(dict.fromkeys(entry.file_root or entry.infohash for entry in self.entries if not entry.partial))

    def evictable(self, evict):
        return evictable(self.entries, evict)


def evictable(entries, evict):
    """The held entries the plan's evict list names, by file root, infohash or infohash/path."""
    named = set(evict)
    return [
        entry
        for entry in entries
        if entry.file_root in named or entry.infohash in named or f"{entry.infohash}/{entry.path}" in named
    ]


def torrent_dir(fleet_dir, infohash):
    """Each torrent's own save path: listings that share an info.name never share a file."""
    return Path(fleet_dir) / infohash


def torrent_file(fleet_dir, infohash):
    """The .torrent pf work --seed saves beside the files of a model built here. Its presence marks the model as
    built here, and such a model is never evicted: this may be its only copy."""
    return torrent_dir(fleet_dir, infohash) / f"{infohash}.torrent"


def built_here(fleet_dir, entries):
    """The infohashes among entries that pf work --seed built."""
    return {ih for ih in {entry.infohash for entry in entries} if torrent_file(fleet_dir, ih).is_file()}


def _in_build(root, path):
    """The build marker survives a lost manifest row. This model may be the only copy."""
    key = path.relative_to(root).parts[0]
    return re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", key) and torrent_file(root, key).is_file()


def on_disk(fleet_dir, entry):
    """True when the entry's file is still inside the Smart Seeding directory: the one check every delete and
    every byte count goes through."""
    path = file_path(fleet_dir, entry).resolve()
    return path.is_file() and path.is_relative_to(Path(fleet_dir).resolve())


def allocated_bytes(path):
    """The bytes a file holds on disk. libtorrent creates a file sparse at its full length, so st_size overstates
    a partial file. Where the platform reports no st_blocks, st_size is all there is."""
    st = Path(path).stat()
    blocks = getattr(st, "st_blocks", None)
    return st.st_size if blocks is None else min(st.st_size, blocks * 512)


def disk_bytes(fleet_dir, entry):
    """What a held file takes on disk now. A partial one grows after it was recorded."""
    if entry.partial:
        with contextlib.suppress(OSError):
            return allocated_bytes(file_path(fleet_dir, entry))
    return entry.size_bytes


def file_path(fleet_dir, entry):
    return torrent_dir(fleet_dir, entry.infohash) / entry.torrent_name / entry.path


# .kept: the second name fleet/qbittorrent.py gives it while qBittorrent removes and re-adds the torrent
_LIBTORRENT_PART_FILE = re.compile(r"\.[0-9a-f]{40,64}\.parts(\.kept)?")
_MANIFEST_TEMP = re.compile(r"\.[0-9a-f]{32}\.part")  # write_bytes' temp file, here for the manifest
_RESUME_FILE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64})\.resume|" + _MANIFEST_TEMP.pattern)


def is_resume_data(fleet_dir, path):
    """True for a resume file or its temp file. Anything else in that folder is the user's."""
    ours = path.parent == Path(fleet_dir) / RESUME_DIR and _RESUME_FILE.fullmatch(path.name)
    return bool(ours) and path.is_file() and not path.is_symlink()


def _files_not_held(fleet_dir, entries):
    """Every regular file under the Smart Seeding directory that no entry's file_path names, except the
    manifest, the node identity file, the lock file, the manifest's temp file, and saved resume data.
    Symlinks are skipped: their bytes live elsewhere."""
    root = Path(fleet_dir)
    if not root.is_dir():
        return []
    named = {file_path(root, entry).resolve() for entry in entries}
    found = []
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if is_resume_data(root, path):
            continue
        if path.parent == root and (
            path.name in (MANIFEST, NODE_FILE, LOCK_FILE) or _MANIFEST_TEMP.fullmatch(path.name)
        ):
            continue
        if path.resolve() not in named:
            found.append(path)
    return sorted(found)


def unrecorded(fleet_dir, entries):
    """Files in the Smart Seeding directory that no manifest entry names: leftovers of the old shared
    layout the migration could not claim, and files a fetch wrote before the process stopped. They are
    never evicted, so only the operator can remove them. libtorrent's part file of a held torrent (the
    edge bytes of pieces shared with unselected files) is not listed: the held files' check needs it. Nor is the
    folder of a model built here, even if its manifest entry is missing."""
    held = {entry.infohash for entry in entries}
    root = Path(fleet_dir)
    return [
        path
        for path in _files_not_held(fleet_dir, entries)
        if not _in_build(root, path)
        and not (
            path.parent.parent == root
            and path.parent.name in held
            and (_LIBTORRENT_PART_FILE.fullmatch(path.name) or path.name == f"{path.parent.name}.torrent")
        )
    ]


def remove_unrecorded(fleet_dir, paths):
    """Delete the given unrecorded files -- each re-checked to sit inside the Smart Seeding directory -- then
    every folder the deletes left empty. Returns (files removed, bytes freed on disk)."""
    root = Path(fleet_dir).resolve()
    removed = freed = 0
    for path in paths:
        if path.is_symlink() or not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or _in_build(root, resolved):
            continue
        size = allocated_bytes(path)
        path.unlink()
        removed += 1
        freed += size
        parent = path.parent
        while parent.resolve() != root and parent.resolve().is_relative_to(root):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return removed, freed


def occupied_bytes(fleet_dir, entries):
    """The disk the Smart Seeding directory uses, as the budget sees it: each held file by its entry's rule,
    plus every file no entry names, at its allocated size. Unrecorded files take real disk; leaving them
    out let plans pack past the pledge."""
    total = sum(allocated_bytes(path) for path in _files_not_held(fleet_dir, entries))
    return total + sum(disk_bytes(fleet_dir, entry) for entry in entries if on_disk(fleet_dir, entry))

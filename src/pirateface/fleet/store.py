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
from dataclasses import dataclass, field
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


@dataclass
class Store:
    fleet_dir: Path
    entries: list = field(default_factory=list)

    def load(self):
        """The manifest's entries; an empty Smart Seeding directory holds nothing."""
        manifest = self.fleet_dir / MANIFEST
        if not manifest.exists():
            return
        try:
            body = json.loads(manifest.read_text())
            self.entries = [HeldFile(**entry) for entry in body["entries"]]
        except (OSError, ValueError, KeyError, TypeError) as e:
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
            if not (old.resolve().is_relative_to(root) and new.resolve().is_relative_to(root)):
                continue
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
            moved += 1
        if moved:
            print(f"[pirateface] smart-seed: moved {moved} held files into per-torrent folders")

    def save(self):
        write_bytes(
            self.fleet_dir / MANIFEST,
            json.dumps({"entries": [entry.__dict__ for entry in self.entries]}, indent=1).encode(),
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


def file_path(fleet_dir, entry):
    return torrent_dir(fleet_dir, entry.infohash) / entry.torrent_name / entry.path


_LIBTORRENT_PART_FILE = re.compile(r"\.[0-9a-f]{40,64}\.parts")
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
    .torrent of a held model built here."""
    held = {entry.infohash for entry in entries}
    root = Path(fleet_dir)
    return [
        path
        for path in _files_not_held(fleet_dir, entries)
        if not (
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
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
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
    for entry in entries:
        if not on_disk(fleet_dir, entry):
            continue
        if entry.partial:
            # A partial entry records the size at record time; count what is on disk now.
            try:
                total += allocated_bytes(file_path(fleet_dir, entry))
            except OSError:
                total += entry.size_bytes
        else:
            total += entry.size_bytes
    return total

"""pf work --seed: writes each job's files to the Smart Seeding directory as they are hashed, and seeds them once the
site accepts the torrent. The directory, manifest, budget count and libtorrent session are the ones pf smart-seed uses.

A job's files wait in the worker's own folder under STAGE until then, where they count against the budget. They live as
long as the job's progress checkpoint. A .torrent beside them marks them as submitted: from then on only a plain
refusal deletes the files, and a lost answer or a kill leaves them to be moved in later."""

import contextlib
import os
import shutil
import sys
import threading

import libtorrent as lt

from pirateface import ui
from pirateface._internal.atomic import write_bytes
from pirateface.client import api
from pirateface.client.files import files_in
from pirateface.client.torrent.session import _get_session
from pirateface.fleet import heartbeat, store
from pirateface.fleet.node import node_id
from pirateface.fleet.rates import RateSnapshot
from pirateface.fleet.runner import (
    _checked,
    _demote_unverified,
    _file_indexes,
    _resume_held,
    fleet_dir_of,
)
from pirateface.fleet.store import STAGE
from pirateface.listing import unsafe_path
from pirateface.work import checkpoint

DISK_RESERVE = 64 << 20  # left free, so checkpoints still fit when the disk fills up


def _refuse_links(folder):
    """Writing or moving through a link would change files elsewhere."""
    if link := next((path for path in [folder, *folder.rglob("*")] if path.is_symlink()), None):
        raise OSError(f"{link} is a link")


class _Writer:
    """Writes one file's stream to the stage. A full disk stops the keeping, never the build."""

    def __init__(self, keeper, path, offset, size):
        self.keeper, self.path, self.at, self.size, self.file = keeper, path, offset, size, None

    def write(self, data):
        if not self.keeper.keeping:
            self.close()  # an open file keeps its disk space after it is deleted
            return
        try:
            if self.at + len(data) > self.size:
                raise OSError(f"{self.path} is longer than the lease says")
            if self.file is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                # Unbuffered: a checkpoint must never name bytes that a killed process had not written yet.
                self.file = self.path.open("ab" if self.at else "wb", buffering=0)
            if shutil.disk_usage(self.path.parent).free < len(data) + DISK_RESERVE:
                raise OSError("the disk is almost full")
            view = memoryview(data)
            while view:
                view = view[self.file.write(view) :]
            self.at += len(data)
        except OSError as e:
            self.close()
            self.keeper.give_up(f"could not write to disk ({e})")

    def close(self):
        file, self.file = self.file, None
        try:
            if file is not None:
                file.close()
        except OSError as e:
            self.keeper.give_up(f"could not write to disk ({e})")


class Keeper:
    def __init__(self, fleet_dir, held, budget, name):
        self.fleet_dir, self.held, self.budget, self.name = fleet_dir, held, budget, name
        self.lane = fleet_dir / STAGE / ("work" if name is None else f"work-{name}")
        self.stage = self.lane / "files"
        self.handles = {}
        self.keeping = True  # False once the current job's files are given up
        self._lock = threading.Lock()

    @property
    def entries(self):
        """What the heartbeat reports: the held files libtorrent has checked."""
        verified = {infohash: self._verified(infohash) for infohash in {entry.infohash for entry in self.held.entries}}
        return [entry for entry in self.held.entries if entry.path in verified[entry.infohash]]

    def _verified(self, infohash):
        return {path for path, whole in _checked(self.handles.get(infohash)).items() if whole}

    def adopt(self):
        """Move in what was submitted before and drop staged files that nothing can use."""
        # Opened here so a bad upload setting stops the run now, not after the first build. libtorrent announces only
        # to the first tier that answers, and the account's own tracker, which counts seeding, is on the last one.
        _get_session().apply_settings({"announce_to_all_tiers": True, "announce_to_all_trackers": True})
        self.finish()
        self.tidy()

    def start(self):
        self.adopt()
        _resume_held(self.fleet_dir, self.held, self.handles)
        beat = RateSnapshot(self.handles), node_id(self.fleet_dir), self.name
        heartbeat.send(self.budget, self.entries, *beat)
        heartbeat.start(self.budget, self, *beat)

    def _submitted(self):
        """The staged .torrent: written just before a submission, deleted once the files are moved in."""
        return next(self.stage.glob("*.torrent"), None)

    def _discard(self):
        """Delete this worker's staged files, unless they were submitted: then they still have to be moved in."""
        if not self._submitted() and not self.lane.parent.is_symlink():
            shutil.rmtree(self.lane, ignore_errors=True)

    def tidy(self):
        """After each job, and at the start: delete staged files that no saved progress can still use."""
        if not self.keeping or not checkpoint.files_path(self.name).exists():
            self._discard()

    def give_up(self, why):
        """Go on building without keeping this job's files. Hashing threads may call this at the same time."""
        with self._lock:
            if not self.keeping:
                return
            self.keeping = False
        print(f"    Not keeping this model: {why}. Its torrent is still submitted.")
        self._discard()

    def prepare(self, torrent_name, files, done, partial):
        """Decide whether this job's files are kept, and make the stage match what its checkpoint already covers."""
        self.keeping, self.torrent_name = True, torrent_name
        try:
            self.finish()
            if self._submitted():
                self.give_up(f"{self.lane} still has a submitted one to move in, or to be deleted by you")
            elif "/" in torrent_name or unsafe_path(torrent_name):
                self.give_up(f"{torrent_name} is not a folder name")
            elif not self._match_stage(done, partial):
                sizes = {(f["path"], f["size"]) for f in files}
                if sizes == {(e.path, e.size_bytes) for e in self.held.entries if e.torrent_name == torrent_name}:
                    self.keeping = False  # submitted before and moved in: it is kept already
                    return
                self.give_up("part of it was downloaded earlier and is not on disk")
            else:
                self._check_room(sum(f["size"] for f in files))
        except OSError as e:
            self.give_up(f"could not use {self.fleet_dir} ({e})")

    def writer(self, path, offset, size):
        return _Writer(self, self.stage / self.torrent_name / path, offset, size)

    def _match_stage(self, done, partial):
        """Cut staged files to what the checkpoint covers. False when it covers bytes that are not there."""
        _refuse_links(self.lane.parent)
        if not done and not partial:
            self._discard()
            return True
        folder = self.stage / self.torrent_name
        wanted = {folder / f["path"]: f["size"] for f in done if f["size"]}
        if partial:
            wanted[folder / partial["path"]] = partial["offset"]
        for path, size in wanted.items():
            if not path.is_file() or path.stat().st_size < size:
                return False
            os.truncate(path, size)
        return True

    def room(self):
        """(this worker's staged bytes, bytes free in the budget, bytes free on the disk)."""
        held = self.held
        held.entries = [entry for entry in held.entries if store.on_disk(self.fleet_dir, entry)]
        _demote_unverified(self.fleet_dir, held, self.handles)
        held.save()
        staged = sum(store.allocated_bytes(path) for path in self.lane.rglob("*") if path.is_file())
        free = self.budget - store.occupied_bytes(self.fleet_dir, held.entries)
        return staged, free, shutil.disk_usage(self.fleet_dir).free - DISK_RESERVE

    def _check_room(self, size):
        staged, free, disk = self.room()
        need = size + api.MAX_TORRENT_BYTES - staged  # the .torrent is saved beside the files
        free = max(free, 0)
        if free < need:
            self.give_up(
                f"the budget is full, it needs {ui.gb(need)} and {ui.gb(free)} is free. Raise --budget, "
                f"or stop pf work and delete a model's folder in {self.fleet_dir}"
            )
        elif disk < need:
            self.give_up(f"it needs {ui.gb(need)} and the disk has {ui.gb(max(disk, 0))} to spare")

    def submitting(self, data, infohash):
        """Mark the staged files as submitted: from now on they are kept unless the site plainly refuses them."""
        if self.keeping:
            try:
                _refuse_links(store.torrent_dir(self.fleet_dir, infohash))
                # 0600: the trackers include this account's own announce URL.
                write_bytes(self.stage / f"{infohash}.torrent", data, mode=0o600)
            except OSError as e:
                self.give_up(f"could not write to disk ({e})")

    def refused(self, infohash):
        """The site plainly refused the torrent. Delete the files, unless an earlier submission of it was moved in."""
        if self.keeping:
            print("    Not keeping the files of this build.")
            self.keeping = False
            with contextlib.suppress(OSError):
                (self.stage / f"{infohash}.torrent").unlink()
            self._discard()
        self.unlisted(infohash)

    def unlisted(self, infohash):
        """Nothing confirms that the site listed the torrent. Its files stay, and the user can delete them."""
        self.finish()
        if any(entry.infohash == infohash for entry in self.held.entries):
            print(
                "    The site may not have listed this model. Its files are kept and seeded. If you do not want them, "
                f"stop pf work and delete {store.torrent_dir(self.fleet_dir, infohash)}"
            )

    def finish(self, seed=True):
        """Move submitted files in and seed them. Every step can be repeated, so this also completes a move that
        failed or was killed."""
        if not (torrent := self._submitted()):
            return
        try:
            self._move_in(torrent, torrent.stem)
            torrent.unlink()
            self._discard()
        except Exception as e:  # the job is submitted: nothing here may turn it into a failed one
            print(f"    Could not move in a submitted model: {e}. Trying again later.", file=sys.stderr)
        with contextlib.suppress(Exception):
            if seed:
                _resume_held(self.fleet_dir, self.held, self.handles)

    def _move_in(self, torrent, infohash):
        """Move the staged files into the torrent's folder one by one and record them. What else is there stays."""
        data = torrent.read_bytes()
        files, ti = files_in(data), lt.torrent_info(data)
        folder, staged = store.torrent_dir(self.fleet_dir, infohash), self.stage / ti.name()
        root = folder / ti.name()
        _refuse_links(folder)
        if not folder.exists() and not any(path.is_file() for path in staged.rglob("*")):
            return  # moved in before, and deleted since
        # A copy libtorrent has checked in full may be seeding, and the staged one adds nothing to it.
        verified = self._verified(infohash)
        if not all(path in verified and (root / path).is_file() for path, _, _ in files):
            if handle := self.handles.pop(infohash, None):
                _get_session().remove_torrent(handle)
            for path, size, _ in files:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                if not size:  # an empty file has no bytes to stream
                    (root / path).write_bytes(b"")
                elif (staged / path).exists():  # else an earlier try moved it
                    (staged / path).replace(root / path)
        saved = store.torrent_file(self.fleet_dir, infohash)
        saved.touch(0o600)
        saved.write_bytes(data)  # in place: a killed write is repeated, and leaves no other file behind
        repo_id, index = ti.name().rpartition("@")[0].replace("--", "/", 1), _file_indexes(ti)
        self.held.entries = [entry for entry in self.held.entries if entry.infohash != infohash] + [
            store.HeldFile(
                path=path,
                file_root=str(ti.files().root(index[path])) if size else "",
                infohash=infohash,
                repo_id=repo_id,
                torrent_name=ti.name(),
                size_bytes=size,
            )
            for path, size, _ in files
        ]
        self.held.save()
        ui.aligned([("kept", f"{repo_id} in {folder}")])


def finish_listed(fleet_dir):
    """For a start without --build: move in the submitted models that the site lists. It then seeds them like any held
    file. Alone in the directory only: another process may be building there, or have the manifest in memory."""
    for torrent in sorted(fleet_dir.glob(f"{STAGE}/*/files/*.torrent")):
        record = api.torrent_status(torrent.stem) or {}
        if record.get("infohash") != torrent.stem or record.get("status") != "approved":
            continue
        with contextlib.suppress(OSError, store.DirectoryBusy, store.StoreError), store.lock(fleet_dir, exclusive=True):
            held = store.Store(fleet_dir)
            held.load()
            name = torrent.parts[-3].removeprefix("work").removeprefix("-") or None
            Keeper(fleet_dir, held, 0, name).finish(seed=False)


@contextlib.contextmanager
def opened(args):
    """The Keeper for this run, holding the directory's lock and seeding what it already has."""
    fleet_dir = fleet_dir_of(args)
    with contextlib.ExitStack() as stack:
        try:
            fleet_dir.mkdir(parents=True, exist_ok=True)
            stack.enter_context(store.lock(fleet_dir, exclusive=True))
            held = store.Store(fleet_dir)
            held.load()
            keeper = Keeper(fleet_dir, held, args.budget, args.name)
            keeper.start()
        except (OSError, store.DirectoryBusy, store.StoreError) as e:
            sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
        yield keeper

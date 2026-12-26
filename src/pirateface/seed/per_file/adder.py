"""Add per-file torrents to qBittorrent, each linked to a file already on disk."""

import os
import re
import time
import urllib.error
from pathlib import Path

import libtorrent as lt

from pirateface.client import api
from pirateface.client.files import real_files
from pirateface.config import SEEDS
from pirateface.seed import package
from pirateface.seed.user import SeedError

TRACKER_WAIT = 0.5  # seconds between retries of a freshly added per-file torrent
TRACKER_TRIES = 3  # a 404 on its hash right after torrents/add is the add still registering
_HEX16 = re.compile(r"[0-9a-fA-F]{16}")


def _valid_per_file_torrent(data, expected_v2, expected_name, expected_root):
    """True when `data` is a safe torrent whose v2 infohash, pieces root, and single file match."""
    if not isinstance(expected_v2, str) or not isinstance(expected_root, str):
        return False
    try:
        ti = lt.torrent_info(data)
    except RuntimeError:
        return False
    hashes = ti.info_hashes()
    if not hashes.has_v2() or str(hashes.v2).casefold() != expected_v2.casefold():
        return False
    if ti.name() != expected_name:
        return False
    fs = ti.files()
    windows = os.name == "nt"
    real = real_files(fs)
    if len(real) != 1:
        return False
    for i in range(fs.num_files()):
        if fs.file_flags(i) & fs.flag_symlink:
            return False
    file_root = str(fs.root(real[0]))
    if file_root.casefold() != expected_root.casefold():
        return False
    path = fs.file_path(real[0]).replace(os.sep, "/")
    return path == expected_name and not package.unsafe_path(path, windows=windows)


class Adder:
    """Adds the per-file torrents of one or more models to one qBittorrent, never the same one twice.

    verified: the files were checked against the model torrent (just hashed, or the model torrent is
    complete in the client). The per-file torrent has the same pieces root, so it's added without a check.
    Peers still check every 16 KiB block they get against that root.

    mine: this account's keyed seeding tracker URL (user.seeding_tracker), or None. Each per-file torrent
    announces to it too, so seeding the file's own swarm counts on the account. The site's trackers stay,
    so the swarm still shows on opentracker; qBittorrent announces to all of them (announce_to_all_trackers)."""

    def __init__(self, qbt, mine=None):
        self.qbt = qbt
        self.mine = mine
        self.known = {
            h.casefold() for t in qbt.torrents() if isinstance(h := t.get("infohash_v2"), str) and h
        }  # in the client before this run
        self.added, self.had = set(), set()  # per-file v2 infohashes added now / already there
        self.asked = self.listed = 0  # files looked up / that Pirate Face answered for

    def add_files(self, found, v1, verified, label=None):
        """found: local_files() of the model torrent whose v1 infohash is v1. label: the model, for a skip's message."""
        for path, root in found:
            self.asked += 1
            try:
                entry = api.file_root(root)
                if not entry:
                    continue
                self.listed += 1
                if all(s["infohash"] == v1 for s in entry["siblings"]):
                    continue  # only in this upload
                h = entry["infohashV2"]
                if not isinstance(h, str) or not h:
                    continue
                hk = h.casefold()
                if hk in self.known:
                    self.had.add(hk)
                elif hk not in self.added and self.add_file(entry, path, verified, label, expected_root=root):
                    self.added.add(hk)
            # One file's failure must not stop the rest of the batch. The paths here raise OSError (disk,
            # network), ValueError/KeyError/TypeError (a malformed answer or name), RuntimeError (the torrent
            # client), or the seed package's own errors (LinkError, SeedError); anything else means a bug,
            # not a bad file, and is allowed to fail the run.
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, package.LinkError, SeedError) as e:
                print(f"    Skipped {label or path.name}: {e}")

    def add_file(self, entry, path, verified, label=None, *, expected_root=None):
        name = entry["name"]  # from the first upload that had the file; can differ from yours
        listed_root = entry.get("root")
        if not isinstance(listed_root, str) or (
            expected_root is not None and listed_root.casefold() != expected_root.casefold()
        ):
            return False
        root = listed_root[:16]  # from the site too: neither may lead out of the seeds folder
        if (
            not _HEX16.fullmatch(root)
            or Path(name).name != name
            or package.unsafe_path(f"{root}/{name}", windows=os.name == "nt")
        ):
            return False
        torrent = api.download(entry["torrent"])
        if not torrent or not _valid_per_file_torrent(torrent, entry.get("infohashV2"), name, listed_root):
            return False
        folder = Path(SEEDS, "per-file", root)
        (folder / name).unlink(missing_ok=True)
        package.link(path.resolve(), folder / name)
        self.qbt.add(torrent, folder, skip_checking=verified)
        self.qbt.force_start(entry["infohashV2"])
        self._add_seeding_tracker(entry, label)
        return True

    def _add_seeding_tracker(self, entry, label=None):
        """Announce this per-file torrent to the account's seeding tracker too, so seeding it counts.
        No-op without a keyed tracker (unsigned-in or the site did not answer). qBittorrent must announce
        to every tracker in a tier, else it stops at the site tracker and never reaches ours. A 404 on the
        fresh hash is retried: qBittorrent registers an added torrent asynchronously, so it may not be
        queryable for a moment. If it is still missing the per-file torrent is skipped, naming the model."""
        if not self.mine:
            return
        for attempt in range(TRACKER_TRIES):
            try:
                self.qbt.add_tracker(entry["infohashV2"], self.mine)
                return
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                if attempt == TRACKER_TRIES - 1:
                    print(f"    Skipped {label or entry['name']}: {exc}")
                else:
                    time.sleep(TRACKER_WAIT)

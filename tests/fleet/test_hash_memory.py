"""#419: a .torrent without `piece layers` made libtorrent build the hash trees of every file, wanted or not."""

import contextlib
import ctypes
import hashlib
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client import alerts
from pirateface.fleet import hash_trees
from tests.fleet.local_site import LocalSite, listening_session

PIECE = 16 << 20
UNWANTED = 32  # files of 8 GiB; the hash tree of each takes 32 MiB
FEWER = 16  # enough of them to be added again before every hash is known
WANTED = os.urandom(12 << 20)
OFF = dict.fromkeys(("enable_dht", "enable_lsd", "enable_upnp", "enable_natpmp"), False) | {
    "listen_interfaces": "127.0.0.1:0"
}


def _root(hashes):
    while len(hashes) > 1:
        hashes = [hashlib.sha256(a + b).digest() for a, b in zip(hashes[::2], hashes[1::2], strict=True)]
    return hashes[0]


def _torrent(folder=b"m", wanted=WANTED, unwanted=UNWANTED):
    """(info, piece layers) of a hybrid torrent of 256 GiB by default, of which only model.bin exists anywhere."""
    tree, layers, files, pieces = (
        {},
        {},
        [],
        os.urandom(20 * 512 * unwanted) + hashlib.sha1(wanted, usedforsecurity=False).digest(),
    )
    for number in range(unwanted):
        name, hashes = b"big-%02d.bin" % number, [os.urandom(32) for _ in range(512)]
        layers[_root(hashes)] = b"".join(hashes)
        tree[name] = {b"": {b"length": 512 * PIECE, b"pieces root": _root(hashes)}}
        files.append({b"length": 512 * PIECE, b"path": [name]})
    blocks = [hashlib.sha256(wanted[i : i + 16384]).digest() for i in range(0, len(wanted), 16384)]
    blocks += [bytes(32)] * (2 ** (len(blocks) - 1).bit_length() - len(blocks))
    tree[b"model.bin"] = {b"": {b"length": len(wanted), b"pieces root": _root(blocks)}}
    files.append({b"length": len(wanted), b"path": [b"model.bin"]})
    info = {b"file tree": tree, b"files": files, b"meta version": 2, b"name": folder, b"piece length": PIECE}
    return info | {b"pieces": pieces}, layers


def _anonymous(pid):
    """MiB of memory a process has for itself."""
    status = Path(f"/proc/{pid}/status").read_text()
    return int(status.split("RssAnon:")[1].split()[0]) >> 10


class HashMemoryTests(unittest.TestCase):
    def offer(self, unwanted):
        """A site with a torrent of model.bin and this many other files, and a peer that has it."""
        self.site = LocalSite(self, {})
        info, layers = _torrent(unwanted=unwanted)
        full = lt.torrent_info(lt.bencode({b"info": info, b"piece layers": layers}))
        self.infohash = str(full.info_hashes().v1)
        self.bare = self.site.torrents[f"/api/torrents/{self.infohash}.torrent"] = lt.bencode({b"info": info})
        listing = [{"path": "model.bin", "size_bytes": len(WANTED), "seeders": 1}]
        self.site.models.append({"repo_id": "org/model", "infohash": self.infohash, "files": listing})
        (self.site.root / "peer" / "m").mkdir(parents=True)
        (self.site.root / "peer" / "m" / "model.bin").write_bytes(WANTED)
        self.peer = listening_session(OFF)
        self.addCleanup(self.close)
        params = lt.add_torrent_params()
        params.ti, params.save_path, params.upload_limit = full, str(self.site.root / "peer"), 2 << 20
        params.flags = lt.torrent_flags.seed_mode | lt.torrent_flags.no_verify_files
        self.peer.add_torrent(params)
        self.site.peers[full.info_hashes().v2.to_bytes()[:20]] = self.peer.listen_port()

    def close(self):
        del self.peer

    def lift_the_limit(self):
        """Once every hash is known, only the bytes of model.bin are left to wait for."""
        for torrent in self.peer.get_torrents():
            torrent.set_upload_limit(-1)

    @unittest.skipUnless(Path("/proc/self/status").exists(), "reads the memory of a process from /proc")
    def test_files_nobody_asked_for_cost_little_memory(self):
        self.offer(UNWANTED)
        self.assertLess(self.seed(3), 800)  # 1024 MiB of trees, were they all kept

    @contextlib.contextmanager
    def learning(self, limit, cache):
        """model.bin's torrent without `piece layers`, open in this process, once every hash is known.
        Yields (session, handle, the libtorrent handle it had first)."""
        session = lt.session(OFF)
        params = lt.add_torrent_params()
        params.ti, params.save_path = lt.torrent_info(self.bare), str(self.site.root / "leech")
        params.flags |= lt.torrent_flags.default_dont_download
        with mock.patch.multiple(
            hash_trees, LIMIT=limit, QUIET_SECONDS=2, CACHE_DIR=cache, _get_session=lambda: session
        ):
            alerts.start_pump(session, debug=False)
            self.addCleanup(alerts.stop_pump)
            handle = hash_trees.add(params)
            handle.prioritize_files([0] * FEWER + [4])
            handle.add_tracker({"url": "http://127.0.0.1:9/announce", "tier": 1})
            handles, first, deadline = {self.infohash: handle}, handle.raw, time.monotonic() + 90
            hash_trees.watch(handles)
            while not handle.complete:
                self.assertLess(time.monotonic(), deadline)
                if not handle.status().num_peers:
                    handle.connect_peer(("127.0.0.1", self.peer.listen_port()), 0, 0x80)  # 0x80: speaks v2
                time.sleep(0.05)
            self.lift_the_limit()
            yield session, handle, first
            handles.clear()
            hash_trees.remove(handle)

    def test_a_torrent_added_again_keeps_what_it_had(self):
        self.offer(FEWER)
        with self.learning(128 << 20, self.site.root / "cache") as (session, handle, first):
            self.assertNotEqual(handle.raw, first)
            self.assertEqual(handle.get_file_priorities(), [0] * FEWER + [4])
            self.assertEqual([t["url"] for t in handle.trackers()], ["http://127.0.0.1:9/announce"])
            self.assertLess(handle.download_limit(), 1)  # not held back any more
            again = lt.bdecode(hash_trees.with_layers(self.bare, self.infohash))
            self.assertEqual(len(again[b"piece layers"]), FEWER)
            deadline = time.monotonic() + 60
            # Not from 0 again. libtorrent counts up once a second, so the end of the download may come first.
            while not handle.status().is_finished or handle.status().all_time_download < len(WANTED) // 2:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            alerts.flush_to_disk(handle)
            self.assertEqual((self.site.root / "leech" / "m" / "model.bin").read_bytes(), WANTED)
            for flags in 0, 0x80:  # a v1 peer, a v2 peer
                self.assertEqual(self.download(session.listen_port(), self.bare, flags), WANTED)

    def test_one_that_knows_its_hashes_after_the_wait_is_not_held_back(self):
        self.offer(FEWER)
        with self.learning(128 << 20, self.site.root / "cache") as (_, handle, _):
            hash_trees.look_for_peers(handle)
            self.assertLess(handle.download_limit(), 1)

    def test_trees_go_when_the_hashes_cannot_be_saved(self):
        self.offer(FEWER)
        (self.site.root / "file").write_bytes(b"")
        with self.learning(1 << 40, self.site.root / "file") as (_, handle, _):
            trees = lt.bdecode(alerts.resume_data(handle))[b"trees"][:FEWER]
            self.assertLessEqual(max(len(tree[b"hashes"]) for tree in trees), 512 * 32)  # a whole tree has 1023 more

    def download(self, port, torrent, flags):
        """model.bin, as another client gets it from a port of this machine."""
        client, folder = listening_session(OFF), self.site.root / f"client-{flags}"
        params = lt.add_torrent_params()
        params.ti, params.save_path = lt.torrent_info(torrent), str(folder)
        params.flags |= lt.torrent_flags.default_dont_download
        handle, deadline = client.add_torrent(params), time.monotonic() + 30
        handle.prioritize_files([0] * FEWER + [4])
        while handle.status().total_wanted_done != len(WANTED):
            self.assertLess(time.monotonic(), deadline)
            if not handle.status().num_peers:
                handle.connect_peer(("127.0.0.1", port), 0, flags)
            time.sleep(0.05)
        client.remove_torrent(handle)
        del client  # waits for the disk
        return (folder / "m" / "model.bin").read_bytes()

    def seed(self, seconds):
        """Run pf seed --budget until model.bin is there and for that many seconds: the most memory it had, in MiB."""
        started, most, arrived = time.monotonic(), 0, None
        # Below LIMIT the last trees go once no more came for this long.
        quiet = "from pirateface.fleet import hash_trees; hash_trees.QUIET_SECONDS = 2"
        pf = self.site.pf_seed(tracker=True, setup=quiet)
        try:
            while not arrived or time.monotonic() - arrived < seconds:
                self.assertIsNone(pf.poll())
                self.assertLess(time.monotonic() - started, 90)
                if Path(f"/proc/{pf.pid}").exists():
                    most = max(most, _anonymous(pf.pid))
                if not arrived and any(
                    p.read_bytes() == WANTED for p in self.site.root.glob("**/m/model.bin") if "peer" not in p.parts
                ):
                    arrived = time.monotonic()
                if any(self.site.root.glob("cache/**/piece-layers/*")):
                    self.lift_the_limit()
                time.sleep(0.05)
        finally:
            pf.kill()
            self.output = pf.communicate()[0].decode()
        return most


class WhatCountsAsHashes(unittest.TestCase):
    """The guard, with a libtorrent that reports what the test says."""

    def setUp(self):
        info, _ = _torrent()
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(lt.bencode({b"info": info}))
        self.status = SimpleNamespace(
            has_metadata=True, state=lt.torrent_status.downloading, total_download=0, total_payload_download=0
        )
        self.asked = self.memory = 0  # requests for hashes, bytes the process has
        self.swap = mock.Mock(return_value=0)
        session = mock.Mock()
        self.raw = session.add_torrent.return_value
        self.raw.status.side_effect = lambda *_: self.status
        for target, name, value in (
            (hash_trees, "_get_session", lambda: session),
            (hash_trees, "_memory", lambda: self.memory),
            (hash_trees, "_swap", self.swap),
            (alerts, "hash_requests", lambda _: self.asked),
        ):
            self.enterContext(mock.patch.object(target, name, value, create=True))
        self.handle = hash_trees.add(params)
        handles = {"infohash": self.handle}
        self.at_first = params.download_limit
        hash_trees.watch(handles)
        self.addCleanup(handles.clear)

    def wait(self, condition, seconds):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        return condition()

    def test_hashes_after_a_web_seed_download_are_seen(self):
        self.status.total_download = self.status.total_payload_download = 2 << 30  # no overhead worth mentioning
        time.sleep(0.5)
        self.asked, self.memory = 64, 1 << 30
        self.status.total_download += UNWANTED * 16384
        self.assertTrue(self.wait(lambda: self.swap.called, 3))

    def test_its_turn_lasts_while_trees_are_built_and_ends_when_peers_send_no_hashes(self):
        self.enterContext(mock.patch.object(hash_trees, "QUIET_SECONDS", 1))
        self.handle.take_turn()
        for _ in range(20):
            self.asked, self.memory = self.asked + 1, self.memory + (32 << 20)
            self.status.total_download += 16384
            time.sleep(0.1)
        self.assertTrue(self.handle.learning())
        for _ in range(20):  # asked, and refused
            self.asked += 1
            time.sleep(0.1)
        self.assertFalse(self.handle.learning())

    def limit(self):
        return ([self.at_first] + [call.args[0] for call in self.raw.set_download_limit.call_args_list])[-1]

    def test_a_torrent_whose_peers_have_no_hashes_gets_full_speed_soon(self):
        self.assertTrue(self.wait(lambda: self.limit() < 1, 2))

    def test_other_traffic_does_not_slow_a_torrent_down(self):
        for _ in range(20):  # what downloaders ask for while pf uploads
            self.status.total_download += 100_000
            time.sleep(0.1)
        self.assertLess(self.limit(), 1)


class MemoryOfTheProcess(unittest.TestCase):
    def test_it_grows_and_shrinks_with_what_the_process_holds(self):
        before = hash_trees._memory()
        self.assertGreater(before, 0)
        block = bytearray(os.urandom(1) * (200 << 20))
        self.assertGreater(hash_trees._memory() - before, 150 << 20)
        del block
        self.assertLess(hash_trees._memory() - before, 50 << 20)

    def test_a_system_that_does_not_say_gives_0(self):
        no_library = mock.patch.object(ctypes, "CDLL", side_effect=OSError)
        with mock.patch.object(hash_trees.sys, "platform", "darwin"), no_library:
            self.assertEqual(hash_trees._memory(), 0)

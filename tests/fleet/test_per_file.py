"""#429: held files also seed through their per-file torrents, once per pieces root."""

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client.api import transport as api_transport
from pirateface.fleet import hash_trees, per_file, runner
from pirateface.fleet.rates import RateSnapshot
from pirateface.fleet.store import HeldFile, Store

V1 = "a" * 40
V2 = "b" * 64
ROOT = "c" * 64


def _held(infohash=V1, path="x.bin", root=ROOT, size=10**9):
    return HeldFile(
        path=path, file_root=root, infohash=infohash, repo_id="org/Name", torrent_name="Name", size_bytes=size
    )


def _model_ti(v1=V1, v2=V2):
    return SimpleNamespace(info_hashes=lambda: SimpleNamespace(v1=v1, v2=v2))


def _handles(*infohashes):
    return {ih: SimpleNamespace(torrent_file=_model_ti) for ih in infohashes}


class SharedTests(unittest.TestCase):
    """A sibling is another upload only when it is neither the model's v1 nor its v2 infohash."""

    def test_own_v1_sibling_is_not_shared(self):
        self.assertFalse(per_file.shared_upload({"siblings": [{"infohash": V1}]}, _model_ti()))

    def test_own_v2_sibling_is_not_shared(self):
        self.assertFalse(per_file.shared_upload({"siblings": [{"infohash": V2}]}, _model_ti()))

    def test_other_upload_is_shared(self):
        listed = {"siblings": [{"infohash": V1}, {"infohash": "d" * 40}]}
        self.assertTrue(per_file.shared_upload(listed, _model_ti()))

    def test_no_siblings_is_not_shared(self):
        self.assertFalse(per_file.shared_upload({"siblings": None}, _model_ti()))


class SyncTests(unittest.TestCase):
    def setUp(self):
        per_file._not_shared.clear()
        self.session = mock.Mock()
        patches = [
            mock.patch.object(per_file, "_verified", return_value=True),
            mock.patch.object(per_file, "_load", return_value=object()),
            mock.patch.object(per_file, "_params", return_value=SimpleNamespace(ti=None, flags=0)),
            mock.patch.object(per_file, "prepare", side_effect=lambda atp, *_: (atp, False)),
            mock.patch.object(per_file, "_get_session", return_value=self.session),
            mock.patch.object(hash_trees, "_get_session", return_value=self.session),
            mock.patch.object(api_transport, "_down_until", 0.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.listed = {"siblings": [{"infohash": "d" * 40}], "torrent": "/api/files/x.torrent"}

    def test_one_per_file_torrent_per_pieces_root(self):
        """Two held copies of one file (same pieces root, two model torrents) join its swarm once."""
        entries = [_held(V1, "x.bin"), _held("e" * 40, "y.bin")]
        file_handles = {}
        with mock.patch.object(per_file.api, "file_root", return_value=self.listed) as lookup:
            per_file.sync(entries, Path("/fleet"), _handles(V1, "e" * 40), file_handles)
            per_file.sync(entries, Path("/fleet"), _handles(V1, "e" * 40), file_handles)
        self.assertEqual(len(file_handles), 1)
        self.assertIsInstance(next(iter(file_handles.values())), hash_trees.Handle)
        self.assertEqual(lookup.call_count, 1)

    def test_not_shared_for_one_entry_is_shared_for_another(self):
        """The only sibling is entry A's own upload: A has no other upload, but for B (same file) A is one."""
        a, b = _held(V1, "x.bin"), _held("e" * 40, "y.bin")
        handles = {
            V1: SimpleNamespace(torrent_file=_model_ti),
            "e" * 40: SimpleNamespace(torrent_file=lambda: _model_ti("e" * 40, "f" * 64)),
        }
        listed = {"siblings": [{"infohash": V1}], "torrent": "/api/files/x.torrent"}
        file_handles = {}
        with mock.patch.object(per_file.api, "file_root", return_value=listed):
            per_file.sync([a, b], Path("/fleet"), handles, file_handles)
        self.assertEqual(list(file_handles), [("e" * 40, "y.bin")])

    def test_not_shared_is_not_looked_up_again_until_it_expires(self):
        entries = [_held()]
        with (
            mock.patch.object(per_file.api, "file_root", return_value={"siblings": [{"infohash": V1}]}) as lookup,
            mock.patch.object(per_file.time, "monotonic", return_value=1000.0),
        ):
            per_file.sync(entries, Path("/fleet"), _handles(V1), {})
            per_file.sync(entries, Path("/fleet"), _handles(V1), {})
        self.assertEqual(lookup.call_count, 1)
        with (
            mock.patch.object(per_file.api, "file_root", return_value=self.listed) as lookup,
            mock.patch.object(per_file.time, "monotonic", return_value=1000.0 + per_file.NOT_SHARED_FOR),
        ):
            file_handles = {}
            per_file.sync(entries, Path("/fleet"), _handles(V1), file_handles)
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(len(file_handles), 1)

    def test_unlisted_file_is_cached(self):
        entries = [_held()]
        with mock.patch.object(per_file.api, "file_root", return_value=None) as lookup:
            per_file.sync(entries, Path("/fleet"), _handles(V1), {})
            per_file.sync(entries, Path("/fleet"), _handles(V1), {})
        self.assertEqual(lookup.call_count, 1)

    def test_no_answer_from_the_site_is_not_cached(self):
        """file_root() also returns None when the site is unreachable: that file is asked about again."""
        entries = [_held()]
        with (
            mock.patch.object(per_file.api, "file_root", return_value=None) as lookup,
            mock.patch.object(per_file.time, "monotonic", return_value=1000.0),
            mock.patch.object(api_transport, "_down_until", 1030.0),
        ):
            per_file.sync(entries, Path("/fleet"), _handles(V1), {})
            per_file.sync(entries, Path("/fleet"), _handles(V1), {})
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(per_file._not_shared, {})

    def test_gone_entry_leaves_its_swarm(self):
        h = object()
        file_handles = {(V1, "x.bin"): h}
        with mock.patch.object(per_file.api, "file_root") as lookup:
            per_file.sync([], Path("/fleet"), {}, file_handles)
        self.assertEqual(file_handles, {})
        per_file._get_session.return_value.remove_torrent.assert_called_once_with(h)
        lookup.assert_not_called()


class WatchedTests(unittest.TestCase):
    def test_a_per_file_swarm_is_watched_until_its_trees_are_known(self):
        model = SimpleNamespace(complete=False, is_valid=lambda: True)
        big = SimpleNamespace(complete=False, is_valid=lambda: True, infohash="ab" * 20)
        done = SimpleNamespace(complete=True, is_valid=lambda: True, infohash="cd" * 20)
        unnamed = SimpleNamespace(complete=False, is_valid=lambda: True, infohash=None)
        pending = hash_trees._pending(
            [{"m" * 40: model}, {("ih", "a.bin"): big, ("ih", "b.bin"): done, ("ih", "c.bin"): unnamed}]
        )
        self.assertEqual(set(pending), {"m" * 40, "ab" * 20})
        self.assertIs(pending["ab" * 20], big)

    def test_a_per_file_handle_keeps_its_own_infohash(self):
        """Piece layers are saved under the swarm's id. Its dict key is (model infohash, path), not that id."""
        ti = mock.Mock()
        ti.info_hashes.return_value.get_best.return_value = "ab" * 20
        with (
            mock.patch.object(hash_trees, "_get_session", return_value=mock.Mock()),
            mock.patch.object(hash_trees.Handle, "examine"),
        ):
            handle = hash_trees.add(SimpleNamespace(ti=ti, flags=0))
        self.assertEqual(handle.infohash, "ab" * 20)

    def test_a_watched_per_file_torrent_is_removed_through_hash_trees(self):
        session = mock.Mock()
        with mock.patch.object(hash_trees, "_get_session", return_value=session):
            handle = hash_trees.add(SimpleNamespace(ti=None, flags=0))
        file_handles = {(V1, "x.bin"): handle}
        with mock.patch.object(hash_trees, "remove") as remove:
            per_file.leave((V1, "x.bin"), Path("/fleet"), file_handles)
        remove.assert_called_once_with(handle)
        self.assertEqual(file_handles, {})


class LeaveTests(unittest.TestCase):
    def test_already_removed_handle_does_not_raise(self):
        session = mock.Mock()
        session.remove_torrent.side_effect = RuntimeError("invalid torrent handle used")
        file_handles = {(V1, "x.bin"): object()}
        with mock.patch.object(per_file, "_get_session", return_value=session):
            per_file.leave((V1, "x.bin"), Path("/fleet"), file_handles)
        self.assertEqual(file_handles, {})

    def test_unknown_key_is_ignored(self):
        with mock.patch.object(per_file, "_get_session") as session:
            per_file.leave((V1, "x.bin"), Path("/fleet"), {})
        session.assert_not_called()


class EvictTests(unittest.TestCase):
    def test_per_file_torrent_leaves_before_the_file_is_deleted(self):
        """The per-file torrent seeds the same file: it must be out of the session before the unlink."""
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            entry = _held(size=4)
            path = runner.file_path(fleet, entry)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"data")
            held = Store(fleet)
            held.entries = [entry]
            seen = []

            def leave(key, _fleet_dir, file_handles):
                seen.append((key, path.exists()))
                file_handles.pop(key, None)

            client = runner.Session(fleet)
            client.file_handles[V1, "x.bin"] = object()
            with mock.patch.object(per_file, "leave", side_effect=leave):
                runner._evict(entry, fleet, held, client)
            self.assertEqual(seen, [((V1, "x.bin"), True)])
            self.assertFalse(path.exists())


class RateTests(unittest.TestCase):
    def test_upload_through_the_per_file_torrent_counts_for_the_file(self):
        gone = mock.Mock()
        gone.status.side_effect = RuntimeError("invalid torrent handle used")
        ti = SimpleNamespace(
            files=lambda: SimpleNamespace(num_files=lambda: 1, file_path=lambda _i: "x.bin", file_size=lambda _i: 4)
        )
        model = SimpleNamespace(
            status=lambda: SimpleNamespace(upload_rate=10, download_rate=0),
            torrent_file=lambda: ti,
            file_progress=lambda _flags: [4],
        )
        per_file_handle = SimpleNamespace(status=lambda: SimpleNamespace(upload_rate=5))
        snapshot = RateSnapshot({V1: model}, file_handles={(V1, "x.bin"): per_file_handle, (V1, "gone.bin"): gone})
        rates, _progress, _download, _pending = snapshot([_held(size=4)])
        self.assertEqual(rates, {(V1, "x.bin"): (15, 0)})


class ParamsTests(unittest.TestCase):
    """The site's per-file torrent has no piece layers: it must hash the file before it seeds."""

    def _seed(self, payload, damaged):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src = Path(tmp) / "src"
            src.mkdir()
            (src / "model.bin").write_bytes(payload)
            fs = lt.file_storage()
            lt.add_files(fs, str(src / "model.bin"))
            ct = lt.create_torrent(fs, 32 * 1024, lt.create_torrent.v2_only)
            lt.set_piece_hashes(ct, str(src))
            torrent = lt.bdecode(lt.bencode(ct.generate()))
            torrent.pop(b"piece layers")
            ti = lt.torrent_info(lt.bencode(torrent))
            entry = _held(path="sub/x.bin", size=len(payload))
            held = runner.file_path(Path(tmp) / "fleet", entry)
            held.parent.mkdir(parents=True)
            held.write_bytes(payload[:5] + bytes([payload[5] ^ damaged]) + payload[6:])
            session = lt.session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False})
            h = session.add_torrent(per_file._params(ti, entry, Path(tmp) / "fleet"))
            deadline = time.monotonic() + 30
            while h.status().state in (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            pieces = h.status().num_pieces
            session.remove_torrent(h)
            return pieces, ti.num_pieces()

    def test_an_intact_file_seeds_every_piece(self):
        pieces, total = self._seed(bytes(range(256)) * 1024, damaged=0)
        self.assertEqual(pieces, total)

    def test_a_damaged_file_seeds_nothing(self):
        """Without piece layers only the file's root is known: one flipped byte fails every piece."""
        pieces, _total = self._seed(bytes(range(256)) * 1024, damaged=1)
        self.assertEqual(pieces, 0)


if __name__ == "__main__":
    unittest.main()

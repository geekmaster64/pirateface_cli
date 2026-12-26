"""Regression tests ensuring PF_NO_DHT / --no-dht disables PEX on added torrents (#349)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface import config, magnet
from pirateface.client.torrent import handle, per_file, session
from pirateface.fleet import hash_trees
from pirateface.seed import hybrid


class NoDhtDisablesPexTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.lt_session = lt.session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            }
        )

    def _real_torrent_info(self):
        src = self.tmp / "model"
        src.mkdir(exist_ok=True)
        (src / "weights.bin").write_bytes(b"x" * 20_000)
        data, _, _ = hybrid.build(src, ["http://tracker.invalid/announce"], paths=["weights.bin"], plen=16_384)
        return lt.torrent_info(data)

    def test_magnet_with_metadata_sets_disable_pex_when_no_dht(self):
        added = []

        def fake_add(atp):
            h = self.lt_session.add_torrent(atp)
            added.append(h)
            return h

        fake_sess = mock.Mock(add_torrent=fake_add, remove_torrent=self.lt_session.remove_torrent)
        uri = "magnet:?xt=urn:btih:" + "a" * 40
        with (
            mock.patch.object(config, "SWARM_NO_DHT", True),
            mock.patch.object(magnet, "_get_session", return_value=fake_sess),
            mock.patch.object(magnet, "_wait_metadata"),
            magnet.with_metadata(uri, str(self.tmp)),
        ):
            self.assertEqual(len(added), 1)
            self.assertTrue(added[0].flags() & lt.torrent_flags.disable_pex)

    def test_fleet_hash_trees_sets_disable_pex_when_no_dht(self):
        ti = self._real_torrent_info()
        atp = lt.add_torrent_params()
        atp.ti = ti
        atp.save_path = str(self.tmp)
        with (
            mock.patch.object(config, "SWARM_NO_DHT", True),
            mock.patch.object(hash_trees, "_get_session", return_value=self.lt_session),
        ):
            h = hash_trees.add(atp)
            try:
                self.assertTrue(h.raw.flags() & lt.torrent_flags.disable_pex)
            finally:
                hash_trees.remove(h)

    def test_client_handle_and_per_file_set_disable_pex_when_no_dht(self):
        ti = self._real_torrent_info()
        atp = lt.add_torrent_params()
        atp.ti = ti
        atp.save_path = str(self.tmp)

        captured_handle = []
        fake_sess = mock.Mock()
        fake_sess.add_torrent.side_effect = lambda p: (captured_handle.append(p.flags), self.lt_session.add_torrent(p))[
            1
        ]

        with (
            mock.patch.object(config, "SWARM_NO_DHT", True),
            mock.patch.object(handle, "_get_session", return_value=fake_sess),
            mock.patch.object(handle, "_torrent_params", return_value=(atp, None)),
            mock.patch.object(handle, "_wait_for_metadata", side_effect=RuntimeError("stop")),
            self.assertRaises(RuntimeError),
        ):
            handle._handle("org/model", magnet="magnet:?xt=urn:btih:" + "b" * 40)
        for h in self.lt_session.get_torrents():
            self.lt_session.remove_torrent(h)
        self.assertEqual(len(captured_handle), 1)
        self.assertTrue(captured_handle[0] & lt.torrent_flags.disable_pex)

        # per_file path
        captured_pf = []
        fake_pf_sess = mock.Mock()
        fake_pf_sess.add_torrent.side_effect = lambda p: (captured_pf.append(p.flags), self.lt_session.add_torrent(p))[
            1
        ]
        with (
            mock.patch.object(config, "SWARM_NO_DHT", True),
            mock.patch.object(per_file, "MIN_FILE_BYTES", 1),
            mock.patch.object(per_file, "_torrent", return_value=(ti, 0)),
            mock.patch.object(per_file, "_get_session", return_value=fake_pf_sess),
            mock.patch.object(per_file, "_wait", side_effect=RuntimeError("stop")),
        ):
            self.assertFalse(per_file.fetch(ti, 0, self.tmp, "weights.bin", 1))
        for h in self.lt_session.get_torrents():
            self.lt_session.remove_torrent(h)
        self.assertEqual(len(captured_pf), 1)
        self.assertTrue(captured_pf[0] & lt.torrent_flags.disable_pex)

    def test_pex_stays_enabled_when_dht_is_enabled(self):
        atp = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + "c" * 40)
        atp.save_path = str(self.tmp)
        with mock.patch.object(config, "SWARM_NO_DHT", False):
            session.apply_torrent_flags(atp)
            h = self.lt_session.add_torrent(atp)
            try:
                self.assertFalse(h.flags() & lt.torrent_flags.disable_pex)
            finally:
                self.lt_session.remove_torrent(h)


if __name__ == "__main__":
    unittest.main()

"""Security and validation tests for HTTP schemes, web seeds, client torrent handoff, and magnets."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface import magnet
from pirateface._internal import http
from pirateface.client import api
from pirateface.client.files import web_seed_url
from pirateface.fleet.qbittorrent import _matches as fleet_matches
from pirateface.index import seeding as index_seeding
from pirateface.seed import hybrid
from pirateface.seed.clients.qbittorrent import QBittorrent
from pirateface.seed.clients.spill import Spill
from pirateface.seed.per_file.adder import Adder
from pirateface.seed.upgrade import execute as upgrade_execute


class HttpAndWebSeedSchemeTests(unittest.TestCase):
    def test_http_open_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "ftp://example.com/a.torrent", "data:text/plain,hi"):
            with self.assertRaises(ValueError):
                http.open_request(url, 1, policy=http.NO_REDIRECTS)

    def test_authorized_get_rejects_file_scheme(self):
        with self.assertRaises(api.Unreachable):
            api.transport._authorized_get("file:///etc/passwd", 1)

    def test_web_seed_url_rejects_non_http_and_crlf_and_bad_types(self):
        self.assertIsNone(web_seed_url({b"url-list": b"file:///etc/passwd"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": b"https://example.com/a\r\nX-Injected: 1"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": b"http://[::1/bad"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": b"http://:80/"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": b"https://example.org:bad/"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": b"http://[::1]:65536/"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": b"\xff\xfe"}, "a.bin"))
        self.assertIsNone(web_seed_url({b"url-list": 123}, "a.bin"))
        self.assertEqual(
            web_seed_url({b"url-list": b"https://example.com/base/"}, "model/a.bin"),
            "https://example.com/base/model/a.bin",
        )


class MagnetAndClientHashTests(unittest.TestCase):
    def test_target_magnet_rejects_embedded_newlines(self):
        ih = "a" * 40
        crafted = f"magnet:?xt=urn:btih:{ih}&dn=ok\nhttp://127.0.0.1:8080/evil.torrent"
        self.assertIsNone(magnet.target_magnet(crafted))

    def test_qbittorrent_add_magnet_rejects_newlines(self):
        qbt = QBittorrent.__new__(QBittorrent)
        with mock.patch.object(qbt, "call") as call:
            with self.assertRaises(ValueError):
                qbt.add_magnet("magnet:?xt=urn:btih:" + "a" * 40 + "\nhttp://evil.example/x.torrent", "/tmp")
            with self.assertRaises(ValueError):
                qbt.add_magnets(["magnet:?xt=urn:btih:" + "a" * 40 + "\r\nhttp://evil.example/x.torrent"])
            call.assert_not_called()

    def test_find_ignores_empty_and_none_infohashes(self):
        v1_only = [{"hash": "a" * 40, "infohash_v1": "a" * 40, "infohash_v2": ""}]
        qbt = QBittorrent.__new__(QBittorrent)
        with mock.patch.object(qbt, "torrents", return_value=v1_only):
            self.assertIsNone(qbt.find(""))
            self.assertIsNone(qbt.find(None))
            self.assertIsNone(qbt.find("0" * 40))
            self.assertEqual(qbt.find("a" * 40), v1_only[0])

        spill = Spill.__new__(Spill)
        with mock.patch.object(spill, "torrents", return_value=v1_only):
            self.assertIsNone(spill.find(""))
            self.assertIsNone(spill.find(None))
            self.assertIsNone(spill.find("0" * 40))
            self.assertEqual(spill.find("a" * 40), v1_only[0])

        self.assertFalse(fleet_matches(v1_only[0], ""))
        self.assertFalse(fleet_matches(v1_only[0], "0" * 40))
        self.assertTrue(fleet_matches(v1_only[0], "a" * 40))


class DownloadedTorrentValidationTests(unittest.TestCase):
    def test_index_seeding_rejects_unsafe_torrent(self):
        evil = lt.bencode(
            {
                b"info": {
                    b"name": b"magnet-index",
                    b"piece length": 16384,
                    b"pieces": b"0" * 20,
                    b"files": [{b"length": 1, b"path": [b"..", b"escape.txt"]}],
                }
            }
        )
        fake_client = mock.MagicMock()
        fake_client.torrents_named.return_value = [
            ("/seeds/index", ["https://tracker.pirateface.co:6970/announce"], ["LICENSE"])
        ]
        fake_client.has.return_value = False
        with (
            mock.patch.object(api, "torrent_file", return_value=evil),
            mock.patch("pirateface.seed.clients.running", return_value=[fake_client]),
        ):
            index_seeding.add_newest("https://tracker.test:6970/abc/announce")
        fake_client.add.assert_not_called()

    def test_upgrade_switch_rejects_bad_infohash_and_unsafe_torrent(self):
        qbt = mock.MagicMock()
        qbt.has.return_value = False
        # Non-hex supersededBy must be rejected before API fetch.
        with mock.patch.object(api, "download") as dl:
            self.assertFalse(
                upgrade_execute.switch(
                    qbt, {"name": "m", "hash": "1" * 40, "save_path": "/s"}, {"supersededBy": "../evil"}, ["http://t/a"]
                )
            )
            dl.assert_not_called()

        # Unsafe torrent bytes must not be added to qBittorrent.
        evil = lt.bencode(
            {
                b"info": {
                    b"name": b"m",
                    b"piece length": 16384,
                    b"pieces": b"0" * 20,
                    b"files": [{b"length": 0, b"path": [b"link"], b"attr": b"l", b"symlink path": [b"etc", b"passwd"]}],
                }
            }
        )
        with mock.patch.object(api, "download", return_value=evil):
            self.assertFalse(
                upgrade_execute.switch(
                    qbt,
                    {"name": "m", "hash": "1" * 40, "save_path": "/s"},
                    {"supersededBy": "2" * 40},
                    ["http://t/a"],
                )
            )
        qbt.add.assert_not_called()
        qbt.remove.assert_not_called()

    def test_per_file_adder_rejects_mismatched_infohash_or_bad_root(self):
        qbt = mock.MagicMock()
        qbt.torrents.return_value = []
        adder = Adder(qbt)
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "model"
            src.mkdir()
            f = src / "weights.bin"
            f.write_bytes(b"hello world")
            real_torrent, _, _ = hybrid.build(src, ["http://t/a"], paths=["weights.bin"])
            # Mismatched infohashV2 must not be added.
            entry = {
                "name": "weights.bin",
                "torrent": "/api/files/x.torrent",
                "root": "a" * 64,
                "infohashV2": "f" * 64,
            }
            with mock.patch.object(api, "download", return_value=real_torrent):
                self.assertFalse(adder.add_file(entry, f, verified=True))
            qbt.add.assert_not_called()

            # Null infohashV2 and mismatched pieces root must be rejected cleanly.
            null_v2 = {**entry, "infohashV2": None}
            with mock.patch.object(api, "download", return_value=real_torrent):
                self.assertFalse(adder.add_file(null_v2, f, verified=True))
            qbt.add.assert_not_called()

            # Non-hex root must not be accepted.
            bad_root = {**entry, "root": "not-hex-../../.."}
            with mock.patch.object(api, "download", return_value=real_torrent):
                self.assertFalse(adder.add_file(bad_root, f, verified=True))
            qbt.add.assert_not_called()

    def test_upgrade_switch_rejects_self_reference_and_malformed_info_shapes(self):
        qbt = mock.MagicMock()
        qbt.has.return_value = True
        self.assertFalse(
            upgrade_execute.switch(
                qbt,
                {"name": "m", "hash": "1" * 40, "infohash_v1": "1" * 40, "save_path": "/s"},
                {"supersededBy": "1" * 40},
                ["http://t/a"],
            )
        )
        qbt.remove.assert_not_called()

        qbt.has.return_value = False
        malformed_infos = (
            {b"name": 1, b"length": 42},
            {b"name": b"m", b"files": [1]},
            {b"name": b"m", b"files": [{b"path": [1], b"length": 1}]},
        )
        for info in malformed_infos:
            blob = lt.bencode({b"info": info})
            with mock.patch.object(api, "download", return_value=blob):
                self.assertFalse(
                    upgrade_execute.switch(
                        qbt,
                        {"name": "m", "hash": "1" * 40, "save_path": "/s"},
                        {"supersededBy": "2" * 40},
                        ["http://t/a"],
                    )
                )
            with mock.patch.object(api, "torrent_file", return_value=blob):
                index_seeding.add_newest("https://tracker.test:6970/abc/announce")
        qbt.add.assert_not_called()
        qbt.remove.assert_not_called()

    def test_index_seeding_rejects_noncanonical_torrent_hash_drift(self):
        # Raw noncanonical key order inside info: 'pieces' before 'name' causes with_trackers() re-encode to change v1.
        noncanonical = (
            b"d4:infod6:pieces20:"
            + b"0" * 20
            + b"12:piece lengthi16384e4:name12:magnet-index5:filesld6:lengthi1e4:pathl7:LICENSEeeeee"
        )
        fake_client = mock.MagicMock()
        fake_client.torrents_named.return_value = [
            ("/seeds/index", ["https://tracker.pirateface.co:6970/announce"], ["LICENSE"])
        ]
        fake_client.has.return_value = False
        with (
            mock.patch.object(api, "torrent_file", return_value=noncanonical),
            mock.patch("pirateface.seed.clients.running", return_value=[fake_client]),
        ):
            index_seeding.add_newest("https://tracker.test:6970/abc/announce")
        fake_client.add.assert_not_called()

    def test_per_file_adder_deduplicates_case_insensitively(self):
        qbt = mock.MagicMock()
        qbt.torrents.return_value = [{"infohash_v2": "a" * 64}]
        adder = Adder(qbt)
        entry = {
            "name": "weights.bin",
            "torrent": "/api/files/x.torrent",
            "root": "b" * 64,
            "infohashV2": "A" * 64,
            "siblings": [{"infohash": "9" * 40}],
        }
        with (
            mock.patch.object(api, "file_root", return_value=entry),
            mock.patch.object(adder, "add_file") as add_file,
        ):
            adder.add_files([(Path("weights.bin"), "b" * 64)], "1" * 40, verified=True)
        add_file.assert_not_called()
        self.assertEqual(adder.had, {"a" * 64})


if __name__ == "__main__":
    unittest.main()

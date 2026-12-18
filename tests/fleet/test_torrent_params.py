"""#471: smart-seed fetches the planned model's .torrent by its infohash, so the Hugging Face web seed stays
attached when the repo's current .torrent is a different revision."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client import api
from pirateface.fleet import download

WEB_SEED = "https://huggingface.co/org/Name/resolve/0123456789abcdef/x.bin"


def _make_torrent(root, name, payload):
    """A real torrent named Name with x.bin and a Hugging Face url-list web seed: (bencoded .torrent, v1 infohash)."""
    src = root / name / "Name"
    src.mkdir(parents=True)
    (src / "x.bin").write_bytes(payload)
    (src / "config.json").write_bytes(b"{}")
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    ct = lt.create_torrent(fs)
    lt.set_piece_hashes(ct, str(src.parent))
    ct.add_url_seed(WEB_SEED)
    data = lt.bencode(ct.generate())
    return data, str(lt.torrent_info(data).info_hashes().v1)


class TorrentParamsTests(unittest.TestCase):
    """#471: the planned torrent's .torrent is fetched by infohash before the repo's current one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name)
        self.planned, self.planned_ih = _make_torrent(root, "planned", bytes(range(256)) * 400)
        self.latest, self.latest_ih = _make_torrent(root, "latest", bytes(range(255, -1, -1)) * 400)
        self.assertNotEqual(self.planned_ih, self.latest_ih)
        self.model = SimpleNamespace(infohash=self.planned_ih, repo_id="org/Name")

    def tearDown(self):
        self.tmp.cleanup()

    def params(self, by_hash, by_repo):
        with (
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=by_hash) as dl,
            mock.patch("pirateface.fleet.download.api.torrent_file", return_value=by_repo) as repo,
            mock.patch("pirateface.fleet.download._account_tracker", return_value=None),
        ):
            atp = download._torrent_params(self.model)
        return atp, dl, repo

    def test_planned_torrent_by_infohash_keeps_web_seed(self):
        atp, dl, repo = self.params(self.planned, self.latest)
        dl.assert_called_once_with("/api/torrents/" + self.planned_ih + ".torrent")
        repo.assert_not_called()
        self.assertIsNotNone(atp.ti)
        self.assertEqual(str(atp.ti.info_hashes().v1), self.planned_ih)
        self.assertTrue(any(s["url"].rstrip("/") == WEB_SEED for s in atp.ti.web_seeds()))

    def test_falls_back_to_repo_torrent_when_infohash_endpoint_has_none(self):
        self.model.infohash = self.latest_ih
        atp, dl, repo = self.params(None, self.latest)
        dl.assert_called_once_with("/api/torrents/" + self.latest_ih + ".torrent")
        repo.assert_called_once_with("org/Name")
        self.assertIsNotNone(atp.ti)
        self.assertEqual(str(atp.ti.info_hashes().v1), self.latest_ih)

    def test_fallback_repo_errors_still_leave_a_magnet(self):
        for error in (api.Unreachable("down"), api.LicenseRequired(403, "gated")):
            with (
                self.subTest(error=type(error).__name__),
                mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
                mock.patch("pirateface.fleet.download.api.download", return_value=None),
                mock.patch("pirateface.fleet.download.api.torrent_file", side_effect=error),
                mock.patch("pirateface.fleet.download._account_tracker", return_value=None),
            ):
                atp = download._torrent_params(self.model)
            self.assertIsNone(atp.ti)

    def test_infohash_mismatch_skips_torrent_and_uses_magnet(self):
        atp, _, _ = self.params(None, self.latest)  # only the repo's newer revision is available
        self.assertIsNone(atp.ti)
        self.assertEqual(str(atp.info_hashes.v1), self.planned_ih)


if __name__ == "__main__":
    unittest.main()

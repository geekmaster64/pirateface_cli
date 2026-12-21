"""The account seeding tracker is cached only when the answer is definitive, and a miss is retried."""

import contextlib
import io
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface.client import api
from pirateface.fleet import download

ACCOUNT = "https://tracker.pirateface.co:6970/cafebabe/announce"
PUBLIC = "udp://tracker.pirateface.co:6969/announce http://tracker.pirateface.co:6969/announce"


def _body(*extra):
    text = PUBLIC
    if extra:
        text = f"{text} {' '.join(extra)}"
    return text.encode()


class AccountTrackerTests(unittest.TestCase):
    def setUp(self):
        download._account_tracker_settled = False
        download._account_tracker_url = None
        download._account_tracker_retry_at = 0.0
        download._account_tracker_backoff = download._TRACKER_BACKOFF_START
        download._account_tracker_retry_noted = False
        self.now = 1_000.0
        self.clock = mock.patch.object(download, "_now", side_effect=lambda: self.now)
        self.clock.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.key_path = Path(self.tmp.name) / "key"
        self.key = mock.patch.object(download, "KEY_FILE", self.key_path)
        self.key.start()

    def tearDown(self):
        self.key.stop()
        self.clock.stop()
        self.tmp.cleanup()

    def test_fetch_saves_owner_only_and_is_cached(self):
        with (
            mock.patch.object(download, "read_key", return_value="pfct_test"),
            mock.patch.object(download, "_get", return_value=(200, _body(ACCOUNT))) as get,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            first = download._account_tracker()
            second = download._account_tracker()
        saved = self.key_path.parent / "seeding-tracker"
        self.assertEqual(first, ACCOUNT)
        self.assertEqual(second, ACCOUNT)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(saved.read_text(), ACCOUNT + "\n")
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(saved.parent.stat().st_mode), 0o700)
        self.assertIn("will be announced", out.getvalue())
        self.assertNotIn(ACCOUNT, out.getvalue())

    def test_unreachable_announces_saved_tracker_then_retries(self):
        saved_path = self.key_path.parent / "seeding-tracker"
        saved_path.write_text(ACCOUNT + "\n")
        saved_path.chmod(0o600)
        fresh = "https://tracker.pirateface.co:6970/newone/announce"
        with (
            mock.patch.object(download, "read_key", return_value="pfct_test"),
            mock.patch.object(download, "_get", side_effect=api.Unreachable("down")) as get,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(download._account_tracker(), ACCOUNT)
            self.assertEqual(download._account_tracker(), ACCOUNT)
            self.assertEqual(get.call_count, 1)
            self.assertIn("retrying", out.getvalue())
            self.assertNotIn(ACCOUNT, out.getvalue())
            self.now += download._TRACKER_BACKOFF_START - 1
            self.assertEqual(download._account_tracker(), ACCOUNT)
            self.assertEqual(get.call_count, 1)
            self.now += 1
            get.side_effect = None
            get.return_value = (200, _body(fresh))
            self.assertEqual(download._account_tracker(), fresh)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(saved_path.read_text(), fresh + "\n")
        self.assertEqual(stat.S_IMODE(saved_path.stat().st_mode), 0o600)
        self.assertTrue(download._account_tracker_settled)

    def test_retry_backoff_doubles(self):
        with (
            mock.patch.object(download, "read_key", return_value="pfct_test"),
            mock.patch.object(download, "_get", side_effect=api.Unreachable("down")) as get,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(download._account_tracker())
            self.now += download._TRACKER_BACKOFF_START
            self.assertIsNone(download._account_tracker())
            self.assertEqual(get.call_count, 2)
            self.now += download._TRACKER_BACKOFF_START
            self.assertIsNone(download._account_tracker())
            self.assertEqual(get.call_count, 2)
            self.now += download._TRACKER_BACKOFF_START
            self.assertIsNone(download._account_tracker())
        self.assertEqual(get.call_count, 3)

    def test_no_key_is_silent_and_cached(self):
        with (
            mock.patch.object(download, "read_key", return_value=None),
            mock.patch.object(download, "_get", side_effect=AssertionError("asked")) as get,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertIsNone(download._account_tracker())
            self.assertIsNone(download._account_tracker())
        get.assert_not_called()
        self.assertEqual(out.getvalue(), "")

    def test_answer_without_account_tracker_is_cached(self):
        with (
            mock.patch.object(download, "read_key", return_value="pfct_test"),
            mock.patch.object(download, "_get", return_value=(200, _body())) as get,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertIsNone(download._account_tracker())
            self.assertIsNone(download._account_tracker())
        self.assertEqual(get.call_count, 1)
        self.assertIn("no seeding points", out.getvalue())

    def test_refused_key_is_cached(self):
        with (
            mock.patch.object(download, "read_key", return_value="pfct_test"),
            mock.patch.object(download, "_get", return_value=(401, b"")) as get,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertIsNone(download._account_tracker())
            self.assertIsNone(download._account_tracker())
        self.assertEqual(get.call_count, 1)
        self.assertIn("no seeding points", out.getvalue())

    def test_account_tracker_is_its_own_tier(self):
        public = [
            "udp://tracker.pirateface.co:6969/announce",
            "http://tracker.pirateface.co:6969/announce",
        ]
        atp = lt.add_torrent_params()
        atp.trackers = list(public)
        with mock.patch.object(download, "_account_tracker", return_value=ACCOUNT):
            download._attach_account_tracker(atp)
        self.assertEqual([str(url) for url in atp.trackers], [*public, ACCOUNT])
        self.assertEqual(list(atp.tracker_tiers), [0, 1, 2])

    def test_no_account_tracker_leaves_the_public_pair_untiered(self):
        public = [
            "udp://tracker.pirateface.co:6969/announce",
            "http://tracker.pirateface.co:6969/announce",
        ]
        atp = lt.add_torrent_params()
        atp.trackers = list(public)
        with mock.patch.object(download, "_account_tracker", return_value=None):
            download._attach_account_tracker(atp)
        self.assertEqual([str(url) for url in atp.trackers], public)
        self.assertEqual(list(atp.tracker_tiers), [])


if __name__ == "__main__":
    unittest.main()

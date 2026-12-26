"""The account's tracker reaches torrents that are already open, also when the first lookup fails."""

import contextlib
import io
import tempfile
import unittest
from unittest import mock

import libtorrent as lt

from pirateface.fleet import account
from tests.fleet.local_site import listening_session

PUBLIC = ["udp://127.0.0.1:9/announce", "http://127.0.0.1:9/announce"]
MINE, OLD = (f"http://127.0.0.1:6970/{key}/announce" for key in ("mine", "old"))


class Stop(Exception):
    pass


class AccountTrackerTests(unittest.TestCase):
    def follow(self, trackers, answers):
        session = listening_session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False})
        atp = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{'ab' * 20}")
        with tempfile.TemporaryDirectory() as atp.save_path:
            atp.trackers, atp.tracker_tiers = trackers, list(range(len(trackers)))
            handle = session.add_torrent(atp)
            sleeps = [None] * answers.count(None) + [None, Stop]  # one more round after the tracker is on
            with (
                mock.patch.object(account, "_get_session"),
                mock.patch.object(account, "seeding_tracker", side_effect=answers),
                mock.patch.object(account.time, "sleep", side_effect=sleeps),
                contextlib.redirect_stdout(io.StringIO()) as out,
                self.assertRaises(Stop),
            ):
                account._follow({"ab": handle})
            found = [(t["url"], t["tier"]) for t in handle.trackers()]
            session.remove_torrent(handle)
        self.assertNotIn("6970", out.getvalue())
        return found

    def test_an_open_torrent_gets_it_on_its_own_tier_after_failed_lookups(self):
        self.assertEqual(self.follow(PUBLIC, [None, None, MINE]), [(PUBLIC[0], 0), (PUBLIC[1], 1), (MINE, 2)])

    def test_a_model_built_under_another_account_stops_announcing_there(self):
        self.assertEqual(self.follow([*PUBLIC, OLD], [MINE]), [(PUBLIC[0], 0), (PUBLIC[1], 1), (MINE, 2)])

    def test_every_tracker_is_announced_to_only_once_the_lookup_succeeds(self):
        settings = {"announce_to_all_tiers": True, "announce_to_all_trackers": True}
        for answers, calls in (([None], []), ([None, MINE], [mock.call(settings)])):
            with (
                self.subTest(answers),
                mock.patch.object(account, "_get_session") as session,
                mock.patch.object(account, "seeding_tracker", side_effect=[*answers, Stop]),
                mock.patch.object(account.time, "sleep", side_effect=[None] * answers.count(None) + [Stop]),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(Stop),
            ):
                account._follow({})
            self.assertEqual(session.return_value.apply_settings.mock_calls, calls)

    def test_a_torrent_with_unreadable_trackers_does_not_stop_the_others(self):
        broken, good = mock.Mock(), mock.Mock()
        broken.trackers.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        good.trackers.return_value = []
        with (
            mock.patch.object(account, "_get_session"),
            mock.patch.object(account, "seeding_tracker", return_value=MINE),
            mock.patch.object(account.time, "sleep", side_effect=Stop),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(Stop),
        ):
            account._follow({"a": broken, "b": good})
        good.add_tracker.assert_called_once_with({"url": MINE, "tier": 0})

    def test_nothing_is_changed_without_a_key(self):
        with mock.patch.object(account, "read_key", return_value=None), mock.patch.object(account, "_get_session") as s:
            account.start({})
        s.assert_not_called()


if __name__ == "__main__":
    unittest.main()

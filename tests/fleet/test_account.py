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

    def test_a_per_file_torrent_opened_later_gets_it_too(self):
        session = listening_session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False})
        model = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{'ab' * 20}")
        one_file = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{'cd' * 20}")
        with tempfile.TemporaryDirectory() as save_path:
            model.save_path = one_file.save_path = save_path
            model.trackers, model.tracker_tiers = PUBLIC, list(range(len(PUBLIC)))
            one_file.trackers, one_file.tracker_tiers = PUBLIC, list(range(len(PUBLIC)))
            model_handle, file_handle = session.add_torrent(model), session.add_torrent(one_file)
            files = {}

            def sleep(_seconds):
                if "file" not in files:  # the first pass sees only the model torrent, as startup does
                    files["file"] = file_handle
                    return
                raise Stop

            with (
                mock.patch.object(account, "_get_session"),
                mock.patch.object(account, "seeding_tracker", return_value=MINE),
                mock.patch.object(account.time, "sleep", side_effect=sleep),
                contextlib.redirect_stdout(io.StringIO()) as out,
                self.assertRaises(Stop),
            ):
                account._follow({"model": model_handle}, files)
            found = {
                id(handle): [(t["url"], t["tier"]) for t in handle.trackers()] for handle in (model_handle, file_handle)
            }
            session.remove_torrent(model_handle)
            session.remove_torrent(file_handle)
        expected = [(PUBLIC[0], 0), (PUBLIC[1], 1), (MINE, 2)]
        self.assertEqual(found[id(model_handle)], expected)
        self.assertEqual(found[id(file_handle)], expected)
        self.assertNotIn("6970", out.getvalue())

    def test_nothing_is_changed_without_a_key(self):
        with mock.patch.object(account, "read_key", return_value=None), mock.patch.object(account, "_get_session") as s:
            account.start({})
        s.assert_not_called()


if __name__ == "__main__":
    unittest.main()

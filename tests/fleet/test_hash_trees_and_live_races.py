"""Regression tests for hash_trees crashes and live status snapshot races."""

import unittest
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.fleet import hash_trees, live, stats


class HashTreesRegressionTests(unittest.TestCase):
    def test_layer_does_not_crash_with_negative_shift_on_unaligned_size(self):
        # leaves=16, last=15, size//16384=9 -> last+9=24 (3 bytes), but blocks=10 -> last+blocks=25.
        size = 16384 * 9 + 1
        tree = {b"mask": b"\x00\x00\x00", b"hashes": b""}
        self.assertIsNone(hash_trees._layer(tree, size, 16384 * 2))

    def test_watch_look_survives_magnet_handle_with_factor_none(self):
        watch = hash_trees.Watch()
        watch.base = watch.mark = 100 << 20
        magnet_handle = SimpleNamespace(
            factor=None,
            recent=10,
            received=0,
            rate=0,
            raised=0.0,
            changed=0.0,
            patience=60.0,
            unfinished=False,
            count=mock.Mock(),
            slow_down=mock.Mock(),
            speed_up=mock.Mock(),
        )
        known_handle = SimpleNamespace(
            factor=2,
            recent=16 << 20,
            received=0,
            rate=0,
            raised=0.0,
            changed=0.0,
            patience=60.0,
            unfinished=False,
            count=mock.Mock(),
            slow_down=mock.Mock(),
            speed_up=mock.Mock(),
        )
        pending = {"a" * 40: magnet_handle, "b" * 40: known_handle}
        with (
            mock.patch.object(hash_trees, "_memory", return_value=120 << 20),
            mock.patch.object(hash_trees, "_get_session", return_value=object()),
            mock.patch.object(hash_trees.alerts, "hash_requests", return_value=0),
            mock.patch.object(watch, "shrink_one") as shrink_one,
        ):
            watch.look(pending)
        known_handle.slow_down.assert_called_once()
        magnet_handle.slow_down.assert_not_called()
        shrink_one.assert_called_once()


class LiveStatusRaceTests(unittest.TestCase):
    def test_look_uses_statuses_from_its_own_snapshot(self):
        ih = "a" * 40
        fake_status = SimpleNamespace(
            state=lt.torrent_status.seeding,
            upload_payload_rate=0,
            download_payload_rate=0,
            num_peers=0,
            all_time_upload=0,
            all_time_download=0,
        )
        fake_handle = SimpleNamespace(status=lambda: fake_status, get_peer_info=list)
        s = stats.Stats({ih: fake_handle})
        status = live.Status(SimpleNamespace(entries=[]), s)

        original = s._snapshot

        def racing_snapshot():
            row = original()
            s.statuses = {}
            return row

        orig_snap = getattr(s, "snapshot_with_statuses", None)
        if orig_snap is not None:

            def race_after_return():
                row, statuses = orig_snap()
                s.statuses = {}
                return row, statuses

            with mock.patch.object(s, "snapshot_with_statuses", side_effect=race_after_return):
                status.look()
        else:
            with mock.patch.object(s, "_snapshot", side_effect=racing_snapshot):
                status.look()
        self.assertEqual(len(status.row["torrents"]), 1)


if __name__ == "__main__":
    unittest.main()

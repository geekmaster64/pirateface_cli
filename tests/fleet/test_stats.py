"""Smart Seeding statistics without tracker or site traffic."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface.fleet.stats import Stats, reporting


def handle(sent, received):
    return mock.Mock(
        status=mock.Mock(
            return_value=SimpleNamespace(
                all_time_upload=sent,
                all_time_download=received,
                upload_payload_rate=9,
                download_payload_rate=4,
                num_peers=2,
                save_path="/private/files",
            )
        )
    )


class SmartSeedStats(unittest.TestCase):
    def test_rates_and_run_totals_survive_removal_and_readd(self):
        handles = {"a": handle(20, 0), "b": handle(10, 0)}
        stats = Stats(handles)
        first = stats.snapshot()
        self.assertEqual((first["upload_Bps"], first["download_Bps"], first["peers"]), (18, 8, 4))
        self.assertIsNone(first["ratio"])
        self.assertNotIn("/private", json.dumps(first))
        del handles["a"]
        handles["b"].status.return_value.all_time_download = 10
        self.assertEqual(stats.snapshot()["ratio"], 3)
        handles["a"] = handle(5, 1)
        again = stats.snapshot()
        self.assertEqual((again["uploaded_bytes"], again["downloaded_bytes"]), (35, 11))
        self.assertEqual(again["torrents"][1]["uploaded_bytes"], 5)

    def test_unavailable_handle_does_not_double_count(self):
        h = handle(10, 4)
        stats = Stats({"a": h})
        stats.snapshot()
        h.status.side_effect = RuntimeError("removed")
        self.assertEqual(stats.snapshot()["torrents"], [])
        h.status.side_effect = None
        self.assertEqual(stats.snapshot()["uploaded_bytes"], 10)

    def test_plan_warnings_and_wake_time(self):
        stats = Stats({})
        stats.begin_plan(3)
        error = RuntimeError("fetch failed")
        error.__cause__ = TimeoutError()
        stats.failed(error)
        with mock.patch("time.time", return_value=100):
            stats.phase("waiting", 45)
        row = stats.snapshot()
        self.assertEqual((row["budget_skips"], row["failures"], row["stalls"]), (3, 1, 1))
        self.assertEqual(row["next_plan_at"], 145)
        stats.begin_plan(0)
        self.assertEqual(stats.snapshot()["stalls"], 0)
        self.assertIsNone(stats.snapshot()["next_plan_at"])

    def test_private_snapshot_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp) / "seeds"
            path = Path(tmp) / f"smart-seed-{os.getpid()}.json"
            with reporting(None, fleet, {}):
                self.assertFalse(path.exists())
            with self.assertRaises(SystemExit), reporting(fleet / "stats", fleet, {}):
                self.fail("accepted a stats file inside the seed directory")
            with reporting(tmp, fleet, {"a": handle(20, 10)}):
                row = json.loads(path.read_text())
                self.assertEqual((row["pid"], row["schema"], row["ratio"]), (os.getpid(), 1, 2))
                if os.name == "posix":
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(path.exists())

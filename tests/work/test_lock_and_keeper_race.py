"""Regression tests for pf work locking, Keeper.entries snapshot race, and Content-Length parsing."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface.fleet.store import HeldFile
from pirateface.work import checkpoint, hf_file, keep, runner, state
from pirateface.work.errors import WorkError


class WorkConcurrencyAndValidationTests(unittest.TestCase):
    def test_clear_progress_does_not_delete_active_workers_checkpoint(self):
        with tempfile.TemporaryDirectory() as d:
            state_file = Path(d) / "work-lease.json"
            with (
                mock.patch.object(checkpoint, "STATE_FILE", state_file),
                mock.patch.object(runner.user, "load_key", return_value="test-key"),
                mock.patch.object(runner, "_consent"),
                state.lock("lane1"),
            ):
                cp = checkpoint.files_path("lane1")
                cp.write_text('{"files":[]}')
                blocks = checkpoint.blocks_path("lane1")
                blocks.write_bytes(b"1234")

                args = SimpleNamespace(
                    name="lane1",
                    yes=True,
                    clear_progress=True,
                    max_size=None,
                    max_download_rate=None,
                    seed=False,
                    log_json=False,
                    status=False,
                    drain=False,
                )
                with self.assertRaises(SystemExit):
                    runner.run(args, trackers_of=lambda _k: ["http://t/a"])
                # Active worker's checkpoint and sidecar must survive untouched.
                self.assertTrue(cp.exists())
                self.assertTrue(blocks.exists())

    def test_keeper_entries_snapshots_held_entries_against_concurrent_append(self):
        ih1, ih2 = "a" * 40, "b" * 40
        e1 = HeldFile(file_root="1" * 64, path="a.bin", infohash=ih1, repo_id="o/m", torrent_name="m", size_bytes=10)
        e2 = HeldFile(file_root="2" * 64, path="b.bin", infohash=ih2, repo_id="o/m", torrent_name="m", size_bytes=10)

        keeper = keep.Keeper.__new__(keep.Keeper)
        keeper.held = SimpleNamespace(entries=[e1])
        keeper.handles = {}

        def racing_verified(infohash):
            # Simulate main thread appending a newly submitted torrent while heartbeat computes verified.
            keeper.held.entries = [e1, e2]
            return {"a.bin"}

        with mock.patch.object(keeper, "_verified", side_effect=racing_verified):
            got = keeper.entries
        self.assertEqual(got, [e1])

    def test_hf_file_check_turns_non_numeric_content_length_into_work_error(self):
        dl = hf_file.Download.__new__(hf_file.Download)
        dl.path = "weights.bin"
        dl.at = 0
        dl.size = 100
        answer = SimpleNamespace(status=200, headers={"Content-Length": "not-a-number"})
        with self.assertRaises(WorkError):
            dl._check(answer)


if __name__ == "__main__":
    unittest.main()

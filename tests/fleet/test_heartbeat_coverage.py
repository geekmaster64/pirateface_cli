"""A full node still names every model it holds, inside the same 500-file heartbeat cap.

The beat can carry at most MAX_ACTIVE_INFOHASHES file roots. Taking them from the front of the
held list filled that with one torrent's shards, and a model finished later never reached /seed.
The same budget now keeps one file of each torrent before a second file of any torrent.

    uv run --frozen python -m unittest tests.fleet.test_heartbeat_coverage -v

What a mistake in this file costs: the largest node vanishing from Models seeding while it holds
the files, or a beat that drops a file it still had room to name.
"""

import unittest
from types import SimpleNamespace
from unittest import mock

from pirateface.fleet import heartbeat
from pirateface.fleet.store import HeldFile


def _entry(infohash, path, file_root):
    return HeldFile(
        path=path,
        file_root=file_root,
        infohash=infohash,
        repo_id="org/Name",
        torrent_name="Name",
        size_bytes=4,
    )


class HeartbeatCoverageTests(unittest.TestCase):
    def test_over_the_cap_a_later_model_keeps_one_file(self):
        early = "a" * 40
        late = "b" * 40
        roots = [f"{n:064x}" for n in range(4)]
        entries = [
            _entry(early, "a1.bin", roots[0]),
            _entry(early, "a2.bin", roots[1]),
            _entry(early, "a3.bin", roots[2]),
            _entry(late, "b1.bin", roots[3]),
        ]
        rates = {(late, "b1.bin"): (50, 0)}
        progress = {(late, "b1.bin"): 1.0}
        with mock.patch.object(heartbeat, "MAX_ACTIVE_INFOHASHES", 2):
            body = heartbeat.payload(1024, entries, rates=rates, progress=progress)

        self.assertEqual(body["active_file_count"], 4)
        self.assertEqual(body["active_file_roots"], [roots[0], roots[3]])
        self.assertEqual(
            body["file_rates"],
            [
                {"file_root": roots[0], "upload_bps": 0, "download_bps": 0, "progress": 1.0},
                {"file_root": roots[3], "upload_bps": 50, "download_bps": 0, "progress": 1.0},
            ],
        )
        self.assertEqual(body["active_infohashes"], [early, late])

    def test_under_the_cap_every_file_is_named_one_model_first(self):
        early = "a" * 40
        late = "b" * 40
        roots = [f"{n:064x}" for n in range(3)]
        entries = [
            _entry(early, "a1.bin", roots[0]),
            _entry(early, "a2.bin", roots[1]),
            _entry(late, "b1.bin", roots[2]),
        ]
        body = heartbeat.payload(1024, entries)
        self.assertEqual(body["active_file_roots"], [roots[0], roots[2], roots[1]])
        self.assertEqual([rate["file_root"] for rate in body["file_rates"]], [roots[0], roots[2], roots[1]])

    def test_a_bad_root_does_not_hide_the_rest_of_that_model(self):
        early = "a" * 40
        other = "b" * 40
        good = "c" * 64
        entries = [
            _entry(early, "broken.bin", "not-a-root"),
            _entry(early, "a1.bin", good),
            _entry(other, "b1.bin", "d" * 64),
        ]
        with mock.patch.object(heartbeat, "MAX_ACTIVE_INFOHASHES", 2):
            body = heartbeat.payload(1024, entries)
        self.assertEqual(body["active_file_roots"], [good, "d" * 64])

    def test_a_pending_file_fills_a_slot_the_held_files_left_open(self):
        held = _entry("a" * 40, "held.bin", "a" * 64)
        pending = SimpleNamespace(path="new.bin", file_root="b" * 64, infohash="b" * 40)
        body = heartbeat.payload(1024, [held], pending=[pending])
        self.assertEqual([rate["file_root"] for rate in body["file_rates"]], ["a" * 64, "b" * 64])
        self.assertEqual(body["file_rates"][1]["progress"], 0.0)

    def test_held_models_keep_the_cap_ahead_of_a_pending_file(self):
        early = "a" * 40
        late = "b" * 40
        entries = [
            _entry(early, "a1.bin", "1" * 64),
            _entry(late, "b1.bin", "2" * 64),
        ]
        pending = SimpleNamespace(path="new.bin", file_root="3" * 64, infohash="c" * 40)
        with mock.patch.object(heartbeat, "MAX_ACTIVE_INFOHASHES", 2):
            body = heartbeat.payload(1024, entries, pending=[pending])
        self.assertEqual(body["active_file_roots"], ["1" * 64, "2" * 64])
        self.assertEqual([rate["file_root"] for rate in body["file_rates"]], ["1" * 64, "2" * 64])


if __name__ == "__main__":
    unittest.main()

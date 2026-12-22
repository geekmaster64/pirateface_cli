"""A rate snapshot that cannot read one handle must not drop the Smart Seeding heartbeat.

The /seed row is the POST. send() used to build that POST inside the same suppress that
caught the snapshot, so one handle whose file progress could not be indexed cancelled the
check-in and the row expired while seeding continued.

    uv run --frozen python -m unittest tests.fleet.test_heartbeat_survives -v

The cases go through heartbeat.send and RateSnapshot. The HTTP transport and the torrent
handles are stubs. What a mistake in this file costs: the board dropping a node that is
still seeding, or one bad handle hiding the rates of every other torrent.
"""

import json
import unittest
from unittest import mock

from pirateface.fleet import heartbeat, rates
from pirateface.fleet.store import HeldFile


def _entry(infohash, path="x.bin"):
    return HeldFile(
        path=path,
        file_root="",
        infohash=infohash,
        repo_id="org/Name",
        torrent_name="Name",
        size_bytes=4,
    )


class _Answer:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b"{}"


class _Status:
    upload_rate = 1000
    download_rate = 400


class _Files:
    def file_size(self, index):
        return 100


class _Torrent:
    def files(self):
        return _Files()


class _Good:
    def status(self):
        return _Status()

    def torrent_file(self):
        return _Torrent()

    def file_progress(self, flag):
        return [100]


class _BadStatus(_Status):
    download_rate = 9999


class _Short:
    """file_progress is shorter than the file index, so indexing it raises."""

    def status(self):
        return _BadStatus()

    def torrent_file(self):
        return _Torrent()

    def file_progress(self, flag):
        return []


class SnapshotSurvivesTests(unittest.TestCase):
    def test_send_posts_the_pledge_when_the_snapshot_raises(self):
        sent = {}

        def request(url, timeout, method, headers, data):
            sent["url"] = url
            sent["data"] = data
            return _Answer()

        def boom(entries):
            raise RuntimeError("file progress")

        infohash = "a" * 40
        with (
            mock.patch.object(heartbeat, "read_key", return_value=None),
            mock.patch.object(heartbeat, "request", request),
        ):
            heartbeat.send(74 * 1024**4, [_entry(infohash)], live=boom, node_id="1" * 32)
        self.assertIn("/api/smart-seed/heartbeat", sent["url"])
        body = json.loads(sent["data"])
        self.assertEqual(body["pledged_bytes"], 74 * 1024**4)
        self.assertEqual(body["active_file_roots"], [infohash])
        self.assertEqual(body["file_rates"][0]["upload_bps"], 0)
        self.assertEqual(body["file_rates"][0]["progress"], 1.0)
        self.assertEqual(body["node_id"], "1" * 32)

    def test_one_unreadable_handle_leaves_the_other_in_the_snapshot(self):
        good = "a" * 40
        bad = "b" * 40
        snap = rates.RateSnapshot({good: _Good(), bad: _Short()})
        with mock.patch.object(rates, "_file_index", return_value=0):
            file_rates, progress, download_bps, pending = snap([_entry(good, "good.bin"), _entry(bad, "bad.bin")])
        self.assertEqual(file_rates[(good, "good.bin")], (1000, 0))
        self.assertEqual(progress[(good, "good.bin")], 1.0)
        self.assertNotIn((bad, "bad.bin"), file_rates)
        self.assertEqual(download_bps, 400)
        self.assertEqual(pending, [])


if __name__ == "__main__":
    unittest.main()

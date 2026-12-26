"""When a download counts as stuck."""

import unittest
from unittest import mock

from pirateface import magnet

MB = 1 << 20


class CountsFromZeroAgain(unittest.TestCase):
    """Smart Seeding can add a torrent again during a download: libtorrent then counts its bytes from 0."""

    def setUp(self):
        self.now = 1000.0
        self.enterContext(mock.patch.object(magnet.time, "monotonic", lambda: self.now))
        self.clock = magnet.StallClock(0, min_rate_bps=20 * 1024, min_rate_window=300, deadline_seconds=3600)

    def run_for(self, seconds, received, rate, sharing=1):
        """Received so far, after that many seconds at a rate."""
        for _ in range(seconds):
            self.now += 1
            received += rate
            self.clock.check(received, checking=False, sharing=sharing)
        return received

    def test_a_healthy_download_goes_on(self):
        self.run_for(320, 0, 2 * MB)
        self.run_for(30, 0, 2 * MB)

    def test_a_slow_one_still_ends(self):
        self.run_for(100, 0, 1024)
        with self.assertRaisesRegex(TimeoutError, "averaged"):
            self.run_for(300, 0, 1024)

    def test_the_deadline_stays(self):
        self.run_for(3000, 0, MB)
        with self.assertRaisesRegex(TimeoutError, "deadline"):
            self.run_for(700, 0, MB)

    def test_four_that_share_a_connection_keep_their_shares(self):
        self.run_for(400, 0, 6 * 1024, sharing=4)  # over a quarter of the rate
        self.run_for(13_000, 0, 6 * 1024, sharing=4)  # under four times the deadline
        with self.assertRaisesRegex(TimeoutError, "deadline"):
            self.run_for(1100, 0, 6 * 1024, sharing=4)

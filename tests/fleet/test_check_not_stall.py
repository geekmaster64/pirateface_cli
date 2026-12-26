"""#401: a hash check of files already on disk is not a stall."""

import time
import unittest
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface import config, magnet
from pirateface.magnet import StallClock, watch_download

SIZE = 1000


class _Handle:
    """A handle that hash-checks for check_s seconds and then holds the whole file, or never progresses."""

    def __init__(self, check_s, never=False):
        self.t_end = time.monotonic() + check_s
        self.never = never

    def _checking(self):
        return time.monotonic() < self.t_end

    def status(self):
        if self.never:
            state = lt.torrent_status.downloading
        else:
            state = lt.torrent_status.checking_files if self._checking() else lt.torrent_status.seeding
        return SimpleNamespace(
            state=state,
            errc=SimpleNamespace(value=lambda: 0, message=lambda: ""),
            total_payload_download=0,
            download_rate=0,
        )

    def file_progress(self, _granularity):
        return [0] if self.never or self._checking() else [SIZE]


_TI = SimpleNamespace(files=lambda: SimpleNamespace(file_size=lambda _i: SIZE), name=lambda: "t")


class CheckingIsNotStallTests(unittest.TestCase):
    """#401: a hash check of files already on disk is not a stall."""

    def wait(self, h):
        with mock.patch.object(config, "STALL_TIMEOUT", 0.5):
            for _ in watch_download(h, _TI, [0], SIZE, min_rate_bps=1, min_rate_window=0.5, deadline_seconds=60):
                time.sleep(0.05)

    def test_long_check_is_not_a_stall(self):
        self.wait(_Handle(check_s=2))

    def test_no_progress_still_stalls(self):
        with self.assertRaises(TimeoutError):
            self.wait(_Handle(check_s=0, never=True))

    def test_downloads_that_share_a_slow_connection_are_not_too_slow_but_a_trickle_is(self):
        clock = mock.Mock(monotonic=mock.Mock(return_value=0.0))

        def watch(rate, together):
            """One look per second at a download of rate bytes per second; together: how many run in each second."""
            clock.monotonic.return_value = 0.0
            download = StallClock(0, min_rate_bps=20, min_rate_window=300)
            for second, sharing in enumerate(together, 1):
                clock.monotonic.return_value = float(second)
                download.check(rate * second, False, sharing)

        with mock.patch.object(magnet, "time", clock):
            watch(6, [4] * 1000)
            watch(6, [4] * 1000 + [1] * 60)  # the others are done: its slow start is not held against it at once
            for rate, together in ((6, [1] * 400), (4, [4] * 400)):
                with self.assertRaisesRegex(TimeoutError, "averaged"):
                    watch(rate, together)

    def test_downloads_that_share_a_connection_share_the_deadline(self):
        clock = mock.Mock(monotonic=mock.Mock(return_value=0.0))
        with mock.patch.object(magnet, "time", clock):
            for sharing, last in ((1, 100), (4, 400)):
                clock.monotonic.return_value = 0.0
                download = StallClock(0, deadline_seconds=100)
                for second in range(1, last + 1):
                    clock.monotonic.return_value = float(second)
                    download.check(second, False, sharing)
                clock.monotonic.return_value = last + sharing + 1.0
                with self.assertRaisesRegex(TimeoutError, "deadline"):
                    download.check(last + 1, False, sharing)

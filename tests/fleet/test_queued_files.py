"""The heartbeat names a file as on its way only when this node is really going to download it now.

Runs runner.run through one plan, with a real libtorrent torrent and stubs for the site and the downloads. The beats
are the ones the node posts. What a mistake here costs: the live board shows a download that never happens, or
misses one that does.
"""

import contextlib
import io
import json
import tempfile
import threading
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.fleet import heartbeat, plan, runner
from pirateface.fleet.download import FetchError
from pirateface.fleet.store import HeldFile, Store, file_path

SIZES = {"held.bin": 10, "next.bin": 10, "waiting.bin": 10, "too-big.bin": 100}
ROOTS = {name: str(number) * 64 for number, name in enumerate(SIZES, 1)}


class Done(Exception):
    pass


class QueuedFiles(unittest.TestCase):
    def setUp(self):
        self.fleet = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        web = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (web / "m").mkdir()
        for name, size in SIZES.items():
            (web / "m" / name).write_bytes(b"x" * size)
        with warnings.catch_warnings(action="ignore", category=DeprecationWarning):
            storage = lt.file_storage()
            lt.add_files(storage, str(web / "m"))
            torrent = lt.create_torrent(storage, 16 * 1024)
        lt.set_piece_hashes(torrent, str(web))
        info = lt.torrent_info(lt.bencode(torrent.generate()))
        self.infohash = str(info.info_hashes().v1)
        self.handle = SimpleNamespace(
            status=lambda: SimpleNamespace(upload_rate=0, download_rate=0),
            torrent_file=lambda: info,
            file_progress=lambda _flags: [0] * info.num_files(),
        )
        entry = HeldFile("held.bin", ROOTS["held.bin"], self.infohash, "o/m", "m", 10)
        self.write(entry.path)
        held = Store(self.fleet)
        held.entries = [entry]
        held.save()

    def write(self, name):
        path = file_path(self.fleet, HeldFile(name, "", self.infohash, "o/m", "m", 0))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * SIZES[name])

    def model(self, name):
        files = (plan.PlanFile(name, ROOTS[name], SIZES[name], 1, 0),)
        return plan.PlanModel("o/m", self.infohash, "", files)

    def beats(self, *names, failing=()):
        """The files each beat reports besides the held one: one beat during each download, then the one after."""
        seen, beat = [], []

        def request(url, timeout, method, headers, data):
            names = {root: name for name, root in ROOTS.items()}
            seen.append([names[rate["file_root"]] for rate in json.loads(data)["file_rates"]])
            return contextlib.nullcontext(io.BytesIO(b"{}"))

        def fetching(model, files, _sharing, _started):
            yield False
            budget, held, live, node, name = beat
            heartbeat.send(budget, held.entries, live, node, name)  # what the five minute timer does
            if files[0].path in failing:
                raise FetchError("stalled")
            self.write(files[0].path)
            return "m", files

        def sleep(seconds):
            # The wait for the next plan, not a look at the downloads.
            if seconds > 1 and threading.current_thread() is threading.main_thread():
                raise Done

        client = runner.Session(self.fleet)
        client.handles[self.infohash] = self.handle
        client.resume = lambda held: None
        client.fetching = fetching
        args = SimpleNamespace(budget=50, build=False, dir=str(self.fleet), max_down=None, max_up=None)
        args.stats_dir = args.unrecorded = args.name = None
        answer = plan.Plan(50, 0, tuple(self.model(name) for name in names), ())
        with (
            mock.patch.object(runner, "client_of", return_value=client),
            mock.patch.object(runner.plan, "fetch", return_value=answer),
            mock.patch.object(runner.time, "sleep", side_effect=sleep),
            mock.patch.object(heartbeat, "start", side_effect=lambda *a: beat.extend(a)),
            mock.patch.object(heartbeat, "read_key", return_value=None),
            mock.patch.object(heartbeat, "request", request),
            mock.patch.object(runner, "_demote_unverified"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.suppress(Done),
        ):
            runner.run(args)
        return [sorted(set(names) - {"held.bin"}) for names in seen[1:]]  # the first beat comes before any plan

    def test_a_file_that_does_not_fit_is_never_reported(self):
        self.assertEqual(self.beats("too-big.bin", "next.bin"), [["next.bin"], ["next.bin"]])

    def test_a_file_waiting_for_its_turn_is_reported(self):
        during_next, during_waiting, _after = self.beats("next.bin", "waiting.bin")
        self.assertEqual(during_next, ["next.bin", "waiting.bin"])
        self.assertIn("waiting.bin", during_waiting)

    def test_a_download_that_failed_is_not_reported_until_it_is_tried_again(self):
        self.assertEqual(self.beats("next.bin", failing=["next.bin"]), [["next.bin"], []])


if __name__ == "__main__":
    unittest.main()

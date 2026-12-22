"""#405: after a restart, held files are back in the session and checked; a failed check demotes the file.

A clean stop's resume data skips that check when the files still match. A same-length overwrite does not.
"""

import contextlib
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client import alerts
from pirateface.client.files import _file_index
from pirateface.fleet import plan, resume, runner
from pirateface.fleet.plan import PlanFile, PlanModel
from pirateface.fleet.resume import prune_resume, save_resume
from pirateface.fleet.store import RESUME_DIR, HeldFile, Store

PIECE = 256 * 1024


def _held(infohash, name="Name", path="x.bin", size=4, partial=False, repo="org/Name"):
    return HeldFile(
        path=path, file_root="", infohash=infohash, repo_id=repo, torrent_name=name, size_bytes=size, partial=partial
    )


def _make_torrent(root, payload):
    """A real torrent named Name with x.bin and config.json inside: (bencoded .torrent, v1 infohash)."""
    src = root / "src" / "Name"
    src.mkdir(parents=True)
    (src / "x.bin").write_bytes(payload)
    (src / "config.json").write_bytes(b"{}")  # two files, like every real listing
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    ct = lt.create_torrent(fs)
    lt.set_piece_hashes(ct, str(src.parent))
    data = lt.bencode(ct.generate())
    return data, str(lt.torrent_info(data).info_hashes().v1)


class ResumeHeldTests(unittest.TestCase):
    """#405: after a restart, held files are back in the session and checked; a failed check demotes the file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.fleet = Path(self.tmp.name) / "fleet"
        self.payload = bytes(range(256)) * 400
        self.data, self.ih = _make_torrent(Path(self.tmp.name), self.payload)
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.parent.mkdir(parents=True)
        target.write_bytes(self.payload)
        self.held = Store(self.fleet)
        self.held.entries = [_held(self.ih, size=len(self.payload))]
        self.handles = {}
        self.target = target
        self.saved = self.fleet / RESUME_DIR / f"{self.ih}.resume"
        self.pump = False
        self.session = self._session()

    def tearDown(self):
        if self.pump:
            alerts.stop_pump()
        for h in self.handles.values():
            self.session.remove_torrent(h)
        del self.session
        self.tmp.cleanup()

    def _session(self):
        return lt.session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
                "min_reconnect_time": 0,  # a first connection made too early is tried again at once
                "max_failcount": 1000,
                "alert_mask": lt.alert.category_t.status_notification | lt.alert.category_t.storage_notification,
            }
        )

    def resume(self, data):
        with self.site(data):
            t0 = time.monotonic()
            runner._resume_held(self.fleet, self.held, self.handles)
            return time.monotonic() - t0

    @contextlib.contextmanager
    def site(self, data):
        with (
            mock.patch.object(runner, "_get_session", side_effect=lambda: self.session),
            mock.patch("pirateface.fleet.download._get_session", side_effect=lambda: self.session),
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=None),
            mock.patch("pirateface.fleet.download.api.torrent_file", return_value=data),
        ):
            yield

    def checked(self):
        h = self.handles[self.ih]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st = h.status()
            if st.state in (lt.torrent_status.seeding, lt.torrent_status.finished, lt.torrent_status.downloading):
                return h
            time.sleep(0.1)
        self.fail(f"check did not finish: {h.status().state}")

    def test_restart_seeds_held_files(self):
        self.resume(self.data)
        h = self.checked()
        ti = h.torrent_file()
        i = _file_index(ti, "x.bin")
        other = _file_index(ti, "config.json")
        self.assertEqual(h.file_progress(lt.torrent_handle.piece_granularity)[i], len(self.payload))
        self.assertEqual(h.file_priority(other), 0)
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertFalse(self.held.entries[0].partial)

    def test_corrupt_held_file_becomes_partial(self):
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.write_bytes(b"\xff" + self.payload[1:])
        self.resume(self.data)
        h = self.checked()
        i = _file_index(h.torrent_file(), "x.bin")
        self.assertEqual(h.file_priority(i), 0)
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertTrue(self.held.entries[0].partial)
        self.assertEqual(self.held.held_roots(), [])

    def test_no_torrent_file_does_not_block_or_demote(self):
        self.assertLess(self.resume(None), 1.0)
        self.assertIn(self.ih, self.handles)
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertFalse(self.held.entries[0].partial)

    def test_missing_file_not_readded(self):
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.unlink()
        self.resume(self.data)
        self.assertNotIn(self.ih, self.handles)
        self.assertFalse(target.exists())

    def test_clean_restart_skips_the_full_check(self):
        self._save()
        states = self._restart()
        self.assertNotIn(lt.torrent_status.checking_files, states)
        self.assertTrue(states & {lt.torrent_status.seeding, lt.torrent_status.finished})
        h = self.handles[self.ih]
        self.assertEqual(h.file_priority(_file_index(h.torrent_file(), "config.json")), 0)
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertFalse(self.held.entries[0].partial)

    def test_same_length_overwrite_is_rechecked_and_demoted(self):
        self._save()
        self._change()
        self.assertIn(lt.torrent_status.checking_files, self._restart())
        self.checked()
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertTrue(self.held.entries[0].partial)

    def test_a_change_between_the_check_and_the_next_plan_round_is_not_trusted(self):
        for name, change in (("overwritten", self._change), ("deleted", self.target.unlink)):
            with self.subTest(name):
                self.target.write_bytes(self.payload)
                self._run_until_checked(change)
                self.assertFalse(self.saved.exists())
                self._new_session()

    def test_a_stop_before_the_next_plan_round_saves(self):
        self._run_until_checked(None)
        self.assertNotIn(lt.torrent_status.checking_files, self._restart())

    def test_a_change_during_the_save_is_not_trusted(self):
        self._check()
        real = alerts.resume_data

        def change_after(h, **kwargs):
            blob = real(h, **kwargs)
            self._change()
            return blob

        with mock.patch.object(alerts, "resume_data", change_after):
            self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)
        self.assertFalse(self.saved.exists())

    def test_one_bad_byte_costs_only_its_own_piece(self):
        # A v2-only .torrent without piece hashes: a downloader can get them only from the seeder's resume data.
        # smart-seed refuses these today, so the torrent is added here rather than by the runner.
        self.payload = b"".join(bytes([i + 1]) * PIECE for i in range(24))
        src = Path(self.tmp.name) / "v2" / "Name"
        src.mkdir(parents=True)
        (src / "x.bin").write_bytes(self.payload)
        (src / "z.bin").write_bytes(b"z")
        fs = lt.file_storage()
        lt.add_files(fs, str(src))
        ct = lt.create_torrent(fs, PIECE, flags=lt.create_torrent.v2_only)
        lt.set_piece_hashes(ct, str(src.parent))
        torrent = ct.generate()
        del torrent[b"piece layers"]
        data = lt.bencode(torrent)
        self.ih = str(lt.torrent_info(data).info_hashes().v2)
        self.held.entries = [_held(self.ih, size=len(self.payload))]
        shutil.copytree(src, self.fleet / self.ih / "Name")
        self.target = self.fleet / self.ih / "Name" / "x.bin"

        def params(folder):
            atp = lt.add_torrent_params()
            atp.ti, atp.save_path = lt.torrent_info(data), str(folder)
            return atp

        resume.expect(self.fleet, self.ih, lt.torrent_info(data))
        self.handles[self.ih] = self.session.add_torrent(params(self.fleet / self.ih))
        self._wait_for(lambda: self.handles[self.ih].status().is_seeding)
        alerts.start_pump(self.session, False)
        self.pump = True
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        before = self.target.stat()
        self._change()
        os.utime(self.target, ns=(before.st_atime_ns, before.st_mtime_ns))  # so the resume data is still used
        self._new_session()
        resumed = resume.attach_resume(params(self.fleet / self.ih), self.fleet, self.ih)
        self.handles[self.ih] = self.session.add_torrent(resumed)
        self._wait_for(lambda: self.handles[self.ih].status().is_seeding)

        peer, failed = self._session(), []
        download = peer.add_torrent(params(Path(self.tmp.name) / "peer"))

        def rejected():
            download.connect_peer(("127.0.0.1", self.session.listen_port()))
            peer.wait_for_alert(200)
            new = [int(a.piece_index) for a in peer.pop_alerts() if isinstance(a, lt.hash_failed_alert)]
            failed.extend(new)
            return failed and not new

        self._wait_for(rejected)
        self.assertEqual(set(failed), {0})

    def test_a_fetched_file_is_saved_but_a_refetch_of_a_deleted_one_is_not(self):
        self._check()
        seed = self._session()
        atp = lt.add_torrent_params()
        atp.ti, atp.save_path = lt.torrent_info(self.data), str(Path(self.tmp.name) / "src")
        seed.add_torrent(atp)
        self._fetch("config.json", 2, seed)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.saved.unlink()
        # libtorrent still counts these pieces as present, so this fetch ends without writing the file again
        self.target.unlink()
        self._fetch("x.bin", len(self.payload), seed)
        self.assertEqual(save_resume(self.fleet, Store(self.fleet, self.held.entries), self.handles), 0)

    def test_damaged_resume_data_is_checked(self):
        self._save()
        data = self.saved.read_bytes()
        for name, damaged in (("empty", b""), ("cut short", data[: len(data) // 2]), ("not ours", b"\xff" * 99)):
            with self.subTest(name):
                self.saved.write_bytes(damaged)
                self.assertIn(lt.torrent_status.checking_files, self._restart())
                self.checked()

    def test_size_cap(self):
        ti = mock.Mock()
        for size, cap in ((0, 8 << 20), (4 << 30, (4 << 30) // 100)):
            ti.total_size.return_value = size
            self.assertEqual(resume._cap(ti), cap)
        self._save()
        with mock.patch.object(resume, "_MIN_CAP", 0):
            self.assertIn(lt.torrent_status.checking_files, self._restart())
            self.checked()
            self.saved.unlink()
            alerts.start_pump(self.session, False)
            self.pump = True
            self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)
        self.assertFalse(self.saved.exists())

    @unittest.skipUnless(os.name == "posix", "Windows has no file mode")
    def test_only_this_user_can_read_resume_data(self):
        self._save()
        self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)

    def test_prune_keeps_only_resume_data_of_held_torrents(self):
        self._save()
        other = self.saved.with_name(f"{'b' * 40}.resume")
        killed_save = self.saved.with_name(f".{'c' * 32}.part")
        for path in (other, killed_save):
            path.write_bytes(b"x")
        prune_resume(self.fleet, self.held)
        self.assertEqual(list(self.saved.parent.iterdir()), [self.saved])
        self.held.entries = []
        prune_resume(self.fleet, self.held)
        self.assertEqual(list(self.saved.parent.iterdir()), [])

    def _wait_for(self, condition):
        end = time.monotonic() + 30
        while not condition():
            self.assertLess(time.monotonic(), end, "timed out")
            time.sleep(0.05)

    def _change(self):
        """Same length, one byte different, another modification time."""
        before = self.target.stat().st_mtime_ns
        self.target.write_bytes(bytes([self.payload[0] ^ 255]) + self.payload[1:])
        os.utime(self.target, ns=(before, before + 1_000_000_000))

    def _check(self):
        self.resume(self.data)
        self.checked()
        alerts.start_pump(self.session, False)
        self.pump = True

    def _save(self):
        self._check()
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)

    def _new_session(self):
        if self.pump:
            alerts.stop_pump()
            self.pump = False
        for h in self.handles.values():
            self.session.remove_torrent(h)
        self.handles.clear()
        self.session = self._session()

    def _restart(self):
        """The states the held torrent goes through in a new session, up to the end of its check."""
        self._new_session()
        self.resume(self.data)
        self.checked()
        return {a.state for a in self.session.pop_alerts() if isinstance(a, lt.state_changed_alert)}

    def _run_until_checked(self, change):
        """A real run whose check ends while it waits for the next plan round. change happens after that; then the
        run goes through one more round and stops. Without a change it stops at once."""
        self.session.apply_settings({"active_checking": 0})
        alerts.start_pump(self.session, False)
        self.pump = True
        waits = []

        def wait(_seconds):
            waits.append(1)
            if len(waits) == 1:
                self.assertIn(self.handles[self.ih].status().state, runner._CHECKING)
                self.session.apply_settings({"active_checking": 1})
                self.checked()
                if change:
                    change()
                    return
            raise KeyboardInterrupt

        nothing = SimpleNamespace(models=(), allocated_bytes=0, evict=())
        with (
            self.site(self.data),
            mock.patch.object(runner.heartbeat, "send"),
            mock.patch.object(runner.heartbeat, "start"),
            mock.patch.object(runner.plan, "fetch", return_value=nothing),
            mock.patch.object(runner, "time", SimpleNamespace(sleep=wait)),
            self.assertRaises(SystemExit),
        ):
            held = Store(self.fleet, list(self.held.entries))
            runner._seed(SimpleNamespace(budget=1 << 30), self.fleet, held, self.handles, None, "node", None)

    def _fetch(self, path, size, seed):
        file = PlanFile(path=path, file_root="", size_bytes=size, seeders=1, leechers=0)
        job = SimpleNamespace(model=PlanModel("org/Name", self.ih, "test", (file,)), files=(file,))
        done = threading.Event()

        def connect():
            while not done.wait(0.2):
                self.handles[self.ih].connect_peer(("127.0.0.1", seed.listen_port()))

        thread = threading.Thread(target=connect, daemon=True)
        thread.start()
        try:
            with self.site(self.data):
                runner._fetch(job, self.fleet, self.held, self.handles)
        finally:
            done.set()
            thread.join()


class SeedStopTests(unittest.TestCase):
    """SIGINT and SIGTERM leave the process through the same save as a normal exit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fleet = Path(self.tmp.name)
        self.held = Store(self.fleet)
        self.saved = []
        self.sigint = signal.getsignal(signal.SIGINT)
        self.sigterm = signal.getsignal(signal.SIGTERM)

    def tearDown(self):
        signal.signal(signal.SIGINT, self.sigint)
        signal.signal(signal.SIGTERM, self.sigterm)
        self.tmp.cleanup()

    @unittest.skipUnless(os.name == "posix", "SIGTERM ends the process on Windows")
    def test_sigterm_saves_resume_data_and_exits_clean(self):
        def _loop(*_args):
            os.kill(os.getpid(), signal.SIGTERM)

        with self.assertRaises(SystemExit) as caught:
            self._seed(loop=_loop)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(self.saved, [True])
        self.assertEqual(signal.getsignal(signal.SIGTERM), self.sigterm)

    def test_keyboard_interrupt_saves_resume_data_and_exits_clean(self):
        def _loop(*_args):
            raise KeyboardInterrupt

        with self.assertRaises(SystemExit) as caught:
            self._seed(loop=_loop)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(self.saved, [True])

    def test_failed_first_plan_still_saves_resume_data(self):
        with self.assertRaises(SystemExit) as caught:
            self._seed(fetch=plan.Unavailable("down"))
        self.assertNotEqual(caught.exception.code, 0)
        self.assertEqual(self.saved, [True])
        self.assertEqual(signal.getsignal(signal.SIGINT), self.sigint)

    def _seed(self, fetch=None, loop=None):
        args = SimpleNamespace(budget=1)
        current = SimpleNamespace(models=[], allocated_bytes=0)
        fetch_patch = (
            mock.patch.object(runner.plan, "fetch", side_effect=fetch)
            if isinstance(fetch, Exception)
            else mock.patch.object(runner.plan, "fetch", return_value=current)
        )
        with (
            mock.patch.object(runner, "_resume_held"),
            mock.patch.object(runner, "save_resume", side_effect=lambda *_a, **_k: self.saved.append(True)),
            mock.patch.object(runner.heartbeat, "send"),
            mock.patch.object(runner.heartbeat, "start"),
            fetch_patch,
            mock.patch.object(runner, "_loop", side_effect=loop),
        ):
            runner._seed(args, self.fleet, self.held, {}, None, "node", None)

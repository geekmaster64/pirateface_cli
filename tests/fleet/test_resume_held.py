"""#405: after a restart, held files are back in the session and checked; a failed check demotes the file.

A clean stop's resume data skips that check when the files still match. A same-length overwrite does not.
"""

import contextlib
import io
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
from pirateface.fleet import account, download, hash_trees, plan, resume, runner
from pirateface.fleet.plan import PlanFile, PlanModel
from pirateface.fleet.resume import prune_resume, save_resume
from pirateface.fleet.store import RESUME_DIR, HeldFile, Store, unrecorded
from tests.fleet.local_site import listening_session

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


class _Stop(Exception):
    """Raised by the stubbed plan fetch to end the loop under test."""


class _HeldTorrent(unittest.TestCase):
    """A fleet folder holding x.bin of a real torrent, and a local session to add it to."""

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
            self.session.remove_torrent(h.raw)
        del self.session
        self.tmp.cleanup()

    def _session(self):
        return listening_session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
                "enable_outgoing_utp": False,  # a peer that does not answer over uTP is tried over TCP 15 s later
                "min_reconnect_time": 0,  # a first connection made too early is tried again at once
                "max_failcount": 1000,
                "alert_mask": lt.alert.category_t.status_notification | lt.alert.category_t.storage_notification,
            }
        )

    def resume(self, data, **torrent_file):
        with self.site(data, **torrent_file):
            t0 = time.monotonic()
            runner._resume_held(self.fleet, self.held, self.handles)
            return time.monotonic() - t0

    @contextlib.contextmanager
    def site(self, data, **torrent_file):
        with (
            mock.patch.object(hash_trees, "_get_session", side_effect=lambda: self.session),
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=None),
            mock.patch("pirateface.fleet.download.api.torrent_file", **(torrent_file or {"return_value": data})),
        ):
            yield

    def _new_session(self):
        if self.pump:
            alerts.stop_pump()
            self.pump = False
        for h in self.handles.values():
            self.session.remove_torrent(h.raw)
        self.handles.clear()
        self.session = self._session()

    def checked(self):
        h = self.handles[self.ih]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st = h.status()
            if st.state in (lt.torrent_status.seeding, lt.torrent_status.finished, lt.torrent_status.downloading):
                return h
            time.sleep(0.1)
        self.fail(f"check did not finish: {h.status().state}")


class ResumeHeldTests(_HeldTorrent):
    """#405: after a restart, held files are back in the session and checked; a failed check demotes the file."""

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
                self._run(change)
                self.assertFalse(self.saved.exists())
                self._new_session()

    def test_a_stop_before_the_next_plan_round_saves(self):
        self._run()
        self.assertNotIn(lt.torrent_status.checking_files, self._restart())

    def test_a_finished_check_is_saved_while_pf_is_still_running(self):
        self._check()
        self.assertFalse(self.saved.exists())
        self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 1)
        if os.name == "posix":
            self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 0)  # already on disk
        self.assertNotIn(lt.torrent_status.checking_files, self._restart())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs file permissions")
    def test_an_unreadable_file_is_checked_again(self):
        self._save()
        self.target.chmod(0)
        try:
            atp = lt.add_torrent_params()
            atp.ti = lt.torrent_info(self.data)
            self.assertIsNone(resume.attach_resume(atp, self.fleet, self.ih))
        finally:
            self.target.chmod(0o600)

    def test_save_checked_reports_outside_the_lock(self):
        self._check()
        locked = []
        with mock.patch.object(resume.ui, "say", lambda _line: locked.append(resume._save_lock.locked())):
            self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 1)
        self.assertEqual(locked, [False])

    def test_a_failed_save_is_reported_outside_the_lock_and_retried(self):
        self._check()
        attempts, locked = [], []

        def fail(*_args):
            attempts.append(1)
            raise OSError("no space left on device")

        def report(*_args, **_kwargs):
            locked.append(resume._save_lock.locked())

        with mock.patch.object(resume, "_save_one", fail), mock.patch.object(resume, "print", report, create=True):
            self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 0)
            self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 0)
        self.assertEqual(attempts, [1, 1])
        self.assertEqual(locked, [False, False])

    def test_an_over_cap_save_is_not_retried(self):
        self._check()
        attempts = []

        def fail(*_args):
            attempts.append(1)
            raise resume._OverCapError("too big")

        with mock.patch.object(resume, "_save_one", fail), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 0)
            self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 0)
        self.assertEqual(attempts, [1])

    def test_forget_drops_the_saved_record(self):
        self._check()
        self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 1)
        self.assertIn((self.fleet, self.ih), resume._saved_record)
        resume.forget(self.fleet, self.ih)
        self.assertNotIn((self.fleet, self.ih), resume._saved_record)

    def test_a_change_after_that_save_is_not_kept(self):
        self._check()
        self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 1)
        self._change()
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)
        self.assertFalse(self.saved.exists())

    def test_a_changed_file_is_not_flushed_to_disk(self):
        self._check()
        self.assertEqual(resume.save_checked(self.fleet, self.held, self.handles), 1)
        self._change()
        calls = []
        real = alerts.resume_data

        def counted(handle, **kwargs):
            calls.append(1)
            return real(handle, **kwargs)

        with mock.patch.object(alerts, "resume_data", counted):
            self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)
        self.assertEqual(calls, [])
        self.assertFalse(self.saved.exists())

    @unittest.skipUnless(os.name == "posix", "SIGTERM ends the process on Windows")
    def test_sigterm_saves_and_then_ends_the_process(self):
        ended = []
        handler = signal.signal(signal.SIGTERM, lambda *_: ended.append(self.saved.is_file()))
        self.addCleanup(signal.signal, signal.SIGTERM, handler)
        self._run(stop=signal.SIGTERM)
        self.assertEqual(ended, [True])  # the signal is passed on, once the data is saved

    def test_a_failed_first_plan_still_saves(self):
        self._run(first_plan=plan.Unavailable("down"))
        self.assertTrue(self.saved.is_file())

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
        with self.site(data):
            self.handles[self.ih] = hash_trees.add(params(self.fleet / self.ih))
        self._wait_for(lambda: self.handles[self.ih].status().is_seeding)
        alerts.start_pump(self.session, False)
        self.pump = True
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        before = self.target.stat()
        self._change()
        os.utime(self.target, ns=(before.st_atime_ns, before.st_mtime_ns))  # so the resume data is still used
        self._new_session()
        resumed = resume.attach_resume(params(self.fleet / self.ih), self.fleet, self.ih)
        with self.site(data):
            self.handles[self.ih] = hash_trees.add(resumed)
        self._wait_for(lambda: self.handles[self.ih].status().is_seeding)

        peer, failed = self._session(), []
        fetching = peer.add_torrent(params(Path(self.tmp.name) / "peer"))

        def rejected():
            fetching.connect_peer(("127.0.0.1", self.session.listen_port()))
            peer.wait_for_alert(200)
            new = [int(a.piece_index) for a in peer.pop_alerts() if isinstance(a, lt.hash_failed_alert)]
            failed.extend(new)
            return failed and not new

        self._wait_for(rejected)
        self.assertEqual(set(failed), {0})

    def test_a_fetched_file_is_saved_but_a_refetch_of_a_deleted_one_is_not(self):
        self._check()
        seed = self._seed_session()
        self._fetch({"config.json": 2}, seed)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.saved.unlink()
        # libtorrent still counts these pieces as present, so this fetch ends without writing the file again
        self.target.unlink()
        self._fetch({"x.bin": len(self.payload)}, seed)
        self.assertEqual(save_resume(self.fleet, Store(self.fleet, self.held.entries), self.handles), 0)

    def test_output_that_blocks_does_not_hold_up_the_save(self):
        self._check()
        blocked = threading.Event()
        self.addCleanup(blocked.set)
        with mock.patch.object(resume, "print", lambda *_args, **_kwargs: blocked.wait(), create=True):
            started = time.monotonic()
            self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(self.saved.is_file())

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

    def test_the_users_own_files_in_the_resume_folder_stay(self):
        folder = self.fleet / RESUME_DIR
        (folder / f"{'b' * 40}.resume").mkdir(parents=True)
        mine = [folder / "cv.pdf", folder / f"{'b' * 41}.resume", folder / "old" / f"{'b' * 40}.resume"]
        for path in mine:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"x")
        prune_resume(self.fleet, self.held)
        self.assertEqual(unrecorded(self.fleet, self.held.entries), sorted(mine))

    def test_a_file_changed_after_a_failed_fetch_is_not_trusted(self):
        self._fail_change_and_fetch_again(mock.patch.object(alerts, "flush_to_disk", side_effect=TimeoutError))

    def test_a_file_changed_after_a_stalled_fetch_is_not_trusted(self):
        self._fail_change_and_fetch_again(self._stall())

    def test_a_file_changed_before_its_fetch_stalled_is_not_trusted(self):
        self._lose_before_the_stall(lambda other: other.write_bytes(b"[]"))

    def test_a_file_deleted_before_its_fetch_stalled_is_not_trusted(self):
        self._lose_before_the_stall(Path.unlink)

    def test_a_file_changed_before_its_slow_fetch_was_closed_is_not_trusted(self):
        self._check()
        other = self.target.with_name("config.json")

        def slow(*args, **kwargs):
            yield from watch(*args, **kwargs)
            self._wait_for(lambda: other.exists() and other.read_bytes() == b"{}")
            other.write_bytes(b"[]")
            yield True

        watch = download.watch_download
        with mock.patch.object(download, "watch_download", slow):
            self._fetch({"config.json": 2}, self._seed_session(), until=True)
        self._wait_for(lambda: self.handles[self.ih].status().state in resume._COMPLETE)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)

    def test_a_stall_without_any_bytes_keeps_the_torrent_trusted(self):
        self._check()
        with self._stall_without_bytes():
            self._fetch({"config.json": 2}, self._session())
        self._wait_for(lambda: self.handles[self.ih].status().state in resume._COMPLETE)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)

    def test_a_changed_part_file_is_not_trusted_after_a_stall(self):
        self._lose_the_part_file(self._flip, self._stall_without_bytes())

    def test_a_deleted_part_file_is_not_trusted_after_a_stall(self):
        self._lose_the_part_file(Path.unlink, self._stall_without_bytes())

    def test_a_changed_part_file_is_not_trusted_after_another_fetch(self):
        self._lose_the_part_file(self._flip)

    def test_a_deleted_part_file_is_not_trusted_after_another_fetch(self):
        self._lose_the_part_file(Path.unlink)

    def test_an_unchanged_part_file_stays_trusted(self):
        _part, seed = self._fetch_with_a_part_file()
        seed.pause()  # else it may send bytes of z.bin before the stall
        self._wait_for(lambda: self.handles[self.ih].status().num_peers == 0)
        with self._stall_without_bytes():
            self._fetch({"z.bin": PIECE}, self._session())
        self._wait_for(lambda: self.handles[self.ih].status().state in resume._COMPLETE)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.assertNotIn(lt.torrent_status.checking_files, self._restart())

    def test_a_torrent_file_named_like_a_part_file_keeps_its_record(self):
        ti, path = self._record({"notes.parts": b"good"})
        path.write_bytes(b"bad, and longer")
        resume.expect_fetched(self.fleet, self.ih, ti, unsure=())
        self.assertNotEqual(resume._expected[self.fleet, self.ih], resume._snapshot(self.fleet, self.ih, ti))

    def test_a_file_from_before_a_failed_fetch_is_unsure_after_it(self):
        ti, path = self._record({"x.bin": b"half"})
        for ended in ({"unsure": [0]}, {"fetched": [0]}):  # a later fetch does not make it good again
            resume.expect_fetched(self.fleet, self.ih, ti, **ended)
            self.assertEqual(resume._expected[self.fleet, self.ih]["Name/x.bin"], resume._UNSURE)
        self.assertTrue(path.is_file())

    def test_what_a_failed_fetch_left_with_less_than_a_piece_is_not_recorded(self):
        ti, path = self._record({"x.bin": b"half"}, before=lambda path: path.unlink())
        path.write_bytes(b"half")
        for ended in ({"unsure": []}, {"fetched": [0]}):
            resume.expect_fetched(self.fleet, self.ih, ti, **ended)
            self.assertNotEqual(resume._expected[self.fleet, self.ih], resume._snapshot(self.fleet, self.ih, ti))

    def test_a_file_gone_before_its_fetch_ended_is_not_trusted(self):
        ti, _path = self._record({"x.bin": b"half"}, before=lambda path: path.unlink())
        resume.expect_fetched(self.fleet, self.ih, ti, fetched=[0])
        self.assertNotEqual(resume._expected[self.fleet, self.ih], resume._snapshot(self.fleet, self.ih, ti))

    def test_a_released_torrent_leaves_no_record(self):
        self._check()
        client = runner.Session(self.fleet)
        client.handles = self.handles
        with self.site(self.data):
            client.release(self.ih)
        self.assertNotIn((self.fleet, self.ih), resume._expected)

    def test_a_torrent_added_by_magnet_takes_over_no_record(self):
        ti = lt.torrent_info(self.data)
        resume.expect(self.fleet, self.ih, ti)
        with self.site(None):
            for _ in download._open_handle(
                SimpleNamespace(infohash=self.ih, repo_id="org/Name"), self.fleet, self.handles
            ):
                time.sleep(0.01)
        self.assertNotIn((self.fleet, self.ih), resume._expected)
        resume.expect(self.fleet, self.ih, ti)
        resume.prepare(lt.add_torrent_params(), self.fleet, self.ih)
        self.assertNotIn((self.fleet, self.ih), resume._expected)

    @unittest.skipUnless(os.name == "posix", "Windows needs a privilege to make a symlink")
    def test_a_linked_resume_folder_is_not_cleaned(self):
        behind = Path(self.tmp.name) / "elsewhere"
        behind.mkdir()
        theirs = behind / f"{'b' * 40}.resume"
        theirs.write_bytes(b"x")
        (self.fleet / RESUME_DIR).symlink_to(behind, target_is_directory=True)
        prune_resume(self.fleet, self.held)
        self.assertTrue(theirs.is_file())

    def test_restored_params_keep_the_new_trackers_and_refuse_another_torrent(self):
        self._save()
        atp = lt.add_torrent_params()
        atp.ti, atp.save_path, atp.trackers = lt.torrent_info(self.data), "", ["http://new.invalid/announce"]
        self.assertEqual(resume.attach_resume(atp, self.fleet, self.ih).trackers, atp.trackers)
        other = lt.add_torrent_params()
        other.ti = lt.torrent_info(_make_torrent(Path(self.tmp.name) / "other", self.payload[::-1])[0])
        files = self.saved.read_bytes().partition(b"\n")[0]
        self.saved.write_bytes(files + b"\n" + lt.bencode(lt.write_resume_data(other)))
        self.assertIsNone(resume.attach_resume(atp, self.fleet, self.ih))

    def _stall(self, before=lambda: None):
        """A fetch whose bytes all arrive, and which then stalls; before() runs in between."""

        def stall(*args, **kwargs):
            yield from watch(*args, **kwargs)
            before()
            raise TimeoutError("stalled")

        watch = download.watch_download
        return mock.patch.object(download, "watch_download", stall)

    def _stall_without_bytes(self):
        def stall(*_args, **_kwargs):
            yield False
            raise TimeoutError("stalled")

        return mock.patch.object(download, "watch_download", stall)

    def _flip(self, path):
        """Another last byte, at another modification time."""
        before = path.stat().st_mtime_ns
        with path.open("r+b") as part:
            data = part.read()
            part.seek(-1, os.SEEK_END)
            part.write(bytes([data[-1] ^ 255]))
        os.utime(path, ns=(before, before + 1_000_000_000))

    def _torrent_of(self, files):
        """A v1 torrent without padding, so that files share pieces, in place of the usual one."""
        src = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "Name"
        src.mkdir()
        fs = lt.file_storage()
        for name, data in files.items():
            (src / name).write_bytes(data)
            fs.add_file(f"Name/{name}", len(data))
        ct = lt.create_torrent(fs, PIECE, flags=lt.create_torrent.v1_only)
        lt.set_piece_hashes(ct, str(src.parent))
        self.data = lt.bencode(ct.generate())
        self.ih = str(lt.torrent_info(self.data).info_hashes().v1)
        self.saved = self.fleet / RESUME_DIR / f"{self.ih}.resume"
        return src.parent

    def _record(self, files, before=lambda path: None):
        """(torrent, path of its one file), recorded as it is on disk after before(path)."""
        source = self._torrent_of(files)
        shutil.copytree(source / "Name", self.fleet / self.ih / "Name")
        path = self.fleet / self.ih / "Name" / next(iter(files))
        before(path)
        ti = lt.torrent_info(self.data)
        resume.expect(self.fleet, self.ih, ti)
        return ti, path

    def _fetch_with_a_part_file(self):
        """Fetch x.bin, whose last piece also has bytes of y.bin, which is not wanted: (its part file, a seed)."""
        self._new_session()
        size = PIECE + PIECE // 2
        source = self._torrent_of({"x.bin": os.urandom(size), "y.bin": os.urandom(size), "z.bin": os.urandom(PIECE)})
        self.held.entries = []
        alerts.start_pump(self.session, False)
        self.pump = True
        seed = self._seed_session(source)
        self._fetch({"x.bin": size}, seed)
        [part] = (self.fleet / self.ih).glob(".*.parts")
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.saved.unlink()
        return part, seed

    def _lose_the_part_file(self, change, fetching=None):
        part, seed = self._fetch_with_a_part_file()
        change(part)
        with fetching or contextlib.nullcontext():
            self._fetch({"z.bin": PIECE}, seed)
        self._wait_for(lambda: self.handles[self.ih].status().state in resume._COMPLETE)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)

    def _lose_before_the_stall(self, change):
        """A file arrives whole and changes while its fetch still runs; then the fetch stalls."""
        self._check()
        other = self.target.with_name("config.json")

        def lose():
            self._wait_for(lambda: other.exists() and other.read_bytes() == b"{}")
            change(other)

        with self._stall(lose):
            self._fetch({"config.json": 2}, self._seed_session())
        self._wait_for(lambda: self.handles[self.ih].status().state in resume._COMPLETE)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)
        self.assertFalse(self.saved.exists())

    def _fail_change_and_fetch_again(self, failure):
        """The first fetch fails after its bytes arrive, and the file changes before the next one."""
        self._check()
        other, seed = self.target.with_name("config.json"), self._seed_session()
        with failure:
            self._fetch({"config.json": 2}, seed)
        self._wait_for(lambda: other.exists() and other.read_bytes() == b"{}")
        other.write_bytes(b"[]")
        os.utime(other, ns=(0, 0))
        self._fetch({"config.json": 2}, seed)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)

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

    def _restart(self):
        """The states the held torrent goes through in a new session, up to the end of its check."""
        self._new_session()
        self.resume(self.data)
        self.checked()
        return {a.state for a in self.session.pop_alerts() if isinstance(a, lt.state_changed_alert)}

    def _run(self, change=None, stop=KeyboardInterrupt, first_plan=None):
        """A real run whose check ends while it waits for the next plan round. change happens after that, and the run
        goes through one more round before it stops. Without a change it stops at once."""
        self.session.apply_settings({"active_checking": 0})
        alerts.start_pump(self.session, False)
        self.pump = True
        waits = []

        def finish_check():
            self.assertIn(self.handles[self.ih].status().state, runner._CHECKING)
            self.session.apply_settings({"active_checking": 1})
            self.checked()

        def wait(_seconds):
            waits.append(1)
            if len(waits) == 1:
                finish_check()
                if change:
                    return change()
            if stop is KeyboardInterrupt:
                raise stop
            os.kill(os.getpid(), stop)

        def fetch(*_args):
            if first_plan:
                raise first_plan
            return plan.Plan(1 << 30, 0, (), ())

        self.held.save()
        args = SimpleNamespace(budget=1 << 30, stats_dir=None, unrecorded="keep", build=False)
        with (
            self.site(self.data),
            mock.patch.object(runner.heartbeat, "send"),
            mock.patch.object(runner.heartbeat, "start"),
            mock.patch.object(runner.plan, "fetch", fetch),
            mock.patch.object(runner, "time", SimpleNamespace(sleep=wait, time=time.time)),
            mock.patch.object(runner, "_say_seeding"),  # it sleeps in a thread of its own
            mock.patch.object(account, "start"),
            mock.patch.object(hash_trees, "watch"),
            mock.patch.object(runner, "_builder", self._keep_handles),
            self.assertRaises(KeyboardInterrupt),
        ):
            runner._run_locked(args, self.fleet)

    def _keep_handles(self, _args, _fleet_dir, _held, handles):
        self.handles = handles
        return contextlib.nullcontext()

    def _seed_session(self, folder=None):
        """A session that seeds what folder holds of the torrent."""
        seed, atp = self._session(), lt.add_torrent_params()
        atp.ti, atp.save_path = lt.torrent_info(self.data), str(folder or Path(self.tmp.name) / "src")
        seed.add_torrent(atp)
        return seed

    def _fetch(self, sizes, seed, until=None):
        """Run one fetch to its end, or close it once it yields until."""
        files = tuple(PlanFile(path, "", size, 1, 0) for path, size in sizes.items())
        job = SimpleNamespace(model=PlanModel("org/Name", self.ih, "test", files), files=files)
        done = threading.Event()

        def connect():
            while not done.wait(0.2):
                if handle := self.handles.get(self.ih):
                    handle.connect_peer(("127.0.0.1", seed.listen_port()))

        thread = threading.Thread(target=connect, daemon=True)
        thread.start()
        try:
            with self.site(self.data):
                client = runner.Session(self.fleet)
                client.handles = self.handles
                fetch = runner._fetch(job, self.held, client, lambda: 1)
                for state in fetch:
                    if until is not None and state is until:
                        fetch.close()
                    time.sleep(0.02)
        finally:
            done.set()
            thread.join()


class TorrentAfterOutageTests(_HeldTorrent):
    """A start while the site cannot be reached adds held torrents from their magnet. Before each plan, such a torrent
    is asked for again, so its files are checked and seed once the site answers."""

    def start_offline(self):
        self.resume(None, side_effect=download.api.Unreachable("down"))
        self.assertFalse(self.handles[self.ih].status().has_metadata)

    def before_plan(self, **torrent_file):
        with (
            mock.patch.object(hash_trees, "_get_session", return_value=self.session),
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=None),
            mock.patch("pirateface.fleet.download.api.torrent_file", **torrent_file) as asked,
        ):
            runner._add_missing_torrents(self.fleet, self.held, self.handles)
        return asked

    def test_held_torrent_gets_its_torrent_when_the_site_is_back(self):
        self.start_offline()
        handle = self.handles[self.ih]
        self.before_plan(return_value=self.data)
        self.assertIs(self.handles[self.ih], handle)  # the same handle: the account tracker and stats keep it
        h = self.checked()
        ti = h.torrent_file()
        progress = h.file_progress(lt.torrent_handle.piece_granularity)
        self.assertEqual(progress[_file_index(ti, "x.bin")], len(self.payload))
        self.assertEqual(h.file_priority(_file_index(ti, "config.json")), 0)  # nothing else is downloaded
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertFalse(self.held.entries[0].partial)

    def test_the_late_torrent_file_uses_and_renews_saved_resume_data(self):
        for start in ("checked", "from resume data"):
            with self.subTest(start):
                self.start_offline()
                self.before_plan(return_value=self.data)
                self.checked()
                states = {a.state for a in self.session.pop_alerts() if isinstance(a, lt.state_changed_alert)}
                self.assertEqual(lt.torrent_status.checking_files in states, start == "checked")
                alerts.start_pump(self.session, False)
                self.pump = True
                self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
                self._new_session()

    def test_a_file_list_from_a_peer_leaves_no_record_to_save_by(self):
        self.start_offline()
        with mock.patch.object(hash_trees, "add_metadata", return_value=False):
            self.before_plan(return_value=self.data)
        self.assertNotIn((self.fleet, self.ih), resume._expected)

    def test_site_still_down_leaves_the_magnet(self):
        self.start_offline()
        raw = self.handles[self.ih].raw
        self.before_plan(side_effect=download.api.Unreachable("down"))
        self.assertIs(self.handles[self.ih].raw, raw)  # not added again
        self.assertFalse(self.handles[self.ih].status().has_metadata)

    def test_torrent_with_its_file_list_is_not_asked_for(self):
        self.resume(self.data)
        self.checked()
        raw = self.handles[self.ih].raw
        self.before_plan(return_value=self.data).assert_not_called()
        self.assertIs(self.handles[self.ih].raw, raw)

    def test_unheld_torrent_is_left_alone(self):
        self.start_offline()
        self.held.entries = []
        self.before_plan(return_value=self.data).assert_not_called()

    def test_every_plan_asks(self):
        with mock.patch.object(runner, "_add_missing_torrents") as add:
            runner.Session(self.fleet).keep_seeding(self.held)
        add.assert_called_once_with(self.fleet, self.held, {})

    def test_metadata_that_arrived_first_keeps_the_handle(self):
        self.resume(self.data)
        self.checked()
        handle = self.handles[self.ih]
        raw = handle.raw
        with (
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=None),
            mock.patch("pirateface.fleet.download.api.torrent_file", return_value=self.data),
        ):
            atp = runner._held_params(self.fleet, self.ih, self.held.entries[0].repo_id)
        session = mock.Mock()
        with mock.patch.object(hash_trees, "_get_session", return_value=session):
            self.assertFalse(hash_trees.add_metadata(handle, atp))
        session.remove_torrent.assert_not_called()
        self.assertIs(handle.raw, raw)

    def run_loop(self, answers):
        fetched = mock.Mock(side_effect=answers)
        asked = []
        current = plan.Plan(10**9, 0, (), ())
        with (
            mock.patch.object(runner.plan, "fetch", fetched),
            mock.patch.object(
                runner, "_add_missing_torrents", side_effect=lambda *args: asked.append(fetched.call_count)
            ),
            mock.patch.object(runner.heartbeat, "send"),
            mock.patch.object(runner.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(_Stop),
        ):
            runner._loop(
                SimpleNamespace(budget=10**9),
                self.fleet,
                self.held,
                current,
                runner.Session(self.fleet),
                None,
                {},
                None,
                "n" * 32,
                None,
                None,
            )
        return asked

    def test_a_failed_plan_fetch_does_not_ask_for_torrents_again(self):
        answers = [plan.Unavailable("down"), _Stop()]
        self.assertEqual(self.run_loop(answers), [0])  # only before the first fetch, not on the retry

    def test_a_plan_fetch_asks_for_torrents_again(self):
        answers = [plan.Plan(10**9, 0, (), ()), _Stop()]
        self.assertEqual(self.run_loop(answers), [0, 1])

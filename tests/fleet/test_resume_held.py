"""#405: after a restart, held files are back in the session and checked; a failed check demotes the file.

A clean stop's resume data skips that check when the files still match. A same-length overwrite does not.
"""

import base64
import json
import os
import signal
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client import alerts
from pirateface.client.files import _file_index
from pirateface.fleet import plan, runner
from pirateface.fleet.resume import (
    _parse_record,
    _resume_cap,
    attach_resume,
    note_verified,
    prune_resume,
    save_resume,
)
from pirateface.fleet.store import RESUME_DIR, HeldFile, Store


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
                "alert_mask": int(lt.alert.category_t.all_categories),
            }
        )

    def resume(self, data):
        with (
            mock.patch.object(runner, "_get_session", return_value=self.session),
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=None),
            mock.patch("pirateface.fleet.download.api.torrent_file", return_value=data),
        ):
            t0 = time.monotonic()
            runner._resume_held(self.fleet, self.held, self.handles)
            return time.monotonic() - t0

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
        self._save_seeding()
        self._replace_session()
        self.resume(self.data)
        states = self._states(1.0)
        self.assertNotIn(lt.torrent_status.checking_files, states)
        self.assertTrue(states & {lt.torrent_status.seeding, lt.torrent_status.finished})
        h = self.handles[self.ih]
        ti = h.torrent_file()
        self.assertEqual(h.file_priority(_file_index(ti, "x.bin")), 4)
        self.assertEqual(h.file_priority(_file_index(ti, "config.json")), 0)
        self.assertFalse(self.held.entries[0].partial)

    def test_same_length_overwrite_is_rechecked_and_demoted(self):
        self._save_seeding()
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.write_bytes(b"\xff" + self.payload[1:])
        now = time.time_ns()
        os.utime(target, ns=(now, now + 1_000_000_000))
        self._replace_session()
        self.resume(self.data)
        states = self._states(2.0)
        self.assertIn(lt.torrent_status.checking_files, states)
        h = self.checked()
        self.assertEqual(h.file_priority(_file_index(h.torrent_file(), "x.bin")), 0)
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertTrue(self.held.entries[0].partial)

    def test_a_file_changed_after_verification_is_not_blessed(self):
        self.resume(self.data)
        self.checked()
        alerts.start_pump(self.session, False)
        self.pump = True
        self.assertEqual(note_verified(self.fleet, self.handles), 1)
        target = self.fleet / self.ih / "Name" / "x.bin"
        target.write_bytes(b"\xff" + self.payload[1:])
        now = time.time_ns()
        os.utime(target, ns=(now, now + 1_000_000_000))
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 0)
        self.assertFalse((self.fleet / RESUME_DIR / f"{self.ih}.resume").exists())

    def test_unreadable_resume_is_dropped_and_checked(self):
        path = self.fleet / RESUME_DIR / f"{self.ih}.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"not json")
        self.resume(self.data)
        self.assertFalse(path.exists())
        h = self.checked()
        progress = h.file_progress(lt.torrent_handle.piece_granularity)
        self.assertEqual(progress[_file_index(h.torrent_file(), "x.bin")], len(self.payload))
        runner._demote_unverified(self.fleet, self.held, self.handles)
        self.assertFalse(self.held.entries[0].partial)

    def test_evicting_the_last_file_drops_resume_data(self):
        path = self.fleet / RESUME_DIR / f"{self.ih}.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"{}")
        with mock.patch.object(runner, "_get_session", return_value=self.session):
            runner._evict(self.held.entries[0], self.fleet, self.held, self.handles)
        self.assertFalse(path.exists())
        self.assertFalse((self.fleet / RESUME_DIR).exists())

    def test_legacy_base64_resume_skips_the_full_check(self):
        self._save_seeding()
        binary = self.fleet / RESUME_DIR / f"{self.ih}.resume"
        blob, files = _parse_record(binary.read_bytes())
        legacy = self.fleet / RESUME_DIR / f"{self.ih}.json"
        legacy.write_text(json.dumps({"files": files, "resume": base64.b64encode(blob).decode("ascii")}))
        binary.unlink()
        self._replace_session()
        self.resume(self.data)
        states = self._states(1.0)
        self.assertNotIn(lt.torrent_status.checking_files, states)
        self.assertTrue(states & {lt.torrent_status.seeding, lt.torrent_status.finished})

    def test_oversized_resume_is_left_and_checked(self):
        path = self.fleet / RESUME_DIR / f"{self.ih}.resume"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\x00" * (_resume_cap(0) + 1024 * 1024 + 1))
        self.resume(self.data)
        self.assertTrue(path.is_file())
        self.assertIn(lt.torrent_status.checking_files, self._states(2.0))

    def test_startup_prune_drops_resume_for_torrents_not_held(self):
        stale = self.fleet / RESUME_DIR / f"{'b' * 40}.resume"
        kept = self.fleet / RESUME_DIR / f"{self.ih}.json"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"PFR1")
        kept.write_bytes(b"{}")
        self.assertEqual(prune_resume(self.fleet, self.held), 1)
        self.assertFalse(stale.exists())
        self.assertTrue(kept.is_file())

    def test_attach_starts_from_the_resume_data(self):
        self._save_seeding()
        blob, _files = _parse_record((self.fleet / RESUME_DIR / f"{self.ih}.resume").read_bytes())
        parsed = lt.read_resume_data(blob)
        atp = lt.add_torrent_params()
        atp.ti = lt.torrent_info(self.data)
        atp.save_path = "save-path"
        atp.flags = lt.torrent_flags.default_dont_download
        atp.trackers = ["http://tracker.example/announce"]
        with mock.patch("pirateface.fleet.resume.lt.read_resume_data", return_value=parsed):
            resumed = attach_resume(atp, self.fleet, self.ih, self.held.entries)
        self.assertIs(resumed, parsed)
        self.assertEqual(resumed.save_path, "save-path")
        self.assertEqual(int(resumed.flags), int(atp.flags))
        self.assertEqual(list(resumed.trackers), ["http://tracker.example/announce"])
        self.assertEqual(bytes(resumed.have_pieces), bytes(parsed.have_pieces))
        self.assertEqual(list(resumed.file_priorities), list(parsed.file_priorities))
        for name in ("merkle_trees", "merkle_tree", "verified_pieces", "unfinished_pieces"):
            if hasattr(parsed, name):
                self.assertEqual(getattr(resumed, name), getattr(parsed, name))

    def test_save_flushes_the_disk_cache(self):
        self.resume(self.data)
        self.checked()
        alerts.start_pump(self.session, False)
        self.pump = True
        self.assertEqual(note_verified(self.fleet, self.handles), 1)
        flags = int(lt.save_resume_flags_t.flush_disk_cache)
        with mock.patch("pirateface.fleet.resume.alerts.resume_data", return_value=b"ok") as called:
            self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.assertEqual(int(called.call_args.kwargs["flags"]), flags)

    def test_cap_is_at_least_8_mib_and_one_percent(self):
        floor = 8 * 1024 * 1024
        self.assertEqual(_resume_cap(0), floor)
        self.assertEqual(_resume_cap(4 * 1024**3), (4 * 1024**3) // 100)

    def _save_seeding(self):
        self.resume(self.data)
        h = self.checked()
        ti = h.torrent_file()
        wanted = [0] * ti.num_files()
        wanted[_file_index(ti, "x.bin")] = 4
        h.prioritize_files(wanted)
        self.checked()
        alerts.start_pump(self.session, False)
        self.pump = True
        self.assertEqual(note_verified(self.fleet, self.handles), 1)
        self.assertEqual(save_resume(self.fleet, self.held, self.handles), 1)
        self.assertTrue((self.fleet / RESUME_DIR / f"{self.ih}.resume").is_file())

    def _replace_session(self):
        if self.pump:
            alerts.stop_pump()
            self.pump = False
        for h in list(self.handles.values()):
            with mock.patch.object(runner, "_get_session", return_value=self.session):
                self.session.remove_torrent(h)
        self.handles.clear()
        del self.session
        self.session = self._session()

    def _states(self, seconds):
        h = self.handles[self.ih]
        states = set()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            states.add(h.status().state)
            time.sleep(0.01)
        return states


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

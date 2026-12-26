"""#405: after a restart, held files are back in the session and checked; a failed check demotes the file."""

import contextlib
import io
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface.client.files import _file_index
from pirateface.fleet import download, hash_trees, plan, runner
from pirateface.fleet.store import HeldFile, Store
from tests.fleet.local_site import listening_session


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
        self.session = listening_session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            }
        )

    def tearDown(self):
        for h in self.handles.values():
            self.session.remove_torrent(h.raw)
        del self.session
        self.tmp.cleanup()

    def resume(self, data, **torrent_file):
        with (
            mock.patch.object(hash_trees, "_get_session", return_value=self.session),
            mock.patch("pirateface.fleet.download.api.TRACKERS", ()),
            mock.patch("pirateface.fleet.download.api.download", return_value=None),
            mock.patch("pirateface.fleet.download.api.torrent_file", **(torrent_file or {"return_value": data})),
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
                types.SimpleNamespace(budget=10**9),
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

"""#429 with #502: a restart does not read again what a per-file torrent has checked, with real libtorrent sessions.

What a mistake here costs: a node reads every shared file twice at every start, hundreds of gigabytes on a large one, or
it offers downloaders a file that changed on disk."""

import contextlib
import dataclasses
import json
import os
import signal
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface.client import alerts
from pirateface.client.api import transport as api_transport
from pirateface.fleet import hash_trees, per_file, resume, runner
from pirateface.fleet.resume import prune_resume, save_resume
from pirateface.fleet.store import RESUME_DIR, HeldFile, Store, file_path, unrecorded
from tests.fleet.local_site import LocalSite, listening_session
from tests.fleet.test_stop_and_restart import Case

SEEDING = {lt.torrent_status.seeding, lt.torrent_status.finished}
PAYLOAD = os.urandom((2 << 20) + 5)


def _torrent_of(path, flags=0, layers=True):
    """The .torrent of a file or folder; layers False: without piece layers, as the site's per-file ones are."""
    with warnings.catch_warnings(action="ignore", category=DeprecationWarning):
        fs = lt.file_storage()
        lt.add_files(fs, str(path))
        torrent = lt.create_torrent(fs, 64 * 1024, flags)
    lt.set_piece_hashes(torrent, str(path.parent))
    data = lt.bdecode(lt.bencode(torrent.generate()))
    if not layers:
        del data[b"piece layers"]
    return lt.bencode(data)


def _per_file_torrent(folder, payload):
    """(.torrent, pieces root) as the site makes them: v2 only, and under a name of its own."""
    folder.mkdir()
    (folder / "site-name.bin").write_bytes(payload)
    data = _torrent_of(folder / "site-name.bin", lt.create_torrent.v2_only, layers=False)
    return data, str(lt.torrent_info(data).files().root(0))


def _settings(**more):
    category = lt.alert.category_t
    return {
        "listen_interfaces": "127.0.0.1:0",
        "enable_dht": False,
        "enable_lsd": False,
        "enable_upnp": False,
        "enable_natpmp": False,
        "enable_outgoing_utp": False,
        "allow_multiple_connections_per_ip": True,
        "min_reconnect_time": 0,
        "max_failcount": 1000,
        "alert_mask": category.status_notification | category.storage_notification,
        **more,
    }


def _download(data, port, folder):
    """The file as a fresh downloader gets it from the peer at this port, or None after 20 s."""
    session, atp = listening_session(_settings()), lt.add_torrent_params()
    atp.ti, atp.save_path = lt.torrent_info(data), str(folder)
    handle = session.add_torrent(atp)
    deadline = time.monotonic() + 20
    while not handle.status().is_seeding:
        if time.monotonic() > deadline:
            return None
        handle.connect_peer(("127.0.0.1", port))
        time.sleep(0.1)
    alert = 0
    handle.flush_cache()
    while not alert and time.monotonic() < deadline:
        session.wait_for_alert(200)
        alert = sum(isinstance(a, lt.cache_flushed_alert) for a in session.pop_alerts())
    session.remove_torrent(handle)
    return (Path(folder) / "site-name.bin").read_bytes()


class PerFileResumeTests(unittest.TestCase):
    """A held file of a model, at sub/x.bin, that another upload has too."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.fleet = self.root / "fleet"
        self.data, self.file_root = _per_file_torrent(self.root / "site", PAYLOAD)
        self.held = Store(self.fleet)
        self.models = {}
        self.entry = self._hold("Name")
        self.path = file_path(self.fleet, self.entry)
        self.key = self.entry.infohash, self.entry.path
        self.saved = self.fleet / RESUME_DIR / f"{self.file_root}.file.resume"
        listed = {"siblings": [{"infohash": "d" * 40}], "torrent": "/x.torrent"}
        for patch in (
            mock.patch.object(per_file.api, "file_root", return_value=listed),
            mock.patch.object(per_file.api, "download", return_value=self.data),
            mock.patch.object(api_transport, "_down_until", 0.0),
            mock.patch.object(per_file, "_get_session", side_effect=lambda: self.session),
            mock.patch.object(hash_trees, "_get_session", side_effect=lambda: self.session),
            mock.patch.dict(per_file._not_shared, clear=True),
        ):
            self.enterContext(patch)
        self.session = None
        self.addCleanup(self._stop)
        self._start()

    def _hold(self, name):
        """A model of this name that has the file, held whole."""
        folder = self.root / "models" / name
        (folder / "sub").mkdir(parents=True)
        (folder / "sub" / "x.bin").write_bytes(PAYLOAD)
        (folder / "config.json").write_bytes(b"{}")
        data = _torrent_of(folder)
        infohash = str(lt.torrent_info(data).info_hashes().v1)
        entry = HeldFile("sub/x.bin", self.file_root, infohash, f"org/{name}", name, len(PAYLOAD))
        path = file_path(self.fleet, entry)
        path.parent.mkdir(parents=True)
        path.write_bytes(PAYLOAD)
        self.held.entries.append(entry)
        self.models[infohash] = data
        return entry

    def _start(self):
        """A new session with the held models checked, as after a start of pf."""
        self._stop()
        self.session = listening_session(_settings())
        alerts.start_pump(self.session, False)
        self.client = runner.Session(self.fleet)
        for infohash, data in self.models.items():
            atp = lt.add_torrent_params()
            atp.ti, atp.save_path = lt.torrent_info(data), str(self.fleet / infohash)
            atp.flags |= lt.torrent_flags.default_dont_download
            atp, _ = resume.prepare(atp, self.fleet, infohash)
            self.client.handles[infohash] = hash_trees.add(atp)
        for handle in self.client.handles.values():
            self._wait_checked(handle)

    def _stop(self):
        if self.session is not None:
            alerts.stop_pump()
            self.client = self.session = None

    def _wait_checked(self, handle):
        deadline = time.monotonic() + 30
        while handle.status().state in runner._CHECKING:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def _join(self, key=None):
        """The per-file torrent's handle, and whether libtorrent had to check the file. Checks wait until it was
        looked at, so that none passes unseen."""
        self.session.apply_settings({"active_checking": 0})
        self.client.seed_files(self.held)
        self.assertEqual(list(self.client.file_handles), [key or self.key])
        handle = self.client.file_handles[key or self.key]
        deadline = time.monotonic() + 30
        while (state := handle.status().state) == lt.torrent_status.checking_resume_data:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.session.apply_settings({"active_checking": 1})
        self._wait_checked(handle)
        return handle, state == lt.torrent_status.checking_files

    def _save(self):
        with contextlib.redirect_stdout(None):
            return save_resume(self.fleet, self.held, self.client.handles, self.client.file_handles)

    def _join_and_save(self):
        handle, checked = self._join()
        self.assertTrue(checked)
        self.assertIn(handle.status().state, SEEDING)
        self.assertEqual(self._save(), 2)  # the model's and the per-file torrent's
        self.assertTrue(self.saved.is_file())

    def _renamed(self, blob):
        """The file names a torrent really uses: torrent_file() shows those of its .torrent."""
        return {i: Path(name).as_posix() for i, name in lt.read_resume_data(blob).renamed_files.items()}

    def _change(self):
        """One other byte, at the same size and a later time."""
        before = self.path.stat().st_mtime_ns
        with self.path.open("r+b") as file:
            file.write(bytes([PAYLOAD[0] ^ 1]))
        os.utime(self.path, ns=(before + 10**9, before + 10**9))

    def test_the_site_torrent_has_no_piece_layers(self):
        self.assertNotIn(b"piece layers", lt.bdecode(self.data))
        self.assertGreater(lt.torrent_info(self.data).num_pieces(), 1)

    def test_a_restart_skips_the_check_and_still_seeds_the_file(self):
        self._join_and_save()
        self._start()
        handle, checked = self._join()
        self.assertFalse(checked)
        self.assertIn(handle.status().state, SEEDING)
        self.assertTrue(handle.flags() & lt.torrent_flags.upload_mode)
        self.assertEqual(Path(handle.status().save_path), self.path.parents[1])
        self.assertEqual(self._renamed(alerts.resume_data(handle)), {0: "sub/x.bin"})
        got = _download(self.data, self.session.listen_port(), self.root / "got")
        self.assertEqual(got, PAYLOAD)
        self.assertFalse((self.path.parents[1] / "site-name.bin").exists())
        self.assertEqual(self._save(), 2)  # and the start after that skips it too

    def test_a_changed_file_is_checked_again(self):
        self._join_and_save()
        self._start()
        self._change()  # after the model's own check, which would keep the file out of its per-file swarm
        handle, checked = self._join()
        self.assertTrue(checked)
        self.assertNotIn(handle.status().state, SEEDING)
        self.assertEqual(handle.status().num_pieces, 0)

    def test_a_change_after_the_check_is_not_saved(self):
        self._join()
        self._change()
        self.assertEqual(self._save(), 0)
        self.assertFalse(self.saved.exists())

    def test_a_check_that_did_not_end_is_not_saved(self):
        self.session.apply_settings({"active_checking": 0})
        self.client.seed_files(self.held)
        self.assertEqual(self._save(), 1)
        self.assertFalse(self.saved.exists())

    def test_damaged_resume_data_is_not_used(self):
        self._join_and_save()
        self.saved.write_bytes(self.saved.read_bytes()[:-100])
        self._start()
        handle, checked = self._join()
        self.assertTrue(checked)
        self.assertIn(handle.status().state, SEEDING)

    def test_another_copy_of_the_file_is_checked(self):
        """Resume data is per pieces root; after an eviction another model's copy may take the torrent over."""
        self._join_and_save()
        other = self._hold("Other")
        self._start()
        self.held.entries.remove(self.entry)
        stat = self.path.stat()
        os.utime(file_path(self.fleet, other), ns=(stat.st_atime_ns, stat.st_mtime_ns))
        _handle, checked = self._join((other.infohash, other.path))
        self.assertTrue(checked)

    def test_a_model_of_one_file_in_a_folder_is_seeded_too(self):
        folder = self.root / "models" / "One"
        folder.mkdir()
        (folder / "x.bin").write_bytes(PAYLOAD)
        data = _torrent_of(folder)
        self.assertEqual(lt.torrent_info(data).num_files(), 1)
        infohash = str(lt.torrent_info(data).info_hashes().v1)
        entry = HeldFile("x.bin", self.file_root, infohash, "org/One", "One", len(PAYLOAD))
        file_path(self.fleet, entry).parent.mkdir(parents=True)
        file_path(self.fleet, entry).write_bytes(PAYLOAD)
        self.held.entries, self.models = [entry], {infohash: data}
        self._start()
        handle, _ = self._join((infohash, "x.bin"))
        self.assertIn(handle.status().state, SEEDING)

    def test_eviction_ends_the_torrent_then_deletes_the_file_and_its_resume_data(self):
        self._join_and_save()
        handle, seen = self.client.file_handles[self.key], []
        delete = self.client.delete
        raw = handle.raw

        def look(path):
            seen.append((path, path.exists(), raw in self.session.get_torrents()))
            delete(path)

        prune_resume(self.fleet, self.held)
        self.assertTrue(self.saved.is_file())  # still held
        with mock.patch.object(self.client, "delete", look), contextlib.redirect_stdout(None):
            runner._evict(self.entry, self.fleet, self.held, self.client)
        self.assertEqual(seen, [(self.path, True, False)])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.client.file_handles, {})
        self.assertNotIn((self.fleet, self.key), resume._expected)
        prune_resume(self.fleet, self.held)
        self.assertEqual(list((self.fleet / RESUME_DIR).iterdir()), [])

    def test_prune_keeps_the_root_while_any_whole_copy_is_held(self):
        self._join_and_save()
        other = dataclasses.replace(self.entry, infohash="e" * 40)
        self.held.entries = [other]
        prune_resume(self.fleet, self.held)
        self.assertTrue(self.saved.is_file())
        self.held.entries = [dataclasses.replace(other, partial=True)]
        prune_resume(self.fleet, self.held)
        self.assertFalse(self.saved.exists())

    def test_resume_data_is_never_offered_for_deletion(self):
        self._join_and_save()
        self.assertEqual(unrecorded(self.fleet, self.held.entries), [])

    def test_a_torrent_the_session_already_has_is_not_taken_over(self):
        atp = lt.add_torrent_params()
        atp.ti, atp.save_path = lt.torrent_info(self.data), str(self.root / "site")
        mine = self.session.add_torrent(atp)
        with contextlib.redirect_stdout(None):
            self.client.seed_files(self.held)
        self.assertEqual(self.client.file_handles, {})
        self.assertTrue(mine.is_valid())
        self.assertNotIn((self.fleet, self.key), resume._expected)


@unittest.skipUnless(os.name == "posix", "SIGTERM ends the process on Windows")
class RestartTests(Case):
    def test_pf_seed_saves_on_sigterm_and_trusts_it_at_the_next_start(self):
        site = LocalSite(self, {"org/model": {"sub/x.bin": PAYLOAD, "config.json": b"{}"}})
        data, root = _per_file_torrent(site.root / "site", PAYLOAD)
        listed = {"siblings": [{"infohash": "d" * 40}], "torrent": f"/api/files/{root}.torrent"}
        site.torrents |= {f"/api/files/{root}": json.dumps(listed).encode(), f"/api/files/{root}.torrent": data}
        site.models[0]["files"][0]["file_root"] = root
        saved = site.fleet / RESUME_DIR / f"{root}.file.resume"
        tell = (
            "from pirateface.fleet import per_file; real = per_file.prepare\n"
            "def prepare(*args):\n"
            "    atp, resumed = real(*args)\n"
            "    print('per-file torrent resumed:', resumed, flush=True)\n"
            "    return atp, resumed\n"
            "per_file.prepare = prepare"
        )
        for number, resumed in enumerate((False, True)):
            site.port = None
            pf = self.start(site, tracker=True, poll=1, setup=tell)
            self.read_until(pf, f"per-file torrent resumed: {resumed}")
            self.wait_for(lambda: site.port)
            self.assertEqual(_download(data, site.port, site.root / f"got-{number}"), PAYLOAD)
            site.released.set()  # let the tracker answer the goodbye
            pf.send_signal(signal.SIGTERM)
            out = pf.stdout.read().decode()
            self.assertEqual(pf.wait(timeout=30), -signal.SIGTERM, out)
            self.assertIn("saved resume data for 2 of 2 held torrents", out)
            self.assertTrue(saved.is_file())


if __name__ == "__main__":
    unittest.main()

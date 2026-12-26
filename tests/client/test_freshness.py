"""The stale-torrent warning: a .torrent compared with the listing's current files. No network."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface import ui
from pirateface.client import api, freshness, torrent
from pirateface.client.torrent import handle, meta, state
from tests.fleet.local_site import listening_session

OLD = "a" * 40
NEW = "b" * 40
INFOHASH = "c" * 40
LISTED = {
    ".gitattributes": (10, None),
    "config.json": (2767, None),
    "generation_config.json": (55, None),
    "model.safetensors": (1000, "1" * 64),
}
CURRENT = {"config.json": 2767, "generation_config.json": 55, "model.safetensors": 1000}


def entry(revision=NEW, sha256="1" * 64, quants=1):
    return {
        "revision": revision,
        "infohash": INFOHASH,
        "files": [{"path": "model.safetensors", "sha256": sha256}],
        "quants": [{}] * quants,
    }


class StaleWarning(unittest.TestCase):
    def warned(self, torrent_files, listing_entry, current=(NEW, LISTED, None)):
        ui._announced.clear()
        with (
            mock.patch.object(api, "current_files", return_value=current),
            mock.patch.object(ui, "notes") as notes,
        ):
            freshness.warn_if_stale("org/model", torrent_files, INFOHASH, listing_entry)
        return "\n".join(text for (rows,), _ in notes.call_args_list for _, text in rows)

    def test_a_torrent_that_matches_the_listing_says_nothing(self):
        self.assertEqual(self.warned(CURRENT, entry()), "")

    def test_a_missing_listed_file_is_named(self):
        files = {p: n for p, n in CURRENT.items() if p != "generation_config.json"}
        out = self.warned(files, entry(OLD))
        self.assertIn(f"listed revision {NEW[:12]} (Pirate Face records the torrent at {OLD[:12]})", out)
        self.assertIn("generation_config.json  not in the torrent", out)
        self.assertNotIn(".gitattributes", out)  # never packed

    def test_a_differing_size_is_named(self):
        out = self.warned(CURRENT | {"config.json": 2679}, entry(OLD))
        self.assertIn("config.json  2,679 B in the torrent, 2,767 B listed", out)

    def test_a_file_replaced_at_the_same_size_shows_in_the_sha256(self):
        out = self.warned(CURRENT, entry(OLD, sha256="2" * 64))
        self.assertIn("model.safetensors  same size, different sha256", out)

    def test_the_manifest_of_another_torrent_is_not_used(self):
        self.assertEqual(self.warned(CURRENT, entry(sha256="2" * 64) | {"infohash": "d" * 40}), "")

    def test_a_quant_torrent_is_not_stale_for_leaving_files_out(self):
        self.assertEqual(self.warned({"model.safetensors": 1000}, entry(OLD, quants=3)), "")

    def test_a_partial_torrent_at_the_listed_revision_is_not_stale(self):
        self.assertEqual(self.warned({"model.safetensors": 1000}, entry(NEW)), "")

    def test_a_long_list_is_cut_short(self):
        listed = {f"f{i:02}": (1, None) for i in range(freshness.SHOWN + 3)}
        self.assertIn("and 3 more", self.warned({}, entry(OLD), (NEW, listed, None)))

    def test_nothing_to_compare_with_says_nothing(self):
        self.assertEqual(self.warned(CURRENT, entry(OLD), None), "")

    def test_a_newer_hugging_face_commit_is_named(self):
        out = self.warned(CURRENT, entry(OLD), (OLD, LISTED, NEW))
        self.assertEqual(
            out,
            f"org/model  the torrent holds revision {OLD[:12]}, and Hugging Face has a newer one, {NEW[:12]}",
        )

    def test_an_absent_hugging_face_commit_keeps_the_old_warning(self):
        out = self.warned(CURRENT, entry(OLD), (NEW, LISTED, None))
        self.assertEqual(out, "")
        files = {p: n for p, n in CURRENT.items() if p != "generation_config.json"}
        out = self.warned(files, entry(OLD), (NEW, LISTED, None))
        self.assertIn(f"listed revision {NEW[:12]} (Pirate Face records the torrent at {OLD[:12]})", out)

    def test_a_hugging_face_commit_equal_to_the_torrent_says_nothing(self):
        self.assertEqual(self.warned(CURRENT, entry(OLD), (OLD, LISTED, OLD)), "")

    def test_a_hugging_face_commit_equal_to_the_listed_revision_says_nothing(self):
        self.assertEqual(self.warned(CURRENT, entry(NEW), (NEW, LISTED, NEW)), "")

    def test_a_malformed_hugging_face_commit_keeps_the_old_warning(self):
        for head in ("", "   ", 123, True, ["b" * 40], {"revision": NEW}):
            with self.subTest(head=head):
                self.assertEqual(self.warned(CURRENT, entry(OLD), (OLD, LISTED, head)), "")
                out = self.warned(CURRENT | {"config.json": 2679}, entry(OLD), (OLD, LISTED, head))
                self.assertIn(f"listed revision {OLD[:12]}", out)
                self.assertIn("config.json  2,679 B in the torrent, 2,767 B listed", out)

    def test_one_warning_when_the_torrent_differs_and_hugging_face_is_newer(self):
        out = self.warned(CURRENT | {"config.json": 2679}, entry(OLD), (OLD, LISTED, NEW))
        self.assertIn(f"the torrent holds revision {OLD[:12]}, and Hugging Face has a newer one, {NEW[:12]}", out)
        self.assertIn("config.json  2,679 B in the torrent, 2,767 B listed", out)
        self.assertEqual(out.count("the torrent holds revision"), 1)
        self.assertNotIn("differs from listed revision", out)

    def test_site_text_is_shown_as_one_printable_line(self):
        head = "b" * 5 + "\n" + "b" * 34
        out = self.warned(CURRENT, entry(OLD), (OLD, LISTED, head))
        self.assertIn(f"and Hugging Face has a newer one, {head[:12]!r}", out)
        self.assertNotIn("\n", out.split("and Hugging Face has a newer one, ", 1)[1])


class CurrentFiles(unittest.TestCase):
    def answer(self, body):
        with mock.patch("pirateface.client.api.endpoints._get_json", return_value=body):
            return api.current_files("org/model")

    def test_reads_the_revision_and_files(self):
        row = {"revision": NEW, "snapshot": {"files": [{"path": "config.json", "size": 2767, "sha256": None}]}}
        self.assertEqual(self.answer({"modelRow": row}), (NEW, {"config.json": (2767, None)}, None))

    def test_reads_the_hugging_face_commit(self):
        row = {
            "revision": OLD,
            "hfHeadRevision": NEW,
            "snapshot": {"files": [{"path": "config.json", "size": 2767, "sha256": None}]},
        }
        self.assertEqual(self.answer({"modelRow": row}), (OLD, {"config.json": (2767, None)}, NEW))

    def test_a_malformed_hugging_face_commit_is_ignored(self):
        for head in ("", "   ", 123, True, ["b" * 40], {"revision": NEW}):
            with self.subTest(head=head):
                row = {
                    "revision": OLD,
                    "hfHeadRevision": head,
                    "snapshot": {"files": [{"path": "config.json", "size": 2767, "sha256": None}]},
                }
                self.assertEqual(self.answer({"modelRow": row}), (OLD, {"config.json": (2767, None)}, None))

    def test_an_answer_of_another_shape_is_none(self):
        for body in (None, [], {}, {"modelRow": None}, {"modelRow": {"snapshot": {"files": [1]}}}):
            with self.subTest(body=body):
                self.assertIsNone(self.answer(body))


class OneWrite(unittest.TestCase):
    def test_a_block_is_written_at_once(self):
        # tqdm.write locks per call: lines written one by one can have another thread's line between them.
        with mock.patch.object(ui, "_emit") as emitted, mock.patch.object(ui, "ansi", return_value=False):
            ui.notes([("stale", "org/model  the torrent differs"), ("", "config.json  not in the torrent")])
        emitted.assert_called_once()
        self.assertEqual(
            emitted.call_args.args[0], "stale   org/model  the torrent differs\n        config.json  not in the torrent"
        )


def _old_torrent(root):
    """A real torrent of the listing at OLD: CURRENT's files without generation_config.json."""
    src = root / "src" / "model"
    src.mkdir(parents=True)
    for path, size in CURRENT.items():
        if path != "generation_config.json":
            (src / path).write_bytes(bytes(size))
    fs = lt.file_storage()
    lt.add_files(fs, str(src))
    ct = lt.create_torrent(fs)
    lt.set_piece_hashes(ct, str(src.parent))
    return lt.bencode(ct.generate())


class InTheBackground(unittest.TestCase):
    """_handle starts the check and returns: a repo's first download doesn't wait for /api/models. A real torrent
    in a local session; the site is mocked, and its answer comes when the test says so."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        data = _old_torrent(Path(tmp.name))
        ti = lt.torrent_info(data)
        v1 = str(ti.info_hashes().v1)
        cache = Path(tmp.name) / "cache"
        self.cache = cache
        self.v1 = v1
        (cache / "torrents").mkdir(parents=True)
        (cache / "torrents" / f"{v1}.torrent").write_bytes(data)  # the .torrent the site would send

        def cleanup_staging():
            try:
                from pirateface.client.torrent import staging
            except ImportError:
                return
            staging.cleanup(cache)

        self.addCleanup(cleanup_staging)
        found = api.SiteAnswer(api.Status.FOUND, entry(OLD) | {"magnet": lt.make_magnet_uri(ti), "infohash": v1})
        self.session = listening_session(
            {
                "listen_interfaces": "127.0.0.1:0",
                "enable_dht": False,
                "enable_lsd": False,
                "enable_upnp": False,
                "enable_natpmp": False,
            }
        )
        ui._announced.clear()  # every test builds the same torrent: its warning is new each time
        for patch in (
            mock.patch.object(api, "lookup", return_value=found),  # the magnet's lookup
            mock.patch.object(api, "lookup_soft", return_value=found),  # the same answer, memoized
            mock.patch.object(meta, "CACHE_DIR", cache),
            mock.patch.object(handle, "_get_session", return_value=self.session),
            mock.patch.object(ui, "banner"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self):
        with state._lock:
            h = state._handles.pop("org/model", None)
        if h is not None:
            self.session.remove_torrent(h)
        del self.session

    def test_the_download_does_not_wait_for_the_site(self):
        go, answered = threading.Event(), threading.Event()

        def slow(_repo_id):
            go.wait(10)
            answered.set()
            return NEW, LISTED, None

        with mock.patch.object(api, "current_files", side_effect=slow), mock.patch.object(ui, "notes") as notes:
            files = torrent.swarm_files("org/model")  # _handle, under the repo's _setup_lock, as a download is
            self.assertFalse(answered.is_set(), "_handle waited for /api/models")
            notes.assert_not_called()
            go.set()
            freshness._wait_for_checks(10)
        self.assertEqual(sorted(files), [("config.json", 2767), ("model.safetensors", 1000)])

    def test_the_warning_prints_once_the_site_answers(self):
        go = threading.Event()

        def slow(_repo_id):
            go.wait(10)
            return NEW, LISTED, None

        with mock.patch.object(api, "current_files", side_effect=slow), mock.patch.object(ui, "notes") as notes:
            torrent.swarm_files("org/model")
            go.set()
            freshness._wait_for_checks(10)  # as at exit: a download shorter than the check still shows it
        notes.assert_called_once()
        (rows,) = notes.call_args.args
        self.assertEqual(rows[0][0], "stale")
        self.assertIn(f"listed revision {NEW[:12]} (Pirate Face records the torrent at {OLD[:12]})", rows[0][1])
        self.assertIn(("", "generation_config.json  not in the torrent"), rows)

    def test_handle_stages_downloads_under_process_dir(self):
        with (
            mock.patch.object(api, "current_files", return_value=None),
            mock.patch.object(ui, "notes") as notes,
        ):
            torrent.swarm_files("org/model")
            freshness._wait_for_checks(10)
        notes.assert_not_called()
        with state._lock:
            h = state._handles["org/model"]
        save_path = Path(h.status().save_path)
        self.assertEqual(save_path.name, self.v1)
        self.assertEqual(save_path.parent.parent, self.cache.resolve() / "downloads")
        self.assertRegex(save_path.parent.name, r"^stage-[0-9a-f]{32}$", f"staged under {save_path}")

    def test_a_check_that_raises_prints_nothing(self):
        with (
            mock.patch.object(api, "current_files", side_effect=RuntimeError("an answer nobody expected")),
            mock.patch.object(ui, "notes") as notes,
            mock.patch.object(threading, "excepthook") as excepthook,
        ):
            files = torrent.swarm_files("org/model")
            freshness._wait_for_checks(10)
        self.assertEqual(len(files), 2)
        notes.assert_not_called()
        excepthook.assert_not_called()  # no "Exception in thread" traceback either


if __name__ == "__main__":
    unittest.main()

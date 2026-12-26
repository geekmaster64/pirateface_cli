"""Files in the Smart Seeding directory that the manifest does not list count against the budget, and the
operator chooses at startup whether they are deleted or kept for repair; no answer keeps them."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pirateface.fleet import apply, runner
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import (
    MANIFEST,
    RESUME_DIR,
    HeldFile,
    Store,
    allocated_bytes,
    occupied_bytes,
    remove_unrecorded,
    torrent_dir,
    unrecorded,
)

A, B, C = "a" * 40, "b" * 40, "c" * 40
BLOCK = 4096


def _write(path, blocks, sparse_blocks=None):
    """`blocks` written blocks; with sparse_blocks, the file is extended sparse to that length, as libtorrent does."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.write(b"\1" * blocks * BLOCK)
        if sparse_blocks:
            f.truncate(sparse_blocks * BLOCK)


def _held(infohash=A, name="held", path="held.bin", size=10 * BLOCK):
    return HeldFile(
        path=path, file_root="root", infohash=infohash, repo_id="org/held", torrent_name=name, size_bytes=size
    )


def _store(fleet, *entries):
    (fleet / MANIFEST).write_text(json.dumps({"entries": [e.__dict__ for e in entries]}))
    held = Store(fleet)
    held.load()
    return held


def _disk(fleet):
    return sum(allocated_bytes(p) for p in fleet.rglob("*") if p.is_file() and p.name != MANIFEST)


def _plan_for(size):
    model = PlanModel("org/New", C, "", (PlanFile("new.bin", "new", size, 0, 0),))
    return Plan(0, size, (model,), ())


class UnrecordedFilesCountTests(unittest.TestCase):
    """The budget sees every byte in the Smart Seeding directory, not only the manifest's files."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fleet = Path(self.tmp.name)
        _write(torrent_dir(self.fleet, A) / "held" / "held.bin", 10)

    def tearDown(self):
        self.tmp.cleanup()

    def _assert_counted_and_refused(self, held):
        self.assertEqual(occupied_bytes(self.fleet, held.entries), _disk(self.fleet))
        budget = 30 * BLOCK  # held 10 + unrecorded 12 = 22 used; a 14-block fetch fits only if 12 are ignored
        decision = apply.decide(_plan_for(14 * BLOCK), held.entries, budget, self.fleet)
        self.assertEqual(decision.jobs, [])
        self.assertEqual(len(decision.skipped), 1)

    def test_old_layout_leftover_is_counted(self):
        _write(self.fleet / "OldModel" / "big.safetensors", 12, sparse_blocks=50)
        held = _store(self.fleet, _held())
        self._assert_counted_and_refused(held)

    def test_unrecorded_file_in_infohash_folder_is_counted(self):
        _write(torrent_dir(self.fleet, B) / "Dropped" / "big.safetensors", 12, sparse_blocks=50)
        held = _store(self.fleet, _held())
        self._assert_counted_and_refused(held)

    def test_held_partial_is_counted_once(self):
        _write(torrent_dir(self.fleet, A) / "held" / "part.bin", 3, sparse_blocks=20)
        partial = HeldFile("part.bin", "r2", A, "org/held", "held", 3 * BLOCK, partial=True)
        held = _store(self.fleet, _held(), partial)
        self.assertEqual(occupied_bytes(self.fleet, held.entries), _disk(self.fleet))
        self.assertEqual(unrecorded(self.fleet, held.entries), [])

    def test_held_torrent_part_file_is_counted_but_not_offered(self):
        parts = torrent_dir(self.fleet, A) / f".{A}.parts"
        _write(parts, 2)
        orphan_parts = torrent_dir(self.fleet, B) / f".{B}.parts"
        _write(orphan_parts, 2)
        held = _store(self.fleet, _held())
        self.assertEqual(occupied_bytes(self.fleet, held.entries), 14 * BLOCK)
        self.assertEqual(unrecorded(self.fleet, held.entries), [orphan_parts])

    def test_manifest_is_not_unrecorded(self):
        held = _store(self.fleet, _held())
        self.assertEqual(unrecorded(self.fleet, held.entries), [])
        self.assertEqual(occupied_bytes(self.fleet, held.entries), 10 * BLOCK)

    def test_resume_data_is_not_unrecorded(self):
        _write(self.fleet / RESUME_DIR / f"{A}.resume", 1)
        held = _store(self.fleet, _held())
        self.assertEqual(unrecorded(self.fleet, held.entries), [])
        self.assertEqual(occupied_bytes(self.fleet, held.entries), 10 * BLOCK)


class RemoveUnrecordedTests(unittest.TestCase):
    def test_deletes_files_and_empty_folders_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            _write(torrent_dir(fleet, A) / "held" / "held.bin", 10)
            _write(torrent_dir(fleet, A) / "held" / "stray.bin", 1)
            _write(fleet / "OldModel" / "sub" / "big.safetensors", 4)
            held = _store(fleet, _held())
            removed, freed = remove_unrecorded(fleet, unrecorded(fleet, held.entries))
            self.assertEqual((removed, freed), (2, 5 * BLOCK))
            self.assertFalse((fleet / "OldModel").exists())
            self.assertTrue((torrent_dir(fleet, A) / "held" / "held.bin").is_file())
            self.assertTrue((fleet / MANIFEST).is_file())

    def test_refuses_paths_outside_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            fleet = Path(tmp)
            outside = Path(other) / "keep.bin"
            _write(outside, 1)
            self.assertEqual(remove_unrecorded(fleet, [outside]), (0, 0))
            self.assertTrue(outside.is_file())


class HandleUnrecordedTests(unittest.TestCase):
    """The startup choice: delete (the default answer), keep for repair, or keep when no one can be asked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fleet = Path(self.tmp.name)
        _write(torrent_dir(self.fleet, A) / "held" / "held.bin", 10)
        self.leftover = self.fleet / "OldModel" / "big.safetensors"
        _write(self.leftover, 12, sparse_blocks=50)
        self.held = _store(self.fleet, _held())
        self.printed = []
        patcher = mock.patch.object(runner, "print", create=True, side_effect=lambda *a, **k: self.printed.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, mode, tty=True, answer="\n"):
        """answer: what the operator types; "" closes stdin, None is an operator who never comes back."""
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.write(writer, (answer or "").encode())
        if answer is None:
            self.addCleanup(os.close, writer)
        else:
            os.close(writer)
        stdin = mock.Mock(**{"isatty.return_value": tty, "fileno.return_value": reader})
        with mock.patch.object(runner.sys, "stdin", stdin):
            runner._handle_unrecorded(self.fleet, self.held, mode)
        return stdin.fileno  # called when pf reads an answer

    def test_delete(self):
        asked = self._run("delete")
        asked.assert_not_called()
        self.assertFalse(self.leftover.exists())
        self.assertIn("OldModel: 1 files", " ".join(str(a) for a in self.printed))

    def test_keep(self):
        self._run("keep")
        self.assertTrue(self.leftover.exists())

    def test_ask_enter_deletes(self):
        asked = self._run("ask", answer="\n")
        asked.assert_called_once()
        self.assertFalse(self.leftover.exists())

    def test_a_kept_file_that_a_plan_names_later_is_no_new_download(self):
        kept = torrent_dir(self.fleet, C) / "new" / "new.bin"
        _write(kept, 12)

        def stopped(_model, files, _sharing, started):
            started("new", files)
            raise KeyboardInterrupt

        job = apply.FetchJob(_plan_for(14 * BLOCK).models[0], _plan_for(14 * BLOCK).models[0].files)
        with self.assertRaises(KeyboardInterrupt):
            runner._fetch_all([job], self.held, mock.Mock(downloads=1, **{"fetching.side_effect": stopped}))
        entry = next(entry for entry in self.held.entries if entry.infohash == C)
        self.assertEqual((entry.partial, entry.full_bytes), (True, 0))

    def test_ask_no_keeps(self):
        self._run("ask", answer="n\n")
        self.assertTrue(self.leftover.exists())

    def test_ask_without_terminal_keeps(self):
        asked = self._run("ask", tty=False)
        asked.assert_not_called()
        self.assertTrue(self.leftover.exists())
        self.assertIn("--unrecorded delete", " ".join(str(a) for a in self.printed))

    def test_ask_unanswered_keeps_after_timeout(self):
        with mock.patch.object(runner, "ASK_SECONDS", 0.2):
            started = time.monotonic()
            self._run("ask", answer=None)
            self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(self.leftover.exists())
        self.assertIn("no answer in 0.2 s; kept them", " ".join(str(a) for a in self.printed))

    def test_ask_stdin_closed_keeps(self):
        self._run("ask", answer="")
        self.assertTrue(self.leftover.exists())

    def test_nothing_unrecorded_says_nothing(self):
        remove_unrecorded(self.fleet, [self.leftover])
        self.printed.clear()
        asked = self._run("ask")
        asked.assert_not_called()
        self.assertEqual(self.printed, [])


if __name__ == "__main__":
    unittest.main()

"""Regression tests for pf dedupe happy-path hardlinking, TOCTOU protection, and symlink dir skipping."""

import io
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface import dedupe
from pirateface.dedupe import candidates, compare
from pirateface.dedupe import hash as dedupe_hash


class DedupeSafetyTests(unittest.TestCase):
    def test_apply_hardlinks_unchanged_shared_and_per_repo_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "hub"
            shared_dir = root / "blobs" / "aa"
            shared_dir.mkdir(parents=True)
            shared_blob = shared_dir / ("a" * 64)
            shared_blob.write_bytes(b"shared-weight-data")

            r1_blobs = root / "models--org--one" / "blobs"
            r2_blobs = root / "models--org--two" / "blobs"
            r1_blobs.mkdir(parents=True)
            r2_blobs.mkdir(parents=True)
            dup1 = r1_blobs / ("1" * 64)
            dup2 = r2_blobs / ("2" * 64)
            dup1.write_bytes(b"shared-weight-data")
            dup2.write_bytes(b"shared-weight-data")

            # Second duplicate pair with no shared-store copy (per-repo dedupe).
            pr1 = r1_blobs / ("3" * 64)
            pr2 = r2_blobs / ("4" * 64)
            pr1.write_bytes(b"per-repo-only-data")
            pr2.write_bytes(b"per-repo-only-data")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = dedupe.run(SimpleNamespace(cache=str(root), apply=True))
            self.assertEqual(rc, 0)
            self.assertIn(
                "hardlinked 2/2 shared-store duplicate(s) and 1/1 cross-repo / per-repo duplicate(s)", out.getvalue()
            )
            self.assertEqual(dup1.lstat().st_ino, shared_blob.lstat().st_ino)
            self.assertEqual(dup2.lstat().st_ino, shared_blob.lstat().st_ino)
            self.assertEqual(pr2.lstat().st_ino, pr1.lstat().st_ino)

    def test_collect_blobs_skips_symlinked_directories_and_reports_them(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "hub"
            outside = Path(d) / "outside"
            outside.mkdir()
            (outside / "secretblob").write_bytes(b"same-content")
            root.mkdir()
            (root / "models--linked").mkdir()
            (root / "models--linked" / "blobs").symlink_to(outside)

            real_blobs = root / "models--real" / "blobs"
            real_blobs.mkdir(parents=True)
            (real_blobs / "realblob").write_bytes(b"same-content")

            errors = []
            entries = candidates._collect_blobs(root, errors)
            paths = {e[0] for e in entries}
            self.assertEqual(paths, {real_blobs / "realblob"})
            self.assertTrue(any("symlinked directory" in e for e in errors))

    def test_link_to_refuses_when_blob_changed_after_hashing(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            target = p / "target"
            blob = p / "blob"
            target.write_bytes(b"identical-bytes")
            blob.write_bytes(b"identical-bytes")

            entries = [
                (target, 15, target.lstat().st_dev, target.lstat().st_ino, "shared", None, 1),
                (blob, 15, blob.lstat().st_dev, blob.lstat().st_ino, "per_repo", "models--x", 1),
            ]
            errors = []
            snapshots = {}
            shared, by_digest = dedupe_hash._hash_entries(entries, errors, snapshots=snapshots)
            self.assertEqual(len(shared), 1)
            self.assertEqual(len(by_digest), 1)

            blob.write_bytes(b"BRAND-NEW-DATA!")
            with mock.patch("sys.stderr"):
                ok = compare._link_to(target, blob, target_snap=snapshots[target], blob_snap=snapshots[blob])
            self.assertFalse(ok)
            self.assertEqual(blob.read_bytes(), b"BRAND-NEW-DATA!")

    def test_link_to_refuses_when_target_changed_or_became_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            target = p / "target"
            blob = p / "blob"
            other = p / "other"
            target.write_bytes(b"identical-bytes")
            blob.write_bytes(b"identical-bytes")
            other.write_bytes(b"evil-replacement")

            entries = [
                (target, 15, target.lstat().st_dev, target.lstat().st_ino, "shared", None, 1),
                (blob, 15, blob.lstat().st_dev, blob.lstat().st_ino, "per_repo", "models--x", 1),
            ]
            snapshots = {}
            dedupe_hash._hash_entries(entries, [], snapshots=snapshots)

            target.unlink()
            target.symlink_to(other)
            with mock.patch("sys.stderr"):
                ok = compare._link_to(target, blob, target_snap=snapshots[target], blob_snap=snapshots[blob])
            self.assertFalse(ok)
            self.assertFalse(blob.is_symlink())
            self.assertEqual(blob.read_bytes(), b"identical-bytes")

    @unittest.skipIf(os.name == "nt", "POSIX ctime updates on content rewrite")
    def test_link_to_refuses_target_rewrite_with_restored_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            target = p / "target"
            blob = p / "blob"
            target.write_bytes(b"good")
            blob.write_bytes(b"good")
            original = target.lstat()

            entries = [
                (target, 4, original.st_dev, original.st_ino, "shared", None, 1),
                (blob, 4, blob.lstat().st_dev, blob.lstat().st_ino, "per_repo", "models--x", 1),
            ]
            snapshots = {}
            dedupe_hash._hash_entries(entries, [], snapshots=snapshots)

            time.sleep(0.01)
            target.write_bytes(b"edit")
            os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
            with mock.patch("sys.stderr"):
                ok = compare._link_to(
                    target, blob, target_snap=snapshots[target], blob_snap=snapshots[blob], snapshots=snapshots
                )
            self.assertFalse(ok)
            self.assertEqual(blob.read_bytes(), b"good")


if __name__ == "__main__":
    unittest.main()

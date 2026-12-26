"""Tests for the Hugging Face cache links pf seed is willing to read through."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pirateface.seed.package import _allowed_link, stage
from pirateface.seed.user import SeedError


class AllowedLinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache = self.root / "hub"
        self.model = self.cache / "models--Acme--TestModel"
        self.snapshot = self.model / "snapshots" / "3e22aa0741b856d64e3276538d9822e8550a5c16"
        self.snapshot.mkdir(parents=True)
        (self.model / "blobs").mkdir()
        (self.cache / "blobs" / "44").mkdir(parents=True)

    def blob(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"model data")
        return path.resolve()

    def test_file_inside_snapshot(self):
        self.assertTrue(_allowed_link(self.blob(self.snapshot / "model.gguf"), self.snapshot))

    def test_classic_per_repo_blob(self):
        blob = self.blob(self.model / "blobs" / ("a" * 64))
        self.assertTrue(_allowed_link(blob, self.snapshot))

    def test_classic_per_repo_sha1_blob(self):
        # Hugging Face names small git blobs by their 40-hex sha1, LFS files by 64-hex sha256.
        blob = self.blob(self.model / "blobs" / ("a" * 40))
        self.assertTrue(_allowed_link(blob, self.snapshot))

    def test_shared_store_blob(self):
        blob = self.blob(self.cache / "blobs" / "44" / ("4" * 64))
        self.assertTrue(_allowed_link(blob, self.snapshot))

    def test_shared_store_blob_without_prefix_folder(self):
        blob = self.blob(self.cache / "blobs" / ("4" * 64))
        self.assertFalse(_allowed_link(blob, self.snapshot))

    def test_shared_store_prefix_directory(self):
        # A symlink to the prefix folder would let stage() walk into blobs of other repos and sidecar files.
        prefix = self.cache / "blobs" / "44"
        self.blob(prefix / ("4" * 64))
        self.blob(prefix / ".refs")
        self.assertFalse(_allowed_link(prefix.resolve(), self.snapshot))

    def test_classic_blobs_directory(self):
        self.assertFalse(_allowed_link((self.model / "blobs").resolve(), self.snapshot))

    def test_blob_with_a_non_hash_name(self):
        self.assertFalse(_allowed_link(self.blob(self.cache / "blobs" / "44" / "weights.gguf"), self.snapshot))

    def test_blob_of_another_repo(self):
        other = self.cache / "models--Acme--OtherModel"
        blob = self.blob(other / "blobs" / ("b" * 64))
        self.assertFalse(_allowed_link(blob, self.snapshot))

    def test_shared_store_of_another_cache(self):
        blob = self.blob(self.root / "other" / "blobs" / "44" / ("4" * 64))
        self.assertFalse(_allowed_link(blob, self.snapshot))

    def test_file_outside_the_cache(self):
        self.assertFalse(_allowed_link(self.blob(self.root / "secrets" / "key"), self.snapshot))

    def test_missing_file(self):
        self.assertFalse(_allowed_link(self.cache / "blobs" / "44" / ("0" * 64), self.snapshot))

    def test_snapshot_outside_a_repo(self):
        folder = self.root / "plain-model"
        folder.mkdir()
        blob = self.blob(self.cache / "blobs" / "44" / ("4" * 64))
        self.assertFalse(_allowed_link(blob, folder))


class LinkedFolderTests(unittest.TestCase):
    def staged(self, files, links):
        """What stage() lists for a folder, or the error it stops with: the same in both listing orders."""
        walk, results = os.walk, []

        def in_order(reverse):
            def ordered(*args, **options):
                for folder, dirs, names in walk(*args, **options):
                    dirs.sort(reverse=reverse)
                    yield folder, dirs, names

            return ordered

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, "model")
            for name in files:
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                (src / name).write_bytes(b"x")
            for link, target in links.items():
                (src / link).parent.mkdir(parents=True, exist_ok=True)
                (src / link).symlink_to(target, target_is_directory=True)
            for reverse in (False, True):
                with patch("pirateface.seed.package.os.walk", in_order(reverse)):
                    try:
                        results.append(stage(src, Path(tmp, "out"))[0])
                    except SeedError as error:
                        results.append(str(error))
        self.assertEqual(results[0], results[1])
        return results[0]

    def test_a_folder_with_two_paths_is_refused(self):
        for files, links, paths in (
            (["sub/a.bin"], {".cache": "sub"}, ".cache and sub"),
            (["sub/a.bin"], {"link": "sub"}, "link and sub"),
            (["r.txt", ".data/a.bin"], {"weights": ".data"}, ".data and weights"),
            (["sub/a.bin"], {".cfg/link": "../sub"}, ".cfg/link and sub"),
            (["sub/in/a.bin"], {"link": "sub"}, "link and sub"),
            (["a/x.bin", "a/r/.k"], {"b/l": "../a/r", "a/r/up": ".."}, "a and b/l/up"),
        ):
            with self.subTest(links=links):
                self.assertIn(f"{paths} are the same folder", self.staged(files, links))

    def test_other_folder_links_change_nothing(self):
        for files, links in (
            (["r.txt", "sub/a.bin"], {"self": ".", "sub/up": "..", "sub/.up": ".."}),
            (["r.txt", "sub/.keep", "sub/in/.keep"], {"link": "sub", ".cache": "sub/in"}),
            (["r.txt", ".data/a.bin"], {".cache": ".data"}),
        ):
            with self.subTest(links=links):
                self.assertEqual(self.staged(files, links), [f for f in files if "/." not in f"/{f}"])


if __name__ == "__main__":
    unittest.main()

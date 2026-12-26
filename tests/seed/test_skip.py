"""The staged-path filter of Model Packing Standard v1.1, exactly as the standard fixed it.

The filter decides which files a torrent lists, so it decides the infohash. A change to it is a new version of the
standard, not a fix: the fixed infohash below fails when any name moves from one side to the other."""

import contextlib
import io
import re
import tempfile
import unittest
from pathlib import Path

from pirateface._internal.folders import packing_name
from pirateface._internal.skip import SKIP, is_skipped_dir, is_skipped_path, kept_files
from pirateface.seed.submit.helpers import build_torrent

LEFT_OUT = (
    ".gitattributes",
    ".cache/data.bin",
    "sub/.hidden",
    "__pycache__/module.pyc",
    "id_rsa",
    "id_rsa.pub",
    "id_rsa_sk",
    "config/id_rsa",
    "lower/cert.pem",
    "lower/server.key",
    "model.safetensors.incomplete",
    "model.lock",
    "model.gguf.part",
)

# Names that look like keys or credentials, and upper case spellings, which v1.1 packs.
PACKED = (
    "CERT.PEM",
    "SERVER.KEY",
    "bundle.p12",
    "bundle.pfx",
    "id_dsa",
    "id_ecdsa",
    "id_ecdsa_sk",
    "id_ed25519",
    "id_ed25519_sk",
    "keys/ID_RSA",
    "passwords.kdbx",
    "vault.ppk",
    "model.safetensors",
    "part-00001.gguf",
    "config.json",
)


class SkipPaths(unittest.TestCase):
    def test_the_rule_is_the_one_v1_1_fixed(self):
        self.assertEqual(SKIP.pattern, r"(^|/)(\.|__pycache__/|id_rsa)|\.(pem|key|incomplete|lock|part)$")
        self.assertFalse(SKIP.flags & re.IGNORECASE)

    def test_paths_left_out(self):
        for name in LEFT_OUT:
            with self.subTest(name=name):
                self.assertTrue(is_skipped_path(name), name)

    def test_paths_packed(self):
        for name in PACKED:
            with self.subTest(name=name):
                self.assertFalse(is_skipped_path(name), name)

    def test_directories(self):
        self.assertTrue(is_skipped_dir(".git"))
        self.assertTrue(is_skipped_dir("__pycache__"))
        self.assertTrue(is_skipped_dir("normal/.hidden"))
        self.assertFalse(is_skipped_dir("normal"))

    def test_the_leased_list_follows_the_same_rule(self):
        files = [{"path": name, "size": 1} for name in LEFT_OUT + PACKED]
        self.assertEqual([f["path"] for f in kept_files(files)], list(PACKED))


class FixedInfohash(unittest.TestCase):
    """The hashes were made with the code that introduced v1.1. Never update them to make a changed rule pass."""

    V1 = "7b57d465bd824b57cb98acb7bccbd09687b93eea"
    V2 = "9ec6cd10f1098a4bf3a833d42b7ae6d1aa431b6ee1d1a99c08b039d83e0a96fa"

    def test_a_folder_with_key_and_credential_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, "src")
            for name in LEFT_OUT + PACKED:
                path = src / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode() * 100)
            root = packing_name("acme/model", "0123456789abcdef0123456789abcdef01234567")
            for threads in (1, 4):
                with self.subTest(threads=threads), contextlib.redirect_stdout(io.StringIO()):
                    trackers = ["udp://tracker.test:6969/announce"]
                    out = Path(tmp, f"out-{threads}")
                    paths, _sums, _data, v1, v2 = build_torrent(src, out, root, trackers, threads=threads)
                    self.assertEqual(paths, sorted(PACKED))
                    self.assertEqual((v1, v2), (self.V1, self.V2))

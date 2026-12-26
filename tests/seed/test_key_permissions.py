"""Regression tests for account key file permissions, PIRATEFACE_KEY stripping, and --dry-run tracker safety."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface._internal import key as key_mod
from pirateface.seed import user
from pirateface.seed.submit import command as submit_command
from pirateface.seed.submit import request as submit_request


class KeyAndTrackerPermissionTests(unittest.TestCase):
    def test_read_key_strips_whitespace_and_falls_back_when_blank(self):
        with tempfile.TemporaryDirectory() as d:
            kf = Path(d) / "key"
            kf.write_text("pfct_from_file\n", encoding="utf-8")
            with (
                mock.patch.object(key_mod, "KEY_FILE", kf),
                mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "  pfct_from_env\n"}, clear=False),
            ):
                self.assertEqual(key_mod.read_key(), "pfct_from_env")

            with (
                mock.patch.object(key_mod, "KEY_FILE", kf),
                mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "   \n"}, clear=False),
            ):
                self.assertEqual(key_mod.read_key(), "pfct_from_file")

    def test_load_key_replaces_loose_symlink_atomically_with_0600(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions")
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "victim"
            target.write_text("original", encoding="utf-8")
            kf = Path(d) / "pirateface" / "key"
            kf.parent.mkdir()
            kf.symlink_to(target)
            with (
                mock.patch.object(user, "KEY_FILE", kf),
                mock.patch.object(user, "read_key", return_value=None),
                mock.patch.object(user, "YES", False),
                mock.patch.object(user, "ask", return_value="pfct_secret_123"),
            ):
                got = user.load_key()
            self.assertEqual(got, "pfct_secret_123")
            # Symlink target must not be overwritten; key file must be a regular 0600 file.
            self.assertEqual(target.read_text(encoding="utf-8"), "original")
            self.assertFalse(kf.is_symlink())
            self.assertEqual(stat.S_IMODE(kf.lstat().st_mode), 0o600)

    def test_load_key_enforces_exact_0600_even_under_restrictive_umask(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions")
        with tempfile.TemporaryDirectory() as d:
            kf = Path(d) / "pirateface" / "key"
            old_umask = os.umask(0o477)
            try:
                with (
                    mock.patch.object(user, "KEY_FILE", kf),
                    mock.patch.object(user, "read_key", return_value=None),
                    mock.patch.object(user, "YES", False),
                    mock.patch.object(user, "ask", return_value="pfct_secret_umask"),
                ):
                    user.load_key()
            finally:
                os.umask(old_umask)
            self.assertEqual(stat.S_IMODE(kf.lstat().st_mode), 0o600)
            self.assertEqual(kf.read_text(encoding="utf-8").strip(), "pfct_secret_umask")

    def test_submit_401_clears_saved_key_when_env_key_is_whitespace(self):
        with tempfile.TemporaryDirectory() as d:
            kf = Path(d) / "key"
            kf.write_text("pfct_stale\n", encoding="utf-8")
            with (
                mock.patch.object(user, "KEY_FILE", kf),
                mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "   \n"}, clear=False),
                mock.patch.object(submit_request.api, "submit", return_value=(401, {"error": "unauthorized"})),
                self.assertRaises(user.SeedError),
            ):
                submit_request.confirm_and_post(
                    "org/m", Path(d), "pfct_stale", {}, "mit", [], Path(d), Path(d) / "a.torrent"
                )
            self.assertFalse(kf.exists())

    def test_submit_dry_run_omits_account_key(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "model"
            src.mkdir()
            (src / "config.json").write_bytes(b"{}")
            args = SimpleNamespace(
                folder=str(src),
                repo="org/model",
                revision=None,
                name=None,
                web_seed=None,
                direct=False,
                license=None,
                out=str(Path(d) / "out"),
                dry_run=True,
                hashing_threads=1,
                include_key_files=False,
            )
            with (
                mock.patch.object(submit_command.user, "read_key", return_value="pfct_secret_key"),
                mock.patch.object(submit_command, "submit_new") as submit_new,
            ):
                submit_command.submit(args)
            self.assertIsNone(submit_new.call_args.args[3])


if __name__ == "__main__":
    unittest.main()

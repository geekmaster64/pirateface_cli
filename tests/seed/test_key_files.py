"""Files whose names suggest a private key: pf stops before hashing a local folder, and never changes the torrent."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface.cli import main
from pirateface.seed import command, hybrid, package
from pirateface.seed.submit import command as submit_command
from pirateface.seed.submit.helpers import build_torrent
from pirateface.seed.user import SeedError

TRACKERS = ["udp://tracker.test:6969/announce"]
NAMES = ("id_ed25519", "id_ecdsa", "keys/ID_RSA", "vault.ppk", "bundle.p12", "bundle.pfx", "passwords.kdbx", "CERT.PEM")


class Stop(Exception):
    """The folder went on past the hashing."""


class KeyFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "model"
        self.add("model.safetensors", "config.json", "id_rsa", "lower/cert.pem", "monkey.json")

    def add(self, *names):
        for name in names:
            path = self.folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode() * 50)

    def build(self, out, **options):
        with contextlib.redirect_stdout(io.StringIO()):
            return build_torrent(self.folder, self.root / out, "model", TRACKERS, **options)

    def test_stops_before_hashing_and_names_every_file(self):
        self.add(*NAMES)
        with patch.object(hybrid, "build") as hashing, self.assertRaises(SeedError) as stopped:
            self.build("out", key_files=False)
        hashing.assert_not_called()
        for name in (*NAMES, "--include-key-files"):
            self.assertIn(name, str(stopped.exception))
        self.assertNotIn("monkey", str(stopped.exception))
        self.assertFalse([p for p in (self.root / "out").rglob("*") if p.is_symlink()])

    def test_a_folder_without_such_a_file_is_packed(self):
        """id_rsa and cert.pem are never in the torrent, so they are no reason to stop."""
        self.assertEqual(self.build("a", key_files=False)[2:], self.build("b")[2:])

    def test_the_torrent_is_the_same_with_the_flag(self):
        self.add(*NAMES)
        paths, *_ = built = self.build("a", key_files=True)
        self.assertLessEqual(set(NAMES), set(paths))
        self.assertEqual(built[2:], self.build("b")[2:])

    def run_past_hashing(self, call):
        """True when call hashed the folder, False when it stopped at the key files. The commit has every file."""
        listed = [
            {"path": p, "size": None, "blobId": None} for p in package.stage(self.folder, self.root / "staged")[0]
        ]
        with (
            patch.object(submit_command, "check_client_version"),
            patch.object(submit_command.hub, "gate_problem", return_value=None),
            patch.object(submit_command, "plan_folder", return_value=({"sha": "1" * 40}, "a--b@" + "1" * 12, listed)),
            patch.object(submit_command.hub, "licenses_or_fail", side_effect=Stop),
            patch.object(submit_command, "SEEDS", self.root / "seeds"),
            patch.object(submit_command.user, "read_key", return_value=None),
            patch.object(command.user, "load_key", return_value=None),
            patch.object(command.api, "lookup_soft", return_value=Mock(license_required=False, not_listed=True)),
            patch.object(command, "local_copy", return_value=self.folder),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            try:
                call()
            except Stop:
                return True
            except (SeedError, SystemExit) as error:
                self.assertIn("--include-key-files", f"{error}{err.getvalue()}")
                return False
        self.fail("neither stopped nor hashed")

    def test_which_commands_stop(self):
        self.add("id_ed25519")
        submit = ["pf", "submit", "--dry-run", "--repo", "a/b", "--out", str(self.root / "out"), str(self.folder)]
        for argv, packed in (
            (submit, False),
            ([*submit, "-y"], False),
            ([*submit, "--include-key-files"], True),
            (["pf", "seed", "a/b", str(self.folder)], False),
            (["pf", "seed", "a/b", str(self.folder), "--include-key-files"], True),
            (["pf", "seed", "a/b"], True),  # from the Hugging Face cache: public already
        ):
            with self.subTest(argv=argv[1:]), patch("sys.argv", argv):
                self.assertEqual(self.run_past_hashing(main), packed)

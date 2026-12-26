"""Per-process torrent staging: locks, cleanup, sweep, adoption, resume and fork safety."""

import errno
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from pirateface.client.torrent import staging

SRC = (Path(__file__).resolve().parents[2] / "src").resolve()
HOST = socket.gethostname()
_RUN = {"capture_output": True, "encoding": "utf-8", "errors": "replace", "timeout": 60}
_POPEN = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}


def _env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PF_")}
    return env | {"PYTHONPATH": str(SRC), "PYTHONWARNINGS": "ignore"} | (extra or {})


def _run(code, extra=None):
    cmd = [sys.executable, "-u", "-c", textwrap.dedent(code)]
    return subprocess.run(cmd, check=False, env=_env(extra), **_RUN)


class StagingCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache = self.tmp / "cache"
        self.session = {"PF_CACHE": str(self.cache), "PF_LISTEN": "127.0.0.1:0", "PF_NO_DHT": "1", "PF_NO_UPLOAD": "1"}
        self.addCleanup(staging.cleanup, self.cache)

    def mkstage(self, token, host=HOST, payload=b"x", cache=None):
        downloads = (cache or self.cache).resolve() / "downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        stage = downloads / f"stage-{token * 32}"
        stage.mkdir()
        (stage / "payload").write_bytes(payload)
        lock = downloads / f".{stage.name}.lock"
        if host is not None:
            lock.write_bytes(f"{host}\n".encode() if host else b"")
        return stage, lock

    def assert_kept(self, stage, payload=b"x"):
        self.assertTrue(stage.is_dir(), stage)
        self.assertEqual((stage / "payload").read_bytes(), payload)

    def run_ok(self, code, extra=None):
        proc = _run(code, extra)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout.splitlines()

    def start_live(self, cache=None):
        code = f"""
            from pirateface.client.torrent import staging
            stage = staging.stage_dir({str(cache or self.cache)!r})
            (stage / "payload").write_bytes(b"live")
            print("STAGE", stage, flush=True)
            input()
        """
        cmd = [sys.executable, "-u", "-c", textwrap.dedent(code)]
        proc = subprocess.Popen(cmd, env=_env({"PF_CACHE": str(cache or self.cache)}), **_POPEN)
        self.addCleanup(lambda: (proc.kill(), proc.communicate(timeout=10)))
        line = proc.stdout.readline()
        if not line.startswith("STAGE "):
            self.fail(f"child failed to start: {line}{proc.stdout.read()}")
        return proc, Path(line.strip()[6:])

    def test_stage_dir_stable_cleanup_fresh_and_adoption(self):
        stage = staging.stage_dir(self.cache)
        self.assertEqual(stage, staging.stage_dir(self.cache))
        self.assertRegex(stage.name, r"^stage-[0-9a-f]{32}$")
        lock = stage.parent / f".{stage.name}.lock"
        self.assertTrue(lock.is_file())
        staging.cleanup(self.cache)
        staging.cleanup(self.cache)
        self.assertFalse(stage.exists() or lock.exists())
        self.assertNotEqual(staging.stage_dir(self.cache), stage)
        staging.cleanup(self.cache)

        crashed, crashed_lock = self.mkstage("a", payload=b"crashed")
        self.assertEqual(staging.stage_dir(self.cache), crashed)
        staging.cleanup(self.cache)
        self.assertFalse(crashed.exists() or crashed_lock.exists())

    def test_sweep_removes_same_host_leftover_and_keeps_rest(self):
        own = staging.stage_dir(self.cache)
        (own / "payload").write_bytes(b"own")
        d = own.parent
        leftover, leftover_lock = self.mkstage("a", payload=b"left")
        corrupt, corrupt_lock = self.mkstage("e", host=None, payload=b"corrupt")
        corrupt_lock.mkdir()
        lockless, lockless_lock = self.mkstage("f", host=None, payload=b"lockless")
        kept = [(own, b"own"), (corrupt, b"corrupt"), (lockless, b"lockless")]
        for token, host, label in (("b", "otherhost", b"foreign"), ("c", " ", b"blank"), ("d", "", b"empty")):
            kept.append((self.mkstage(token, host=host, payload=label)[0], label))
        legacy = d / ("1" * 40)
        legacy.mkdir()
        ordinary = d / f"stage-{'2' * 32}"
        ordinary.write_bytes(b"ordinary")
        ordinary_lock = d / f".{ordinary.name}.lock"
        ordinary_lock.write_bytes(f"{HOST}\n".encode())
        loose = d / "notes.txt"
        loose.write_bytes(b"loose")
        orphan = d / f".stage-{'3' * 32}.lock"
        orphan.write_bytes(f"{HOST}\n".encode())
        staging.sweep(self.cache)
        for stage, payload in kept:
            self.assert_kept(stage, payload)
        self.assertTrue(legacy.is_dir())
        self.assertFalse(leftover.exists() or leftover_lock.exists() or lockless_lock.exists())
        actual = (ordinary.read_bytes(), ordinary_lock.read_bytes(), loose.read_bytes(), orphan.read_bytes())
        self.assertEqual(actual, (b"ordinary", f"{HOST}\n".encode(), b"loose", f"{HOST}\n".encode()))

    def test_live_child_lock_survives_sweep_and_killed_dir_is_swept(self):
        proc, live = self.start_live()
        staging.sweep(self.cache)
        self.assert_kept(live, b"live")
        proc.kill()
        proc.communicate(timeout=10)
        self.assertTrue(live.is_dir())
        staging.sweep(self.cache)
        self.assertFalse(live.exists() or (live.parent / f".{live.name}.lock").exists())
        staging.sweep(self.tmp / "missing")
        self.assertFalse((self.tmp / "missing").exists())

    def test_exit_cleanup_with_and_without_session_and_busy_lock(self):
        head = textwrap.dedent(f"""
            from pirateface.client.torrent import session, staging, state
            stage = staging.stage_dir({str(self.cache)!r})
            (stage / "payload").write_bytes(b"payload")
        """)
        tail = 'print("STAGE", stage)\nprint("PAYLOAD", (stage / "payload").exists())\n'
        cases = [
            ("without session", head + tail, {"PF_CACHE": str(self.cache)}),
            ("with session", head + "session._get_session()\nsession.close()\n" + tail, self.session),
            ("lock busy", head + "session._get_session()\nstate._lock.acquire()\n" + tail, self.session),
        ]
        for name, code, env in cases:
            with self.subTest(name):
                lines = self.run_ok(code, env)
                stage = Path(next(line[6:] for line in lines if line.startswith("STAGE ")))
                self.assertIn("PAYLOAD True", lines)
                self.assertFalse(stage.exists() or (stage.parent / f".{stage.name}.lock").exists())

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_forked_child_cleanup_leaves_parent_stage(self):
        code = f"""
            import os
            from pirateface.client.torrent import staging
            stage = staging.stage_dir({str(self.cache)!r})
            (stage / "payload").write_bytes(b"parent")
            pid = os.fork()
            if pid == 0:
                staging.cleanup({str(self.cache)!r})
                os._exit(0)
            _, status = os.waitpid(pid, 0)
            assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status
            assert stage.is_dir() and (stage / "payload").read_bytes() == b"parent"
            assert (stage.parent / ("." + stage.name + ".lock")).is_file()
        """
        self.run_ok(code, {"PF_CACHE": str(self.cache)})

    def test_stage_dir_does_not_adopt_foreign_or_locked_dir(self):
        foreign_cache = self.tmp / "foreign"
        self.addCleanup(staging.cleanup, foreign_cache)
        foreign, foreign_lock = self.mkstage("a", host="otherhost", payload=b"foreign", cache=foreign_cache)
        self.assertNotEqual(staging.stage_dir(foreign_cache), foreign)
        self.assert_kept(foreign, b"foreign")
        self.assertTrue(foreign_lock.is_file())
        locked_cache = self.tmp / "locked"
        self.addCleanup(staging.cleanup, locked_cache)
        _, child_stage = self.start_live(cache=locked_cache)
        self.assertNotEqual(staging.stage_dir(locked_cache), child_stage)
        self.assert_kept(child_stage, b"live")

    def test_lock_unavailable_stage_dir_works_and_sweep_keeps_all(self):
        """_try_lock is patched because no portable lockless filesystem exists."""
        leftover, leftover_lock = self.mkstage("a", payload=b"left")
        with mock.patch.object(staging, "_try_lock", side_effect=OSError(errno.ENOLCK, "no locks")):
            stage = staging.stage_dir(self.cache)
            self.assertNotEqual(stage, leftover)
            (stage / "payload").write_bytes(b"work")
            staging.sweep(self.cache)
            self.assert_kept(stage, b"work")
            self.assert_kept(leftover, b"left")
            self.assertTrue(leftover_lock.is_file())
        staging.cleanup(self.cache)
        self.assertFalse(stage.exists() or (stage.parent / f".{stage.name}.lock").exists())
        with mock.patch.object(staging.os, "open", side_effect=OSError(errno.ENOENT, "gone")):
            staging.sweep(self.cache)
            self.assert_kept(leftover, b"left")

    def test_stage_dir_token_collision_leaves_existing_untouched(self):
        stage, lock = self.mkstage("a", host="otherhost", payload=b"mine")
        with mock.patch.object(staging.os, "urandom", return_value=bytes.fromhex("a" * 32)):
            self.assertRaises(FileExistsError, staging.stage_dir, self.cache)
            self.assert_kept(stage, b"mine")
            self.assertEqual(lock.read_bytes(), b"otherhost\n")
            lock.unlink()
            self.assertRaises(FileExistsError, staging.stage_dir, self.cache)
            self.assert_kept(stage, b"mine")
            self.assertFalse(lock.exists())

    def test_new_session_adopts_one_crashed_dir_and_sweeps_another(self):
        adopted, adopted_lock = self.mkstage("a", payload=b"resume")
        swept, swept_lock = self.mkstage("b", payload=b"stale")
        code = f"""
            from pathlib import Path
            from pirateface.client.torrent import session, staging
            session._get_session()
            stage = staging.stage_dir({str(self.cache)!r})
            print("STATE", stage, stage.exists(), Path({str(swept)!r}).exists())
            session.close()
        """
        self.assertIn(f"STATE {adopted} True False", self.run_ok(code, self.session))
        self.assertFalse(adopted.exists() or adopted_lock.exists() or swept.exists() or swept_lock.exists())


if __name__ == "__main__":
    unittest.main()

"""The work loop, driven through run() with a scripted site and a sleep that records instead of waiting.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Three callables are passed in, and the defaults are what production uses: `post` is every site call the loop
makes, `sleep` is every pause, and `trackers_of` is where the tracker list comes from. Nothing inside the loop is
patched, so these cases keep working when it is rearranged.

What these cases hold: a lease the site says is still held waits out the lapse instead of polling inside it, a
failed poll doubles its pause and a site answer resets it, an expired saved lease is dropped without losing the
lane's hashed files, and --once reports instead of waiting.

What they do not cover: anything past the poll boundary. A leased job's heartbeat, build and block proofs call
the API directly, so reaching that needs a seam of its own.
"""

import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pirateface._internal.skip import SKIP
from pirateface.seed import user
from pirateface.work import checkpoint, hf_file, runner, state
from pirateface.work.errors import WorkError
from pirateface.work.runner import jobs

HELD = "6ad1f0c4-0c1e-4f8a-9a56-77f9a1c0b7d2"
OTHER = "0b7c2d31-9f4e-4a1b-8c6d-5e2f1a0b9c8d"


class StopLoop(Exception):
    """Raised by the recording sleep to end a loop that would otherwise run forever."""


class Script:
    """A site that answers from a list and records what it was asked."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, path, key, body, timeout=120):
        self.calls.append((path, dict(body), timeout))
        if not self.answers:
            raise AssertionError(f"the loop asked more often than the script allows: {path} {body}")
        return self.answers.pop(0)

    def paths(self):
        return [p for p, _b, _t in self.calls]


class FalsyScript(Script):
    """A script that compares falsy, like an exhausted queue. The seam must still be used: falling back to the
    live site here would be a request to pirateface.co from a test."""

    def __len__(self):
        return 0


class Sleeps:
    """Records each pause; raises StopLoop once the expected number have been seen."""

    def __init__(self, expect):
        self.expect = expect
        self.seen = []

    def __call__(self, seconds):
        self.seen.append(seconds)
        if len(self.seen) >= self.expect:
            raise StopLoop


class Loop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        # The base file lives in the same temp dir; the lane's own checkpoint is the name-suffixed one,
        # which is the file the loop actually reads and the one this lane must not lose.
        self.state_file = self.dir / "work-lease-t.json"
        self.saved = (checkpoint.STATE_FILE, os.environ.get("PIRATEFACE_KEY"), user.YES)
        checkpoint.STATE_FILE = self.dir / "work-lease.json"
        os.environ["PIRATEFACE_KEY"] = "pfct_" + "0" * 32
        self.args = SimpleNamespace(
            name="t",
            once=False,
            idle=7,
            max_size=None,
            max_download_rate=None,
            connections=1,
            hashing_threads=1,
            clear_progress=False,
            yes=True,
        )

    def tearDown(self):
        checkpoint.STATE_FILE, key, user.YES = self.saved
        if key is None:
            os.environ.pop("PIRATEFACE_KEY", None)
        else:
            os.environ["PIRATEFACE_KEY"] = key
        self.tmp.cleanup()

    def drive(self, script, pauses):
        sleeps = Sleeps(len(pauses))
        with self.assertRaises(StopLoop):
            runner.run(self.args, post=script, sleep=sleeps, trackers_of=lambda key: [])
        self.assertEqual(sleeps.seen, pauses)
        return sleeps

    def test_a_held_lease_waits_it_out_then_asks_again(self):
        """The site says this account still holds a lease: wait past the lapse rather than poll inside it."""
        script = Script((409, {"leaseId": HELD, "error": "lease already held"}), (204, None))
        self.drive(script, [runner.LEASE_HELD_PAUSE, self.args.idle])
        self.assertEqual(script.paths(), ["/api/work/lease", "/api/work/lease"])
        self.assertEqual(runner.LEASE_HELD_PAUSE, 660)

    def test_an_expired_saved_lease_is_dropped_and_the_lane_takes_a_new_job(self):
        """A checkpoint on disk is resumed at startup. When the site says that lease is gone, the lane drops
        the lease, keeps its hashed files, and asks for the next job instead of stopping."""
        job = {"leaseId": OTHER, "repoId": "a/b", "revision": "c" * 40, "files": [{"path": "x.gguf", "size": 1}]}
        state.save(job, "t")
        checkpoint.save_files(job, 1 << 18, False, [], "t")
        hashed = checkpoint.files_path("t")
        script = Script((410, {"error": "expired"}), (204, None))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.drive(script, [self.args.idle])
        self.assertIn("expired", err.getvalue())
        self.assertFalse(self.state_file.exists(), "the expired lease checkpoint was kept")
        self.assertTrue(hashed.exists(), "the lane's hashed files were thrown away with the lease")
        self.assertEqual(script.paths(), ["/api/work/lease", "/api/work/lease"])

    def resume(self, rule, names):
        """Resume a saved job that lists only x.gguf, in a repo that has names. Returns whether it went on to the build."""
        job = {"leaseId": OTHER, "repoId": "a/b", "revision": "c" * 40, "files": [{"path": "x.gguf", "size": 1}]}
        state.save(job, "t")
        saved = json.loads(self.state_file.read_text())
        saved.pop("rule")
        self.state_file.write_text(json.dumps({**saved, **rule}))
        checkpoint.save_files(job, 1 << 18, False, [], "t")
        script = Script((200, {"ok": True}), (200, {"released": True}), (204, None))
        with (
            patch.object(hf_file, "ensure_public_repo", return_value=names),
            patch.object(jobs, "_build_and_submit", side_effect=WorkError("stop")) as build,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.suppress(StopLoop),
        ):
            runner.run(self.args, post=script, sleep=Sleeps(1), trackers_of=lambda key: [])
        return build.called

    def test_a_job_saved_with_the_wider_rule_starts_over_only_when_it_lacks_a_file(self):
        """pf 0.3.6 to 0.3.17 saved the job already filtered, so the saved list cannot show what they dropped."""
        old, new = {}, {"rule": SKIP.pattern}
        for rule, names, resumes in (
            (old, ["x.gguf", "id_ed25519"], False),
            (old, ["x.gguf", "sub/CERT.PEM"], False),
            (old, ["x.gguf", "b.p12"], False),
            (old, ["x.gguf", "id_rsa", ".gitattributes", "cert.pem"], True),
            (old, ["x.gguf", "not-in-the-lease.bin"], True),
            (old, [], True),
            (new, ["x.gguf", "id_ed25519"], True),
        ):
            for threads, built in ((1, {}), (4, {}), (1, {"submission": "a" * 40}), (4, {"submission": "a" * 40})):
                with self.subTest(rule=rule, names=names, threads=threads, built=built):
                    self.args.hashing_threads = threads
                    self.assertEqual(self.resume({**rule, **built}, names), resumes)

    def test_a_job_with_nothing_to_pack_is_given_back_and_the_worker_goes_on(self):
        for path in (".gitattributes", "aux.gguf"):  # left out of every torrent; a name Windows can't store
            with self.subTest(path=path), contextlib.redirect_stderr(io.StringIO()) as err:
                files = [{"path": path, "size": 1}]
                job = {"leaseId": OTHER, "repoId": "a/b", "revision": "c" * 40, "files": files}
                script = Script((200, job), (200, {"released": True}), (204, None))
                self.drive(script, [runner.WORK_BACKOFF_MIN, self.args.idle])
                self.assertEqual(script.calls[1][1]["release"], True)
                self.assertIn("Taking the next job", err.getvalue())

    def test_a_failed_poll_doubles_the_pause_and_a_site_answer_resets_it(self):
        """30, then 60, then the answer to an empty queue resets it so the next failure starts at 30 again."""
        empty = (204, None)
        busy = (503, {"error": "busy"})
        script = Script(busy, busy, busy, empty, busy, empty)
        self.drive(script, [30, 60, 120, self.args.idle, 30, self.args.idle])
        self.assertEqual(script.paths().count("/api/work/lease"), 6)

    def test_a_poll_that_could_not_reach_the_site_is_the_same_curve(self):
        down = (0, {"error": "could not reach"})
        script = Script(*[down] * 6, (204, None))
        self.drive(script, [30, 60, 120, 240, 300, 300, self.args.idle])

    def test_a_falsy_callable_is_still_the_seam(self):
        """`post or site.request` would replace an exhausted script with the live site. `is None` does not."""
        self.args.once = True
        script = FalsyScript((204, None))
        self.assertEqual(len(script), 0)
        self.assertEqual(runner.run(self.args, post=script, sleep=Sleeps(0), trackers_of=lambda key: []), 0)
        self.assertEqual(script.paths(), ["/api/work/lease"])

    def test_nothing_queued_waits_the_idle_interval_and_says_so(self):
        script = Script((204, None), (204, None))
        sleeps = Sleeps(1)
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(StopLoop):
            runner.run(self.args, post=script, sleep=sleeps, trackers_of=lambda key: [])
        self.assertEqual(sleeps.seen, [self.args.idle])
        self.assertIn(f"Checking again in {self.args.idle} s", out.getvalue())

    def test_once_exits_on_a_held_lease_instead_of_waiting(self):
        """--once must not sit in a 660 s pause: it reports and returns."""
        self.args.once = True
        script = Script((409, {"leaseId": HELD, "error": "lease already held"}))
        with self.assertRaises(SystemExit) as raised:
            runner.run(self.args, post=script, sleep=Sleeps(0), trackers_of=lambda key: [])
        self.assertIn("lease already held", str(raised.exception.code))

    def test_once_reports_the_reason_for_failure_without_scheduling_a_retry(self):
        self.args.once = True
        self.args.max_size = 1
        large = {
            "leaseId": HELD,
            "repoId": "org/model",
            "revision": "a" * 40,
            "files": [{"path": "x.gguf", "size": 2**30 + 1}],
        }
        for reply, error, status in (
            ((409, {"leaseId": HELD}), "lease_held", 409),
            ((200, large), "oversize", None),
            ((503, {}), "unreachable", 503),
            ((0, None), "unreachable", 0),
        ):
            with self.subTest(reply=reply):
                events = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    runner.run(
                        self.args, post=Script(reply), sleep=Sleeps(0), trackers_of=lambda key: [], events=events
                    )
                last = json.loads(events.getvalue().splitlines()[-1])
                self.assertEqual((last["phase"], last["error"], last["http_status"]), ("failed", error, status))
                self.assertEqual((last["retries"], last["retry_seconds"]), (0, None))

    def test_once_exits_clean_when_nothing_is_queued(self):
        self.args.once = True
        script = Script((204, None))
        self.assertEqual(runner.run(self.args, post=script, sleep=Sleeps(0), trackers_of=lambda key: []), 0)

    def test_a_failure_pause_spreads_by_a_quarter_and_stays_a_whole_number(self):
        """drain.wait counts whole seconds. Two thousand samples of 300 s stay inside +/- 25%."""
        for _ in range(2000):
            waited = runner._spread(300)
            self.assertIsInstance(waited, int)
            self.assertGreaterEqual(waited, 225)
            self.assertLessEqual(waited, 375)

    def test_the_wait_is_announced_on_stderr(self):
        script = Script((409, {"leaseId": HELD, "error": "lease already held"}), (204, None))
        sleeps = Sleeps(2)
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(StopLoop):
            runner.run(self.args, post=script, sleep=sleeps, trackers_of=lambda key: [])
        self.assertIn(f"Asking again in {runner.LEASE_HELD_PAUSE} s", err.getvalue())


if __name__ == "__main__":
    unittest.main()

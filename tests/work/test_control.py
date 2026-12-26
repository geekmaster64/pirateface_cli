"""Worker status and event output. All checkpoints are temporary and HTTP stays offline."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import OpenerDirector

from pirateface import cli
from pirateface._internal import key
from pirateface.seed import user
from pirateface.work import checkpoint, control, hf_file


class WorkerStatus(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(checkpoint, "STATE_FILE", self.directory / "work-lease.json"))
        self.enterContext(mock.patch.object(key, "KEY_FILE", self.directory / "key"))
        self.enterContext(mock.patch.object(user, "YES", False))
        self.enterContext(mock.patch.dict(os.environ, {"PF_NO_BLOCK_PROOFS": "1", "HF_TOKEN": ""}))
        os.environ.pop("PIRATEFACE_KEY", None)
        self.http = self.enterContext(mock.patch.object(OpenerDirector, "open", side_effect=AssertionError("offline")))

    def run_cli(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["pf", "work", *args]), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(), expected)
        return out.getvalue(), err.getvalue()

    def status(self, *args):
        out, err = self.run_cli("--status", "--json", *args)
        self.assertEqual(err, "")
        data = json.loads(out)
        self.assertEqual(data["schema"], 1)
        return data["lanes"]

    def test_empty_or_invalid_snapshots_need_no_key_or_network(self):
        self.assertEqual(self.run_cli("--status"), ("No local workers.\n", ""))
        (self.directory / "work-status-broken.json").write_text("{")
        self.assertEqual(self.status(), [])
        (self.directory / "work-status-unreadable.json").mkdir()
        with control.running("box"):
            self.assertEqual([row["name"] for row in self.status()], ["box"])
        self.http.assert_not_called()

    def test_stale_marker_does_not_make_a_stopped_worker_active(self):
        with control.running("box") as worker:
            worker.publish("listed", "org/model")
            worker.publish("polling")
        worker.live_path.touch()
        (row,) = self.status()
        self.assertFalse(row["active"])
        self.assertIsNone(row["repo"])
        self.assertEqual((row["last_repo"], row["last_result"]), ("org/model", "listed"))
        with control.running("box"):
            (row,) = self.status()
            self.assertTrue(row["active"])
            self.assertIsNone(row["last_repo"])

    def test_status_distinguishes_a_live_worker_from_its_last_snapshot(self):
        events = io.StringIO()
        with control.running(None, events) as worker:
            worker.publish("hashing", "org/model")
            worker.progress(2, 4)
            worker.publish("retrying", "org/model", delay=30, error="unreachable", status=503)
            text, _ = self.run_cli("--status")
            for part in ("(unnamed)", "running", "retrying", "50.0%", "HTTP 503", "30 s"):
                self.assertIn(part, text)
            (row,) = self.status()
            self.assertIsNone(row["name"])
            self.assertTrue(row.pop("active"))
            event = json.loads(events.getvalue().splitlines()[-1])
            self.assertEqual(event, {"schema": 1, **row})
            self.assertNotIn("run_id", event)
            self.assertEqual((event["retries"], event["retry_seconds"]), (1, 30))
            for phase, status, retries in (("refused", 422, 2), ("unconfirmed", 200, 3)):
                worker.publish(phase, "org/model", delay=60, status=status)
                event = json.loads(events.getvalue().splitlines()[-1])
                self.assertEqual((event["phase"], event["http_status"], event["retries"]), (phase, status, retries))
            worker.publish("listed", "org/model")
            self.assertEqual(json.loads(events.getvalue().splitlines()[-1])["retries"], 0)
        with control.running("box") as other:
            other.publish("pending", "org/other")
            (named,) = self.status("--name", "box")
            self.assertEqual((named["name"], named["last_result"]), ("box", "pending"))
            self.assertEqual({r["name"]: r["active"] for r in self.status()}, {None: False, "box": True})
        self.assertIn("stopped", self.run_cli("--status", "--name", "box")[0])
        self.http.assert_not_called()

    def test_conflicting_flags_are_rejected_before_acting(self):
        for flags in (
            ("--drain", "--status"),
            ("--drain", "--log-json"),
            ("--status", "--log-json"),
            ("--status", "--clear-progress"),
            ("--status", "--once"),
            ("--allowance", "--log-json"),
        ):
            with self.subTest(flags=flags):
                with self.assertRaises(SystemExit) as caught:
                    self.run_cli(*flags)
                self.assertNotEqual(caught.exception.code, 0)
        self.http.assert_not_called()

    def requests(self, part):
        return sum(part in call.args[0].full_url for call in self.http.call_args_list)

    def run_job(self, complete, *flags, expected=0, visibility=None, failures=()):
        """visibility: the error every public check ends in. failures: errors the first public checks end in."""
        failures = iter(failures)
        job = {
            "leaseId": "private-lease",
            "repoId": "org/model",
            "revision": "a" * 40,
            "files": [{"path": "model.gguf", "size": 4}],
        }

        def reply(request, timeout):
            url = request.full_url
            if "/resolve/" in url:
                stream = io.BytesIO(b"data")
                stream.status = 206
                stream.headers = {"Content-Range": "bytes 0-3/4"}
                stream.geturl = lambda: "https://cdn.example/model.gguf"
                return stream
            code = 200
            if url.endswith("/api/work/lease"):
                answer = {} if "leaseId" in json.loads(request.data) else job
            elif url.endswith("/api/work/complete"):
                code, answer = complete
            elif "/api/torrents/" in url:
                answer = {}  # no public listing to confirm an expired submission
            elif "/api/models/" in url or url.endswith("/api/trackers"):
                if "/api/models/" in url and (error := next(failures, visibility)) is not None:
                    raise error
                answer = {}  # public repository and no extra trackers
            else:
                self.fail(f"unexpected request: {url}")
            stream = io.BytesIO(json.dumps(answer).encode())
            stream.status = code
            return stream

        self.http.side_effect = reply
        os.environ["PIRATEFACE_KEY"] = "pfct_private"
        if visibility is None:
            out, err = self.run_cli("--once", "-y", "--log-json", *flags, expected=expected)
        else:
            out, err = io.StringIO(), io.StringIO()
            argv = ["pf", "work", "--once", "-y", "--log-json", *flags]
            with (
                mock.patch.object(sys, "argv", argv),
                redirect_stdout(out),
                redirect_stderr(err),
                self.assertRaises(SystemExit) as raised,
            ):
                cli.main()
            self.assertNotEqual(raised.exception.code, 0)
            self.exit_code = raised.exception.code
            out, err = out.getvalue(), err.getvalue()
        self.assertIn("leased", err)
        events = [json.loads(line) for line in out.splitlines()]
        for event in events:
            self.assertEqual(event["schema"], 1)
        if visibility is None:
            self.assertEqual((events[-1]["bytes_done"], events[-1]["bytes_total"]), (4, 4))
        for secret in ("pfct_private", "private-lease", "private-message", "run_id"):
            self.assertNotIn(secret, out)
        return events, err

    def test_log_json_keeps_the_job_summary_and_result_on_stderr(self):
        events, err = self.run_job((200, {"ok": True, "status": "approved", "message": "private-message"}))
        self.assertIn("\n    listed ", err)
        self.assertEqual(
            [e["phase"] for e in events], ["starting", "polling", "verifying", "hashing", "submitting", "listed"]
        )
        for event in events:
            self.assertIsNone(event["name"])

    def test_pending_review_is_not_reported_as_listed(self):
        events, err = self.run_job((200, {"ok": True, "status": "pending"}), "--name", "box")
        self.assertIn("\n    pending ", err)
        self.assertNotIn("\n    listed ", err)
        self.assertNotIn("listed", [event["phase"] for event in events])
        (row,) = self.status("--name", "box")
        self.assertEqual((row["phase"], row["last_result"]), ("pending", "pending"))
        self.assertEqual(events[-1]["name"], "box")

    def test_refusal_is_distinct_from_an_unconfirmed_submission(self):
        for reply, phase, status in (
            ((422, {"error": "private-message"}), "refused", 422),
            ((200, {"ok": False}), "refused", 200),
            ((200, {}), "unconfirmed", 200),
            ((200, {"ok": True, "status": "weird"}), "unconfirmed", 200),
            ((410, {}), "unconfirmed", None),
        ):
            with self.subTest(reply=reply):
                events, _ = self.run_job(reply, expected=1)
                (row,) = self.status()
                self.assertFalse(row.pop("active"))
                self.assertEqual(events[-1], {"schema": 1, **row})
                self.assertEqual((row["phase"], row["http_status"]), (phase, status))
                self.assertEqual((row["last_result"], row["last_repo"]), (phase, "org/model"))
                self.assertEqual((row["retries"], row["retry_seconds"]), (0, None))

    def test_a_file_of_one_range_takes_one_request(self):
        events, _err = self.run_job((200, {"ok": True, "status": "approved"}))
        self.assertEqual(events[-1]["phase"], "listed")
        self.assertEqual(self.requests("/resolve/"), 1)

    def test_a_temporary_failure_of_the_public_check_does_not_cost_the_job(self):
        busy = HTTPError("https://huggingface.co/api/models/org/model", 503, "busy", {}, None)
        with mock.patch.object(hf_file, "backoff", return_value=0.0):
            events, err = self.run_job((200, {"ok": True, "status": "approved"}), failures=[busy, TimeoutError()])
        self.assertEqual(events[-1]["phase"], "listed")
        self.assertEqual(self.requests("/api/models/"), 3)
        self.assertIn("(HTTP 503); refusing to stream unverified. Checking again in 0 s.", err)

    def test_a_long_retry_after_gives_the_job_back_at_once(self):
        busy = HTTPError("https://huggingface.co/api/models/org/model", 429, "busy", {"Retry-After": "31"}, None)
        self.run_job((200, {}), expected=1, visibility=busy)
        self.assertEqual(self.requests("/api/models/"), 1)
        self.assertTrue(any(b'"release": true' in (call.args[0].data or b"") for call in self.http.call_args_list))

    def test_unverifiable_hugging_face_repo_reports_the_http_status(self):
        for code in (401, 403, 404, 410):
            with self.subTest(code=code):
                self.http.reset_mock()
                error = HTTPError("https://huggingface.co/api/models/org/model", code, "refused", {}, None)
                events, _err = self.run_job((200, {}), expected=1, visibility=error)
                self.assertEqual(
                    (events[-1]["phase"], events[-1]["error"], events[-1]["http_status"]),
                    ("failed", "unreachable", code),
                )
                self.assertIn(f"could not verify org/model is public (HTTP {code})", self.exit_code)
                self.assertEqual(self.requests("/api/models/"), 1)
        with self.subTest(timeout=True), mock.patch.object(hf_file, "backoff", return_value=0.0):
            events, _err = self.run_job((200, {}), expected=1, visibility=TimeoutError("timed out"))
            self.assertEqual(
                (events[-1]["phase"], events[-1]["error"], events[-1]["http_status"]),
                ("failed", "unreachable", None),
            )
            self.assertIn("could not verify org/model is public (timed out)", self.exit_code)

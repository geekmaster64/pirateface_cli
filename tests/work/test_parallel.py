"""One rescue lease, multiple streams. No network, account or user checkpoints."""

import hashlib
import io
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface import cli, ui
from pirateface.seed import hybrid, proofs, user
from pirateface.work import build, checkpoint, runner, site, source
from pirateface.work.errors import WorkError, WorkUnreachable
from pirateface.work.renewal import Lease


class ParallelWork(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", root / "work-lease.json"))
        self.enterContext(patch.dict(os.environ, {"HF_TOKEN": "test-token"}))
        self.enterContext(patch.object(ui, "work_progress", return_value=Mock(disable=True)))
        self.data = {"a": b"a" * 600001, "b": b"b" * 32768, "c": b"c" * 17}
        self.job = {
            "repoId": "org/model",
            "revision": "abc1230123456789abcdef0123456789abcdef01",
            "leaseId": "job",
            "files": [
                {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in self.data.items()
            ],
        }
        self.total = sum(map(len, self.data.values()))
        self.plen = hybrid.piece_length(self.total)
        self.trackers = ["https://example.invalid/announce"]
        self.open = self.enterContext(patch.object(source, "_open", side_effect=self.response))

    def response(self, url, headers, path, start, end, timeout, pause):
        data = self.data[path]
        chunk = io.BytesIO(data[start : end + 1])
        chunk.status = 206
        chunk.headers = {"Content-Range": f"bytes {start}-{min(end, len(data) - 1)}/{len(data)}"}
        chunk.geturl = lambda: url
        return chunk, len(data)

    def build(self, lane, threads, max_download_rate=None):
        lease = Lease("key", "job", self.total)
        with (
            patch.object(lease, "renew", return_value=200),
            patch.object(lease, "start"),
            proofs.BlockHashes(checkpoint.blocks_path(lane)) as blocks,
        ):
            result = build.build(
                self.job,
                "key",
                self.trackers,
                lane,
                blocks,
                max_download_rate=max_download_rate,
                lease=lease,
                threads=threads,
            )
            proof = blocks.siblings([("a", 1), ("b", 0), ("c", 0)], self.plen)
        self.assertEqual(lease.done, self.total)
        return result, proof, checkpoint.blocks_path(lane).read_bytes()

    def test_out_of_order_streams_match_sequential_bytes_manifest_and_proofs(self):
        expected = self.build("serial", 1)
        second_done = threading.Event()

        class SecondFile(io.BytesIO):
            def close(self):
                super().close()
                second_done.set()

        def concurrent(url, headers, path, start, end, timeout, pause):
            if path == "a":
                self.assertTrue(second_done.wait(5), "the second file must run concurrently")
            if path == "b":
                chunk = SecondFile(self.data[path][start : end + 1])
                chunk.status = 206
                chunk.headers = {
                    "Content-Range": f"bytes {start}-{min(end, len(self.data[path]) - 1)}/{len(self.data[path])}"
                }
                chunk.geturl = lambda: url
                return chunk, len(self.data[path])
            return self.response(url, headers, path, start, end, timeout, pause)

        self.open.side_effect = concurrent
        self.assertEqual(self.build("parallel", 2), expected)

    def test_failed_stream_preserves_completed_prefix_and_resumes(self):
        expected = self.build("serial", 1)

        def fail_second(url, headers, path, start, end, timeout, pause):
            if path == "b":
                raise WorkUnreachable("offline")
            return self.response(url, headers, path, start, end, timeout, pause)

        self.open.side_effect = fail_second
        with self.assertRaisesRegex(WorkUnreachable, "offline"):
            self.build("resume", 2)
        done, partial = checkpoint.load_progress(self.job, self.plen, True, "resume")
        self.assertEqual([entry["path"] for entry in done], ["a"])
        self.assertIsNone(partial)
        self.open.side_effect = self.response
        self.open.reset_mock()
        self.assertEqual(self.build("resume", 3), expected)
        self.assertEqual({call.args[2] for call in self.open.call_args_list}, {"b", "c"})
        for call in self.open.call_args_list:
            self.assertEqual(call.args[3], 0)

    def test_existing_partial_resumes_at_piece_offset(self):
        try:
            build.ResumableSHA256()
        except RuntimeError:
            self.skipTest("native piece checkpoints unavailable")
        expected = self.build("serial", 1)
        save = checkpoint.save_files

        def interrupt(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("partial"):
                raise KeyboardInterrupt

        with patch.object(checkpoint, "save_files", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.build("resume", 1)
        self.open.reset_mock()
        self.assertEqual(self.build("resume", 3), expected)
        self.assertEqual(self.open.call_args_list[0].args[2:4], ("a", self.plen))

    def test_bad_source_digest_is_rejected(self):
        self.data["c"] = b"x" * 17
        expected_sha = next(f["sha256"] for f in self.job["files"] if f["path"] == "c")
        actual_sha = hashlib.sha256(self.data["c"]).hexdigest()
        with self.assertRaises(WorkError) as error:
            self.build("bad", 2)
        self.assertEqual(
            str(error.exception),
            f"c does not match its LFS SHA-256 at {self.job['revision'][:12]}: expected {expected_sha}, got {actual_sha}.",
        )

    def test_each_stream_uses_the_configured_hub_token(self):
        self.build("auth", 3)
        # Each file issues a range-discovery request plus a fetch request.
        self.assertEqual(self.open.call_count, 2 * len(self.data))
        for call in self.open.call_args_list:
            self.assertEqual(call.args[1].get("Authorization"), "Bearer test-token")

    def test_parallel_files_over_ranged_streams_share_one_rate_limiter(self):
        self.open.stop()
        ranges = []
        budget = source.RateLimiter(100_000_000)
        self.enterContext(patch.object(source, "RateLimiter", return_value=budget))

        def open_range(url, timeout, *, headers=None, policy=None):
            start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
            ranges.append((start, end))
            return self.response(url, headers, url.rsplit("/", 1)[-1], start, end, timeout, None)[0]

        with patch.object(source, "_http_open_request", side_effect=open_range):
            self.build("ranged", 2, max_download_rate=100_000_000)
        self.assertEqual(budget._bytes_read, self.total)
        self.assertTrue(all(end - start + 1 <= source.SPAN for start, end in ranges))

    def test_cli_uses_one_lease_one_budget_and_one_submission(self):
        argv = ["pf", "work", "--once", "-y", "--hashing-threads", "3", "--max-download-rate", "100"]
        self.enterContext(patch.object(sys, "argv", argv))
        self.enterContext(patch.object(user, "YES", False))
        self.enterContext(patch.object(user, "load_key", return_value="key"))
        self.enterContext(patch.object(runner.api, "trackers", return_value=self.trackers))
        self.enterContext(patch.object(proofs, "answer", return_value={}))
        self.enterContext(patch.object(source, "ensure_public_repo"))
        lease = self.enterContext(patch.object(site, "lease", return_value=(200, self.job)))
        self.enterContext(patch.object(site, "renew", return_value=(200, {})))
        self.enterContext(patch.object(site, "release", side_effect=AssertionError("unexpected release")))
        complete = self.enterContext(
            patch.object(site, "complete", return_value=(200, {"ok": True, "status": "approved"}))
        )
        budget = source.RateLimiter(100_000_000)
        limiter = self.enterContext(patch.object(source, "RateLimiter", return_value=budget))
        builder = self.enterContext(patch.object(hybrid, "build_from", wraps=hybrid.build_from))
        cli._main()
        lease.assert_called_once()
        complete.assert_called_once()
        self.assertEqual(complete.call_args.args[1], "job")
        self.assertEqual(builder.call_args.kwargs["threads"], 3)
        limiter.assert_called_once_with(100_000_000)
        self.assertEqual(budget._bytes_read, self.total)

    def test_cli_default_and_invalid_values(self):
        with patch("pirateface.work.run") as run:
            with patch.object(sys, "argv", ["pf", "work"]):
                cli._main()
            self.assertEqual(run.call_args.args[0].hashing_threads, 1)
            for value in ("0", "257", "x"):
                with (
                    patch.object(sys, "argv", ["pf", "work", "--hashing-threads", value]),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as error,
                ):
                    cli._main()
                self.assertEqual(error.exception.code, 2)
            run.assert_called_once()

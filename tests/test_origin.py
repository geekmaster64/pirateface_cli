"""Regression tests for pf origin offline index safety and terminal output sanitization."""

import gzip
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from pirateface import origin
from pirateface.origin import lookup


class OriginIndexSafetyTests(unittest.TestCase):
    def test_load_index_handles_deeply_nested_json_without_recursion_error(self):
        with tempfile.TemporaryDirectory() as d:
            idx = Path(d) / "index.jsonl.gz"
            sha = "a" * 64
            valid = json.dumps({"sha256": sha, "source": "hf", "repo_or_tag": "org/model"})
            nested = "[" * 100_000 + "]" * 100_000
            with gzip.open(idx, "wt", encoding="utf-8") as fh:
                fh.write(nested + "\n")
                fh.write(valid + "\n")
            err = io.StringIO()
            with redirect_stderr(err):
                rows = lookup.load_index(idx)
            self.assertIn(sha, rows)
            self.assertIn("warning:", err.getvalue())

    def test_load_index_skips_oversized_line_with_warning_and_continues(self):
        with tempfile.TemporaryDirectory() as d:
            idx = Path(d) / "longline.jsonl.gz"
            sha = "b" * 64
            valid = json.dumps({"sha256": sha, "source": "hf", "repo_or_tag": "org/after"}).encode()
            with gzip.open(idx, "wb") as fh:
                fh.write(b"{" + b"a" * 200_000 + b"}\n")
                fh.write(valid + b"\n")
            err = io.StringIO()
            with redirect_stderr(err):
                rows = lookup.load_index(idx, max_line_bytes=512)
            self.assertIn(sha, rows)
            self.assertIn("exceeds 512 bytes", err.getvalue())

    def test_load_index_filters_to_wanted_hashes(self):
        with tempfile.TemporaryDirectory() as d:
            idx = Path(d) / "index.jsonl.gz"
            want, skip = "a" * 64, "b" * 64
            with gzip.open(idx, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({"sha256": want, "source": "hf", "repo_or_tag": "org/want"}) + "\n")
                fh.write(json.dumps({"sha256": skip, "source": "hf", "repo_or_tag": "org/skip"}) + "\n")
            rows = lookup.load_index(idx, wanted={want})
            self.assertEqual(set(rows.keys()), {want})

    def test_run_sanitizes_ansi_escapes_in_origin_label(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "model.bin"
            payload = b"hello-origin"
            f.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            idx = Path(d) / "index.jsonl.gz"
            with gzip.open(idx, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({"sha256": digest, "source": "hf", "repo_or_tag": "org/evil\x1b[2Amodel"}) + "\n")
            args = SimpleNamespace(paths=[str(f)], index=str(idx), json=False, all=True)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = origin.run(args)
            self.assertEqual(rc, 0)
            self.assertNotIn("\x1b", out.getvalue())


if __name__ == "__main__":
    unittest.main()

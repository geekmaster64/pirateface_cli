"""Tests for pf keep BEP 44 record parsing, merging, and terminal output hardening."""

import io
import json
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from pirateface.keep import record, resolve

IH1 = "a" * 40
IH2 = "b" * 40
IHV2 = "c" * 64


class RecordValidationTests(unittest.TestCase):
    def test_non_bytes_bep44_values_return_empty_and_merge_succeeds(self):
        for bad in (1, [b"a"], {b"k": b"v"}, None):
            self.assertEqual(record.entries(bad, "org/model"), [])
            merged = record.merge(bad, "org/model", {"ih": IH1, "at": 100})
            self.assertEqual(record.entries(merged, "org/model"), [{"ih": IH1, "at": 100}])

    def test_empty_infohash_strings_are_rejected(self):
        payload = json.dumps(
            {"v": 1, "repo": "org/model", "t": [{"ih": ""}, {"ih": "", "ih2": ""}, {"ih2": ""}]}
        ).encode()
        self.assertEqual(record.entries(payload, "org/model"), [])

        partial_empty = json.dumps({"v": 1, "repo": "org/model", "t": [{"ih": "", "ih2": IHV2}]}).encode()
        self.assertEqual(record.entries(partial_empty, "org/model"), [])

    def test_unbounded_integers_are_rejected(self):
        huge_at = json.dumps({"v": 1, "repo": "org/model", "t": [{"ih": IH1, "at": 10**20}]}).encode()
        huge_sz = json.dumps({"v": 1, "repo": "org/model", "t": [{"ih": IH1, "sz": 10**309}]}).encode()
        huge_f = json.dumps({"v": 1, "repo": "org/model", "t": [{"ih": IH1, "f": 10**30}]}).encode()
        self.assertEqual(record.entries(huge_at, "org/model"), [])
        self.assertEqual(record.entries(huge_sz, "org/model"), [])
        self.assertEqual(record.entries(huge_f, "org/model"), [])

    def test_unpaired_surrogates_are_dropped_without_hiding_valid_entries(self):
        # Raw JSON escape produces an unpaired UTF-16 surrogate in Python str.
        payload = (
            b'{"v":1,"repo":"org/model","t":['
            b'{"ih":"' + IH1.encode() + b'","n":"bad\\ud800name"},'
            b'{"ih":"' + IH2.encode() + b'","n":"good-name","at":100}'
            b"]}"
        )
        got = record.entries(payload, "org/model")
        self.assertEqual(got, [{"ih": IH2, "n": "good-name", "at": 100}])
        merged = record.merge(payload, "org/model", {"ih": IH1, "at": 200})
        self.assertEqual([e["ih"] for e in record.entries(merged, "org/model")], [IH1, IH2])

    def test_future_at_cannot_pin_malicious_entry_ahead_of_real_entries(self):
        now = int(time.time())
        existing = json.dumps(
            {
                "v": 1,
                "repo": "org/model",
                "t": [
                    {"ih": "1" * 40, "at": now + 10_000_000, "note": "x" * 70},
                    {"ih": "2" * 40, "at": now - 10, "note": "y" * 70},
                    {"ih": "3" * 40, "at": now - 20, "note": "z" * 70},
                    {"ih": "4" * 40, "at": now - 30, "note": "w" * 70},
                ],
            }
        ).encode()
        merged = record.merge(existing, "org/model", {"ih": IH1, "at": now})
        kept_ihs = [e["ih"] for e in record.entries(merged, "org/model")]
        self.assertEqual(kept_ihs, [IH1, "2" * 40, "3" * 40, "4" * 40])


class ResolveSanitizationTests(unittest.TestCase):
    def test_resolve_sanitizes_ansi_escapes_in_name_and_note(self):
        payload = json.dumps(
            {
                "v": 1,
                "repo": "org/model",
                "t": [
                    {
                        "ih": IH1,
                        "n": "evil\x1b[2Aname",
                        "note": "bad\x1b]0;title\x07note",
                        "sz": 1000,
                        "f": 1,
                        "at": 1_700_000_000,
                    }
                ],
            }
        ).encode()
        args = SimpleNamespace(repo="org/model", json=False, files=False)
        buf = io.StringIO()
        with (
            mock.patch.object(
                resolve,
                "witness",
                return_value={"entry": None, "files": [], "filesTruncated": False, "withheld": False},
            ),
            mock.patch("pirateface.client.torrent.session._get_session", return_value=object()),
            mock.patch("pirateface.client.alerts.dht_get", return_value=(1, payload)),
            redirect_stdout(buf),
        ):
            rc = resolve.resolve(args)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)


if __name__ == "__main__":
    unittest.main()

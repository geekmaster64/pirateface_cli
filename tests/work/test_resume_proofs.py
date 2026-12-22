"""Resume integrity: saved block hashes for finished files are verified before any source is opened."""

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface import ui
from pirateface.seed import hybrid, proofs
from pirateface.seed.hybrid import BLOCK
from pirateface.work import build, checkpoint, source
from pirateface.work.errors import WorkUnreachable
from pirateface.work.renewal import Lease

TRACKER = "https://example.invalid/announce"


class ResumeProofs(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", root / "work-lease.json"))
        self.enterContext(patch.dict(os.environ, {"HF_TOKEN": "test-token"}))
        self.enterContext(patch.object(ui, "work_progress", return_value=Mock(disable=True)))
        self.data = {"a": b"a" * 600001, "b": b"b" * 32768, "c": b"c" * 17}
        self.job = {
            "repoId": "org/model",
            "revision": "abc123",
            "leaseId": "job",
            "files": [
                {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in self.data.items()
            ],
        }
        self.total = sum(map(len, self.data.values()))
        self.plen = hybrid.piece_length(self.total)
        self.assertEqual(self.plen, 262144)
        self.per_piece = hybrid.blocks_per_piece(self.plen)
        self.assertEqual(self.per_piece, 16)
        # a spans 3 pieces: 16 + 16 + 5 blocks, with the final block partial.
        self.assertEqual(hybrid.ceil_blocks(len(self.data["a"])), 37)
        self.trackers = [TRACKER]
        self.open = self.enterContext(patch.object(source, "_open", side_effect=self.response))

    def response(self, url, headers, path, start, end, timeout, pause):
        data = self.data[path]
        chunk = io.BytesIO(data[start : end + 1])
        chunk.status = 206
        chunk.headers = {"Content-Range": f"bytes {start}-{min(end, len(data) - 1)}/{len(data)}"}
        chunk.geturl = lambda: url
        return chunk, len(data)

    def run_build(self, lane, *, blocks=True, saved=None):
        lease = Lease("key", "job", self.total)
        with (
            patch.object(lease, "renew", return_value=200),
            patch.object(lease, "start"),
            proofs.BlockHashes(checkpoint.blocks_path(lane)) if blocks else contextlib.nullcontext() as hashes,
        ):
            return build.build(self.job, "key", self.trackers, lane, hashes, saved=saved, lease=lease, threads=1)

    def interrupt(self, lane, *, blocks=True):
        """Save a real checkpoint with done files a and b, failing on the remaining file c."""

        def fail_c(url, headers, path, start, end, timeout, pause):
            if path == "c":
                raise WorkUnreachable("offline")
            return self.response(url, headers, path, start, end, timeout, pause)

        self.open.side_effect = fail_c
        try:
            with self.assertRaises(WorkUnreachable):
                self.run_build(lane, blocks=blocks)
        finally:
            self.open.side_effect = self.response
        done, partial = checkpoint.load_progress(self.job, self.plen, blocks, lane)
        self.assertEqual([entry["path"] for entry in done], ["a", "b"])
        self.assertIsNone(partial)
        return done

    def assert_refused(self, lane, *, blocks=True, saved=None):
        self.open.reset_mock()
        lease = Lease("key", "job", self.total)
        with (
            patch.object(lease, "renew", return_value=200) as renew,
            patch.object(lease, "start"),
            proofs.BlockHashes(checkpoint.blocks_path(lane)) if blocks else contextlib.nullcontext() as hashes,
        ):
            with self.assertRaises(ValueError):
                build.build(self.job, "key", self.trackers, lane, hashes, saved=saved, lease=lease, threads=1)
            renew.assert_not_called()
        self.open.assert_not_called()

    def tamper(self, lane, mutate):
        path = checkpoint.files_path(lane)
        state = json.loads(path.read_text())
        mutate(state)
        path.write_text(json.dumps(state))

    @staticmethod
    def flip(hexstr):
        return ("00" if hexstr[:2] != "00" else "ff") + hexstr[2:]

    def fixture(self, data, plen=None):
        blocks = self.enterContext(proofs.BlockHashes())
        seen = {}
        plen = self.plen if plen is None else plen
        hybrid.build_from(
            "fixture",
            [(["f"], lambda: io.BytesIO(data))],
            self.trackers,
            plen,
            blocks=blocks,
            on_file=lambda path, hashes: seen.__setitem__(path, hashes),
        )
        size, root, layer, _pieces = seen["f"]
        self.assertEqual(size, len(data))
        return blocks, root, layer

    def test_happy_path_resume_matches_fresh_build(self):
        expected = self.run_build("fresh")
        self.interrupt("resume")
        self.open.reset_mock()
        result = self.run_build("resume")
        self.assertEqual(result, expected)
        self.assertEqual({call.args[2] for call in self.open.call_args_list}, {"c"})

    def test_corrupt_sidecar_for_first_done_entry_is_refused(self):
        self.interrupt("lane")
        sidecar = checkpoint.blocks_path("lane")
        data = bytearray(sidecar.read_bytes())
        data[5] ^= 0xFF  # inside a's block hashes
        sidecar.write_bytes(bytes(data))
        self.assert_refused("lane")

    def test_corrupt_sidecar_for_last_done_entry_is_refused(self):
        done = self.interrupt("lane")
        start = 32 * sum(hybrid.ceil_blocks(entry["size"]) for entry in done[:-1])
        sidecar = checkpoint.blocks_path("lane")
        data = bytearray(sidecar.read_bytes())
        self.assertGreater(len(data), start + 5)
        data[start + 5] ^= 0xFF  # inside b's block hashes
        sidecar.write_bytes(bytes(data))
        self.assert_refused("lane")

    def test_tampered_root_for_first_done_entry_is_refused(self):
        self.interrupt("lane")

        def mutate(state):
            hashes = state["files"][0]["hashes"]
            hashes[0] = self.flip(hashes[0])

        self.tamper("lane", mutate)
        self.assert_refused("lane")

    def test_tampered_root_for_last_done_entry_is_refused(self):
        self.interrupt("lane")

        def mutate(state):
            hashes = state["files"][1]["hashes"]
            hashes[0] = self.flip(hashes[0])

        self.tamper("lane", mutate)
        self.assert_refused("lane")

    def test_tampered_layer_for_done_entry_is_refused(self):
        self.interrupt("lane")

        def mutate(state):
            hashes = state["files"][0]["hashes"]
            hashes[1] = self.flip(hashes[1])

        self.tamper("lane", mutate)
        self.assert_refused("lane")

    def test_malformed_hashes_shape_is_refused(self):
        cases = (
            ("missing key", lambda f: f.pop("hashes")),
            ("none", lambda f: f.__setitem__("hashes", None)),
            ("dict", lambda f: f.__setitem__("hashes", {"root": "00" * 32})),
            ("non-string element", lambda f: f.__setitem__("hashes", [1, "00" * 32, "00" * 20])),
            ("two elements", lambda f: f.__setitem__("hashes", f["hashes"][:2])),
            ("four elements", lambda f: f["hashes"].append("00" * 32)),
            ("odd-length hex", lambda f: f["hashes"].__setitem__(0, f["hashes"][0][:-1])),
            ("non-hex", lambda f: f["hashes"].__setitem__(0, "zz" * 32)),
        )
        for index, (name, mutate) in enumerate(cases):
            with self.subTest(case=name):
                lane = f"shape{index}"
                self.interrupt(lane)
                self.tamper(lane, lambda state, mutate=mutate: mutate(state["files"][0]))
                self.assert_refused(lane)

    def test_malformed_hashes_shape_without_proofs_is_refused(self):
        self.interrupt("noproofs", blocks=False)
        self.tamper("noproofs", lambda state: state["files"][0].pop("hashes"))
        self.assert_refused("noproofs", blocks=False)

    def test_valid_resume_without_proofs_passes(self):
        expected = self.run_build("fresh-noproofs", blocks=False)
        self.interrupt("resume-noproofs", blocks=False)
        self.open.reset_mock()
        result = self.run_build("resume-noproofs", blocks=False)
        self.assertEqual(result, expected)
        self.assertEqual({call.args[2] for call in self.open.call_args_list}, {"c"})

    def test_v1_pieces_wrong_length_without_proofs_is_refused(self):
        self.interrupt("v1", blocks=False)

        def mutate(state):
            state["files"][1]["hashes"][2] = "aa" * 21  # b: one piece, root and layer left valid

        self.tamper("v1", mutate)
        self.assert_refused("v1", blocks=False)

    def test_root_wrong_length_one_piece_without_proofs_is_refused(self):
        self.interrupt("root", blocks=False)

        def mutate(state):
            state["files"][1]["hashes"] = ["aa" * 31, "", "bb" * 20]

        self.tamper("root", mutate)
        self.assert_refused("root", blocks=False)

    def test_layer_wrong_length_multi_piece_without_proofs_is_refused(self):
        self.interrupt("layer", blocks=False)

        def mutate(state):
            state["files"][0]["hashes"][1] = "aa" * 32  # a: 3 pieces need 96 bytes

        self.tamper("layer", mutate)
        self.assert_refused("layer", blocks=False)

    def test_empty_file_with_non_empty_hashes_without_proofs_is_refused(self):
        saved = (
            [{"path": "e", "size": 0, "sha256": "0" * 64, "hashes": ["aa" * 32, "bb" * 32, "cc" * 20]}],
            None,
        )
        self.assert_refused("empty", blocks=False, saved=saved)

    def test_empty_done_entry_root_wrong_length_without_proofs_is_refused(self):
        saved = ([{"path": "e", "size": 0, "sha256": "0" * 64, "hashes": ["aa" * 32, "", ""]}], None)
        self.assert_refused("empty-root", blocks=False, saved=saved)

    def test_empty_done_entry_layer_wrong_length_without_proofs_is_refused(self):
        saved = ([{"path": "e", "size": 0, "sha256": "0" * 64, "hashes": ["", "bb" * 32, ""]}], None)
        self.assert_refused("empty-layer", blocks=False, saved=saved)

    def test_empty_done_entry_v1_wrong_length_without_proofs_is_refused(self):
        saved = ([{"path": "e", "size": 0, "sha256": "0" * 64, "hashes": ["", "", "cc" * 20]}], None)
        self.assert_refused("empty-v1", blocks=False, saved=saved)

    def test_one_piece_done_entry_non_empty_layer_without_proofs_is_refused(self):
        saved = (
            [{"path": "d", "size": 17, "sha256": "0" * 64, "hashes": ["aa" * 32, "bb" * 32, "cc" * 20]}],
            None,
        )
        self.assert_refused("one-piece-layer", blocks=False, saved=saved)

    def test_bool_size_in_done_entry_without_proofs_is_refused(self):
        cases = (
            ("true", True, ["aa" * 32, "", "bb" * 20]),
            ("false", False, ["", "", ""]),
        )
        for index, (name, size, hashes) in enumerate(cases):
            with self.subTest(size=name):
                saved = ([{"path": "e", "size": size, "sha256": "0" * 64, "hashes": hashes}], None)
                self.assert_refused(f"bool-{index}", blocks=False, saved=saved)

    def test_non_int_size_in_done_entry_without_proofs_is_refused(self):
        cases = (
            ("float", 1.0),
            ("string", "1"),
        )
        for index, (name, size) in enumerate(cases):
            with self.subTest(size=name):
                hashes = ["aa" * 32, "", "bb" * 20]
                saved = ([{"path": "e", "size": size, "sha256": "0" * 64, "hashes": hashes}], None)
                self.assert_refused(f"non-int-{index}", blocks=False, saved=saved)

    def test_malformed_done_entry_shape_without_proofs_is_refused(self):
        cases = (
            ("non-dict", ["not-a-dict"]),
            ("missing path", [{"size": 0, "sha256": "0" * 64, "hashes": ["", "", ""]}]),
            ("missing size", [{"path": "e", "sha256": "0" * 64, "hashes": ["", "", ""]}]),
        )
        for index, (name, done) in enumerate(cases):
            with self.subTest(case=name):
                self.assert_refused(f"malformed-entry-{index}", blocks=False, saved=(done, None))

    def test_other_size_boundaries_without_proofs_are_refused(self):
        cases = (
            ("negative", -1, ["aa" * 32, "", ""]),
            ("plen root", self.plen, ["aa" * 31, "", "bb" * 20]),
            ("plen layer", self.plen, ["aa" * 32, "bb" * 32, "cc" * 20]),
            ("plen v1", self.plen, ["aa" * 32, "", "bb" * 40]),
            ("plen+1 layer", self.plen + 1, ["aa" * 32, "", "bb" * 40]),
        )
        for index, (name, size, hashes) in enumerate(cases):
            with self.subTest(case=name):
                saved = ([{"path": "e", "size": size, "sha256": "0" * 64, "hashes": hashes}], None)
                self.assert_refused(f"boundary-refused-{index}", blocks=False, saved=saved)

    def test_valid_empty_and_plen_done_entries_resume_like_fresh(self):
        boundary = {"e": b"", "p": b"p" * self.plen, "r": b"r" * 123}
        job = {
            "repoId": "org/model",
            "revision": "abc123",
            "leaseId": "job",
            "files": [
                {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                for path, data in boundary.items()
            ],
        }
        total = sum(map(len, boundary.values()))
        self.assertEqual(hybrid.piece_length(total), self.plen)
        self.data, self.job, self.total = boundary, job, total

        def fail_r(url, headers, path, start, end, timeout, pause):
            if path == "r":
                raise WorkUnreachable("offline")
            return self.response(url, headers, path, start, end, timeout, pause)

        for index, use_proofs in enumerate((True, False)):
            with self.subTest(proofs=use_proofs):
                lane = f"boundary-{index}"
                expected = self.run_build(f"fresh-{lane}", blocks=use_proofs)
                self.open.side_effect = fail_r
                try:
                    with self.assertRaises(WorkUnreachable):
                        self.run_build(lane, blocks=use_proofs)
                finally:
                    self.open.side_effect = self.response
                done, partial = checkpoint.load_progress(job, self.plen, use_proofs, lane)
                self.assertEqual([entry["path"] for entry in done], ["e", "p"])
                self.assertEqual(done[0]["hashes"], ["", "", ""])
                self.assertIsNone(partial)
                self.open.reset_mock()
                result = self.run_build(lane, blocks=use_proofs)
                self.assertEqual(result, expected)
                self.assertEqual({call.args[2] for call in self.open.call_args_list}, {"r"})

    def test_verify_file_empty_file(self):
        blocks, root, layer = self.fixture(b"")
        self.assertEqual((root, layer), (b"", b""))
        blocks.verify_file("f", b"", b"", self.plen)
        with self.assertRaises(ValueError):
            blocks.verify_file("f", b"\x01" * 32, b"", self.plen)
        with self.assertRaises(ValueError):
            blocks.verify_file("f", b"", b"\x01" * 32, self.plen)

    def test_verify_file_one_piece_or_smaller(self):
        for count in (3, self.per_piece):
            with self.subTest(blocks=count):
                blocks, root, layer = self.fixture(b"x" * (count * BLOCK))
                self.assertEqual(layer, b"")
                blocks.verify_file("f", root, layer, self.plen)
                with self.assertRaises(ValueError):
                    blocks.verify_file("f", bytes([root[0] ^ 0xFF]) + root[1:], layer, self.plen)
                with self.assertRaises(ValueError):
                    blocks.verify_file("f", root, b"\x01" * 32, self.plen)

    def test_verify_file_multi_piece_with_partial_last_piece(self):
        blocks, root, layer = self.fixture(self.data["a"])
        self.assertEqual(len(layer), 96)
        blocks.verify_file("f", root, layer, self.plen)
        with self.assertRaises(ValueError):
            blocks.verify_file("f", bytes([root[0] ^ 0xFF]) + root[1:], layer, self.plen)
        with self.assertRaises(ValueError):
            blocks.verify_file("f", root, bytes([layer[0] ^ 0xFF]) + layer[1:], self.plen)

    def test_verify_file_multi_piece_exact_multiple(self):
        blocks, root, layer = self.fixture(b"y" * (2 * self.plen))
        self.assertEqual(len(layer), 64)
        blocks.verify_file("f", root, layer, self.plen)
        with self.assertRaises(ValueError):
            blocks.verify_file("f", bytes([root[0] ^ 0xFF]) + root[1:], layer, self.plen)

    def test_verify_file_three_piece_roots_are_not_a_power_of_two(self):
        blocks, root, layer = self.fixture(b"z" * (3 * self.plen))
        self.assertEqual(len(layer), 96)
        blocks.verify_file("f", root, layer, self.plen)
        with self.assertRaises(ValueError):
            blocks.verify_file("f", bytes([root[0] ^ 0xFF]) + root[1:], layer, self.plen)

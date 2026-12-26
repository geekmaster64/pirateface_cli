"""Tests for pf restore scrubbing and file collection."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import libtorrent as lt

from pirateface import restore
from pirateface.seed import hybrid


def _hybrid_torrent(tmp: Path, *, trackers=("https://tracker.example/secret/announce",), comment="private note"):
    src = tmp / "model"
    src.mkdir(parents=True, exist_ok=True)
    # Two pieces (> 16 KiB piece length) so BEP 52 piece layers is required.
    (src / "weights.bin").write_bytes(b"A" * 40_000)
    (src / "config.json").write_bytes(b'{"ok":true}\n')
    data, _, _ = hybrid.build(src, list(trackers), paths=["weights.bin", "config.json"], plen=16_384)
    decoded = lt.bdecode(data)
    decoded[b"comment"] = comment.encode()
    decoded[b"url-list"] = [b"https://example.invalid/ws/"]
    return lt.bencode(decoded)


class ScrubTests(unittest.TestCase):
    def test_preserves_piece_layers_and_hashes_for_hybrid_torrent(self):
        with tempfile.TemporaryDirectory() as d:
            raw = _hybrid_torrent(Path(d))
            original = lt.bdecode(raw)
            self.assertIn(b"piece layers", original)
            self.assertTrue(original[b"piece layers"])

            scrubbed = restore._scrub(raw)
            self.assertIsNotNone(scrubbed)

            decoded = lt.bdecode(scrubbed)
            self.assertEqual(set(decoded.keys()), {b"info", b"piece layers"})
            self.assertEqual(decoded[b"piece layers"], original[b"piece layers"])

            ti_orig = lt.torrent_info(raw)
            ti_scrub = lt.torrent_info(scrubbed)
            self.assertEqual(str(ti_scrub.info_hashes().v1), str(ti_orig.info_hashes().v1))
            self.assertEqual(str(ti_scrub.info_hashes().v2), str(ti_orig.info_hashes().v2))

    def test_preserves_raw_noncanonical_info_bytes(self):
        # Non-canonical key order inside info (z before a) must keep exact infohash bytes.
        raw_info = b"d1:zi1e1:ai2ee"
        raw = b"d8:announce10:http://a/b4:info" + raw_info + b"e"
        scrubbed = restore._scrub(raw)
        self.assertIsNotNone(scrubbed)
        self.assertEqual(scrubbed, b"d4:info" + raw_info + b"e")
        self.assertEqual(hashlib.sha1(raw_info).hexdigest(), hashlib.sha1(scrubbed[7:-1]).hexdigest())

    def test_corrupt_or_invalid_piece_layers_fall_back_to_info_only(self):
        with tempfile.TemporaryDirectory() as d:
            raw = _hybrid_torrent(Path(d))
            orig = lt.bdecode(raw)
            root, layer = next(iter(orig[b"piece layers"].items()))

            # 1. Flipped byte inside a piece layer (length still a multiple of 32, rejected by libtorrent).
            flipped = {**orig, b"piece layers": {root: bytes([layer[0] ^ 0xFF]) + layer[1:]}}
            scrubbed_flipped = restore._scrub(lt.bencode(flipped))
            self.assertIsNotNone(scrubbed_flipped)
            self.assertEqual(set(lt.bdecode(scrubbed_flipped).keys()), {b"info"})
            lt.torrent_info(scrubbed_flipped)  # must load cleanly

            # 2. Extra 32 bytes appended to a piece layer (rejected by libtorrent).
            extra = {**orig, b"piece layers": {root: layer + b"\x00" * 32}}
            scrubbed_extra = restore._scrub(lt.bencode(extra))
            self.assertIsNotNone(scrubbed_extra)
            self.assertEqual(set(lt.bdecode(scrubbed_extra).keys()), {b"info"})
            lt.torrent_info(scrubbed_extra)

            # 3. Structural bad key/value lengths also fall back to info-only rather than refusing.
            bad_shape = {**orig, b"piece layers": {b"short": b"0" * 32}}
            scrubbed_bad = restore._scrub(lt.bencode(bad_shape))
            self.assertIsNotNone(scrubbed_bad)
            self.assertEqual(set(lt.bdecode(scrubbed_bad).keys()), {b"info"})
            lt.torrent_info(scrubbed_bad)

    def test_oversized_piece_layers_fall_back_to_info_only_when_info_fits(self):
        with tempfile.TemporaryDirectory() as d:
            raw = _hybrid_torrent(Path(d))
            with_layers = restore._scrub(raw)
            self.assertIn(b"piece layers", lt.bdecode(with_layers))
            # Limit smaller than with_layers, so _scrub drops piece layers and returns info-only.
            with mock.patch.object(restore.user, "torrent_oversize", side_effect=lambda n: n >= len(with_layers)):
                scrubbed = restore._scrub(raw)
            self.assertIsNotNone(scrubbed)
            self.assertEqual(set(lt.bdecode(scrubbed).keys()), {b"info"})

    def test_empty_partial_and_orphan_piece_layers_fall_back_to_info_only(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "multi"
            src.mkdir()
            # Two distinct multi-piece files (> 16 KiB) plus one small file (<= 16 KiB).
            (src / "a.bin").write_bytes(b"A" * 40_000)
            (src / "b.bin").write_bytes(b"B" * 40_000)
            (src / "config.json").write_bytes(b'{"ok":true}\n')
            raw, _, _ = hybrid.build(
                src, ["https://tracker.example/announce"], paths=["a.bin", "b.bin", "config.json"], plen=16_384
            )
            orig = lt.bdecode(raw)
            self.assertEqual(len(orig[b"piece layers"]), 2)

            # Complete multi-file layers are preserved.
            complete = restore._scrub(raw)
            self.assertEqual(set(lt.bdecode(complete).keys()), {b"info", b"piece layers"})

            # Empty piece layers dict falls back to info-only.
            empty = restore._scrub(lt.bencode({**orig, b"piece layers": {}}))
            self.assertEqual(set(lt.bdecode(empty).keys()), {b"info"})

            # Partial piece layers dict (1 of 2 roots missing) falls back to info-only.
            first_root, first_layer = next(iter(orig[b"piece layers"].items()))
            partial = restore._scrub(lt.bencode({**orig, b"piece layers": {first_root: first_layer}}))
            self.assertEqual(set(lt.bdecode(partial).keys()), {b"info"})

            # Orphan extra root falls back to info-only.
            orphan = restore._scrub(
                lt.bencode({**orig, b"piece layers": {**orig[b"piece layers"], b"9" * 32: b"0" * 32}})
            )
            self.assertEqual(set(lt.bdecode(orphan).keys()), {b"info"})

    def test_rejects_duplicate_info_keys_and_strips_v1_piece_layers(self):
        dup = b"d4:infod1:ai1ee4:infod1:bi2eee"
        self.assertIsNone(restore._scrub(dup))

        v1_with_junk_layers = lt.bencode(
            {
                b"info": {b"name": b"v1.bin", b"length": 1, b"piece length": 16384, b"pieces": b"0" * 20},
                b"piece layers": {b"1" * 32: b"2" * 32},
            }
        )
        scrubbed = restore._scrub(v1_with_junk_layers)
        self.assertIsNotNone(scrubbed)
        self.assertEqual(set(lt.bdecode(scrubbed).keys()), {b"info"})

    def test_allows_torrent_that_is_under_limit_after_scrubbing(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "big-comment.torrent"
            raw = _hybrid_torrent(Path(d), comment="x" * 3_100_000)
            self.assertGreater(len(raw), 3_000_000)
            p.write_bytes(raw)
            scrubbed = restore._read_torrent(p)
            self.assertIsNotNone(scrubbed)
            self.assertLessEqual(len(scrubbed), 3_000_000)

    def test_preserves_piece_layers_when_file_tree_contains_bep47_symlink_without_length(self):
        with tempfile.TemporaryDirectory() as d:
            raw = _hybrid_torrent(Path(d))
            hybrid_doc = lt.bdecode(raw)
            # Name "zlink" sorts after existing files so v1 files[] and v2 file tree stay aligned.
            hybrid_doc[b"info"][b"file tree"][b"zlink"] = {b"": {b"attr": b"l", b"symlink path": [b"weights.bin"]}}
            hybrid_doc[b"info"][b"files"].append(
                {b"attr": b"l", b"length": 0, b"path": [b"zlink"], b"symlink path": [b"weights.bin"]}
            )

            v2_only_info = {k: v for k, v in hybrid_doc[b"info"].items() if k not in (b"files", b"pieces")}
            v2_only_doc = {b"info": v2_only_info, b"piece layers": hybrid_doc[b"piece layers"]}

            for label, doc in (("hybrid", hybrid_doc), ("v2-only", v2_only_doc)):
                with self.subTest(label):
                    fixture = lt.bencode(doc)
                    ti_orig = lt.torrent_info(fixture)
                    scrubbed = restore._scrub(fixture)
                    self.assertIsNotNone(scrubbed)
                    decoded = lt.bdecode(scrubbed)
                    self.assertEqual(set(decoded.keys()), {b"info", b"piece layers"})
                    ti_scrub = lt.torrent_info(scrubbed)
                    self.assertEqual(str(ti_scrub.info_hashes().v2), str(ti_orig.info_hashes().v2))


if __name__ == "__main__":
    unittest.main()

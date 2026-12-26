"""The hybrid torrent a folder becomes, checked by the client that has to load it.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Every case goes through a public entrypoint (`build`, `build_from`, `piece_length`, `bencode`) and
then hands the result to libtorrent, which is what every peer will use. Nothing here patches an internal name, so
the tests survive the module being rearranged underneath them.

What a mistake in this file costs: the torrent is what the site keys on. A wrong piece length, a missing pad, or a
merkle tree that does not match the layout gives a torrent that announces but never completes, and the infohash
changes silently between two builds of the same bytes.
"""

import contextlib
import hashlib
import io
import math
import pathlib
import tempfile
import unittest

import libtorrent as lt

from pirateface.seed import hybrid

TRACKERS = ["udp://tracker.test:6969/announce"]


def paths_and_sizes(torrent_bytes):
    """([(path, size)], doctor) as libtorrent sees it. Separators are normalised: a path is a path."""
    ti = lt.torrent_info(torrent_bytes)
    return [(ti.file_at(i).path.replace("\\", "/"), ti.file_at(i).size) for i in range(ti.num_files())]


def real(files):
    return [(p, s) for p, s in files if "/.pad/" not in p]


class Folder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name) / "acme-model"
        (self.root / "UD-Q8_K_XL").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, size, byte=b"A"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(byte * size)
        return path

    def listed(self):
        """The files a build of this folder packs, as path/size mappings."""
        return [
            {"path": path.relative_to(self.root).as_posix(), "size": path.stat().st_size}
            for path in self.root.rglob("*")
            if path.is_file() and path.relative_to(self.root).parts[0] != ".pad"
        ]

    def build(self):
        return hybrid.build(self.root, TRACKERS, [item["path"] for item in self.listed()])

    def listed_with_sha256(self):
        """The listed files with their real SHA-256, as a lease from the site carries them."""
        return [
            {**item, "sha256": hashlib.sha256((self.root / item["path"]).read_bytes()).hexdigest()}
            for item in self.listed()
        ]

    def test_libtorrent_loads_what_a_folder_builds(self):
        """The only opinion that matters: a peer's client must accept the torrent and see the same files."""
        self.write("UD-Q8_K_XL/part-00001.gguf", 5000)
        self.write("README.md", 120)
        data, v1, v2 = self.build()
        ti = lt.torrent_info(data)
        self.assertEqual(ti.name(), "acme-model")
        self.assertEqual(str(ti.info_hashes().v1), v1)
        self.assertEqual(str(ti.info_hashes().v2), v2)
        self.assertEqual(
            sorted(real(paths_and_sizes(data))),
            [("acme-model/README.md", 120), ("acme-model/UD-Q8_K_XL/part-00001.gguf", 5000)],
        )

    def test_the_same_folder_builds_the_same_bytes_twice(self):
        """The site keys listings by infohash, so two builds of one folder must not differ in a single byte."""
        self.write("UD-Q8_K_XL/part-00001.gguf", 5000)
        self.write("README.md", 120)
        first = self.build()
        second = self.build()
        self.assertEqual(first[0], second[0])
        self.assertEqual(first[1:], second[1:])

    def test_encoded_size_is_the_built_torrent_for_several_shapes(self):
        """The length is known before hashing. It has to equal the torrent, or a job that fits is refused."""
        self.write("UD-Q8_K_XL/part-00001.gguf", 5000)
        self.write("README.md", 120)
        self.write("empty", 0)
        self.write("wide.gguf", (1 << 18) + 50)
        data, _v1, _v2 = self.build()
        self.assertEqual(hybrid.encoded_size(self.root.name, self.listed(), TRACKERS), len(data))

    def test_encoded_size_of_one_file_is_the_built_torrent(self):
        """A single file has no pad files, so its piece count is the other shape the length has to get right."""
        self.write("model.gguf", (1 << 18) * 2)
        data, _v1, _v2 = self.build()
        self.assertEqual(hybrid.encoded_size(self.root.name, self.listed(), TRACKERS), len(data))

    def test_encoded_size_of_two_identical_files_matches_the_torrent(self):
        """Identical files larger than one piece share one piece layer, so the bound counts it once."""
        size = (1 << 18) + 1000
        self.write("a.gguf", size)
        self.write("b.gguf", size)
        data, _v1, _v2 = self.build()
        self.assertGreater(size, hybrid.piece_length(size * 2))
        self.assertEqual(hybrid.encoded_size(self.root.name, self.listed(), TRACKERS), len(data))

    def test_encoded_size_of_same_sized_different_files_is_short(self):
        """Without SHA-256s, different bytes of one size share one placeholder piece layer."""
        size = (1 << 18) + 1000
        self.write("a.gguf", size, byte=b"A")
        self.write("b.gguf", size, byte=b"B")
        data, _v1, _v2 = self.build()
        self.assertLess(hybrid.encoded_size(self.root.name, self.listed(), TRACKERS), len(data))

    def test_encoded_size_counts_same_size_different_files_with_sha256(self):
        """Different SHA-256s of one size get separate piece layers, so the estimate equals the build."""
        size = (1 << 18) + 1000
        self.write("a.gguf", size, byte=b"A")
        self.write("b.gguf", size, byte=b"B")
        data, _v1, _v2 = self.build()
        listed = self.listed_with_sha256()
        self.assertNotEqual(listed[0]["sha256"], listed[1]["sha256"])
        self.assertGreater(size, hybrid.piece_length(size * 2))
        self.assertEqual(hybrid.encoded_size(self.root.name, listed, TRACKERS), len(data))

    def test_encoded_size_counts_identical_same_size_files_with_one_sha256(self):
        """Identical SHA-256s of one size share one piece layer, so the estimate equals the build."""
        size = (1 << 18) + 1000
        self.write("a.gguf", size, byte=b"A")
        self.write("b.gguf", size, byte=b"A")
        data, _v1, _v2 = self.build()
        listed = self.listed_with_sha256()
        self.assertEqual(listed[0]["sha256"], listed[1]["sha256"])
        self.assertEqual(hybrid.encoded_size(self.root.name, listed, TRACKERS), len(data))

    def test_encoded_size_with_null_sha256_never_exceeds_the_build(self):
        """Unknown SHA-256s stay a lower bound, alone or beside known ones of the same size."""
        size = (1 << 18) + 1000
        self.write("a.gguf", size, byte=b"A")
        self.write("b.gguf", size, byte=b"B")
        data, _v1, _v2 = self.build()
        listed = self.listed_with_sha256()
        unknown = [{**item, "sha256": None} for item in listed]
        self.assertLessEqual(hybrid.encoded_size(self.root.name, unknown, TRACKERS), len(data))
        mixed = [listed[0], {**listed[1], "sha256": None}]
        identical = [mixed[0], {**mixed[1], "sha256": mixed[0]["sha256"]}]
        self.assertLessEqual(hybrid.encoded_size(self.root.name, mixed, TRACKERS), len(data))
        self.assertEqual(
            hybrid.encoded_size(self.root.name, mixed, TRACKERS),
            hybrid.encoded_size(self.root.name, identical, TRACKERS),
        )

    def test_a_file_that_does_not_fill_a_piece_gets_zero_padding(self):
        """BEP 47: every file but the last starts on a piece boundary, or its pieces mangle its neighbour's."""
        self.write("a.bin", 5000)
        self.write("b.txt", 700)
        data, _v1, _v2 = self.build()
        files = paths_and_sizes(data)
        pads = [(p, s) for p, s in files if "/.pad/" in p]
        self.assertTrue(pads, f"no padding for unaligned files: {files}")
        self.assertEqual(sum(s for _p, s in real(files)), 5700)
        self.assertEqual([s for _p, s in real(files) if s == 0], [], "a real file was padded to nothing")

    def test_a_single_file_needs_no_padding(self):
        self.write("model.gguf", 5000)
        data, _v1, _v2 = self.build()
        self.assertEqual([p for p, _s in paths_and_sizes(data) if "/.pad/" in p], [])

    def test_a_staged_list_packs_only_the_files_it_names(self):
        """`pf work` passes the staged list: a file the stage step refused must never enter the torrent."""
        self.write("keep.gguf", 3000)
        self.write("drop.gguf", 4000)
        data, _v1, _v2 = hybrid.build(self.root, TRACKERS, paths=["keep.gguf"])
        self.assertEqual(real(paths_and_sizes(data)), [("acme-model/keep.gguf", 3000)])

    def test_a_file_larger_than_one_piece_builds_one_file(self):
        """A multi-piece file owns a merkle tree per piece; a mistake there shows up as a missing or doubled file."""
        size = (1 << 18) * 2 + 1000
        self.write("big.gguf", size)
        data, _v1, v2 = self.build()
        ti = lt.torrent_info(data)
        self.assertEqual(real(paths_and_sizes(data)), [("acme-model/big.gguf", size)])
        self.assertEqual(len(v2), 64)
        self.assertLessEqual(ti.piece_length(), size)

    def test_an_empty_folder_is_refused(self):
        with self.assertRaises(ValueError):
            self.build()


class Stream(unittest.TestCase):
    """The work lane hashes model bytes as they arrive, so the stream and the folder must agree exactly."""

    def opener(self, data):
        return lambda: contextlib.nullcontext(io.BytesIO(data))

    def test_a_stream_and_a_folder_produce_the_same_infohash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "acme"
            root.mkdir()
            (root / "a.bin").write_bytes(b"A" * 40000)
            (root / "b.bin").write_bytes(b"B" * 5000)
            from_disk = hybrid.build(root, TRACKERS, ["a.bin", "b.bin"])
            from_stream = hybrid.build_from(
                "acme",
                [(["a.bin"], self.opener(b"A" * 40000)), (["b.bin"], self.opener(b"B" * 5000))],
                TRACKERS,
                1 << 18,
            )
        self.assertEqual(from_stream[0], from_disk[0])
        self.assertEqual(from_stream[1], from_disk[1])

    def test_parallel_hashing_gives_the_same_torrent(self):
        """--hashing-threads must change the speed and nothing else: same bytes, same infohash."""
        sources = [(["a.bin"], self.opener(b"A" * 40000)), (["b.bin"], self.opener(b"B" * 5000))]
        one = hybrid.build_from("acme", sources, TRACKERS, 1 << 18, threads=1)
        four = hybrid.build_from(
            "acme",
            [(["a.bin"], self.opener(b"A" * 40000)), (["b.bin"], self.opener(b"B" * 5000))],
            TRACKERS,
            1 << 18,
            threads=4,
        )
        self.assertEqual(one[0], four[0])
        self.assertEqual(one[1:], four[1:])

    def test_the_sums_it_fills_are_the_whole_file_hashes(self):
        """Those sums are what the block proofs and the site's file list are compared against."""
        sums = {}
        hybrid.build_from("acme", [(["a.bin"], self.opener(b"A" * 40000))], TRACKERS, 1 << 18, sums=sums)
        self.assertEqual(sums["a.bin"], hashlib.sha256(b"A" * 40000).hexdigest())


class PieceLength(unittest.TestCase):
    """piece_length decides the torrent's size on the wire and must stay under the site's upload limit."""

    def test_it_stays_between_a_quarter_mebibyte_and_256_mebibytes(self):
        for total in (1, 1 << 20, 1 << 30, 1 << 40, 1 << 44):
            plen = hybrid.piece_length(total)
            self.assertGreaterEqual(plen, 1 << 18, f"total {total}")
            self.assertLessEqual(plen, 1 << 28, f"total {total}")

    def test_it_never_gets_smaller_as_the_folder_grows(self):
        sizes = [1 << n for n in range(10, 45)]
        lengths = [hybrid.piece_length(s) for s in sizes]
        self.assertEqual(lengths, sorted(lengths))

    def test_the_torrent_stays_under_the_sites_upload_limit_up_to_fifteen_terabytes(self):
        """57k pieces at 52 bytes of hashes is about 3 MB, which is what the site accepts."""
        for terabytes in (1, 4, 8, 12, 15):
            for total in (terabytes * 10**12, terabytes * 10**12 + 12345):
                plen = hybrid.piece_length(total)
                pieces = math.ceil(total / plen)
                self.assertLessEqual(pieces * 52, 3_000_000, f"{total} bytes -> {pieces} pieces at {plen}")


class Bencode(unittest.TestCase):
    def test_it_is_canonical(self):
        """The v1 infohash is the sha1 of these bytes, so key order and types are part of the contract."""
        self.assertEqual(hybrid.bencode({"b": 2, "a": "x"}), b"d1:a1:x1:bi2ee")
        self.assertEqual(hybrid.bencode([1, b"ab"]), b"li1e2:abe")
        self.assertEqual(hybrid.bencode("x"), b"1:x")


if __name__ == "__main__":
    unittest.main()

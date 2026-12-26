"""matching_quant: which listed quant's files a folder holds, settled by the candidates' own hashes.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Every case goes through the public entry point with a temporary folder of real files and a real
hybrid.build() torrent per candidate quant; no internal helper is imported or patched. The network boundary
(pirateface.client.api) is the only thing stubbed, at the two seams the site is read through: the listing
(lookup_soft) and the per-quant .torrent (torrent_file).

What a mistake in this file costs: matching_quant picks the quant whose files the local folder has, so a wrong
tie-break seeds the wrong revision and qBittorrent piece-check fails on the wrong torrent.
"""

import pathlib
import tempfile
import unittest
from unittest import mock

from pirateface.client import api
from pirateface.client.api.models import SiteAnswer, Status
from pirateface.seed import hybrid
from pirateface.seed.command import matching_quant

REPO = "author/model"
TRACKERS = ["udp://tracker.test:6969/announce"]
PLEN = 1 << 15


def build_torrent(folder):
    """A real hybrid torrent of the folder, exactly as the site serves a completed upload."""
    paths = [p.relative_to(folder).as_posix() for p in pathlib.Path(folder).rglob("*") if p.is_file()]
    data, _v1, _v2 = hybrid.build(folder, TRACKERS, paths, plen=PLEN)
    return data


def strip_layers(data):
    """Drop piece layers so the torrent says nothing about the v2 tree: the live-site shape."""
    import libtorrent as lt

    torrent = lt.bdecode(data)
    torrent.pop(b"piece layers", None)
    return hybrid.bencode(torrent)


def entry_for(files, quants=("Q_A", "Q_B")):
    return SiteAnswer(Status.FOUND, {"quants": [{"quant": q, "files": files} for q in quants]})


class QuantTie(unittest.TestCase):
    """Both candidates list the same weight files: the tie is settled by piece hashes, not file counts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = pathlib.Path(self.tmp.name) / "weights"
        self.src.mkdir()
        self.fetch_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def stub(self, entry, by_quant):
        self._patchers = [
            mock.patch.object(api, "lookup_soft", return_value=entry),
            mock.patch.object(api, "torrent_file"),
        ]
        lookup_patcher, fetch_patcher = self._patchers
        lookup_patcher.start()
        fetch_mock = fetch_patcher.start()

        def record(repo, quant=None):
            self.fetch_calls.append(quant)
            return by_quant.get(quant)

        fetch_mock.side_effect = record

    def restore(self):
        for patcher in self._patchers:
            patcher.stop()
        self._patchers = None

    def candidate(self, tag, files):
        folder = pathlib.Path(self.tmp.name) / tag
        folder.mkdir()
        for rel, data in files.items():
            (folder / rel).write_bytes(data)
        return folder

    def write_local(self, files):
        for rel, data in files.items():
            (self.src / rel).write_bytes(data)

    def test_multi_file_tie_checks_every_shared_file(self):
        """File 1 identical, file 2 differs: the matching quant wins. A loop that settles on the first
        non-None verdict gets this wrong instead of the file that decides it."""
        fa = self.candidate("a", {"m.gguf": bytes([0x01]) * (PLEN + 500), "second.gguf": bytes([0x03]) * (PLEN + 500)})
        fb = self.candidate("b", {"m.gguf": bytes([0x01]) * (PLEN + 500), "second.gguf": bytes([0x04]) * (PLEN + 500)})
        self.write_local({"m.gguf": bytes([0x01]) * (PLEN + 500), "second.gguf": bytes([0x04]) * (PLEN + 500)})

        files = [{"path": "m.gguf", "sha256": "0" * 64}, {"path": "second.gguf", "sha256": "0" * 64}]
        self.stub(entry_for(files), {"Q_A": build_torrent(fa), "Q_B": build_torrent(fb)})
        try:
            self.assertEqual(matching_quant(REPO, self.src), "Q_B")
            self.assertEqual(sorted(self.fetch_calls), ["Q_A", "Q_B"])
        finally:
            self.restore()

    def test_listing_with_only_path_and_sha256_rejects_a_mismatched_torrent_entry(self):
        """The live listing carries path and sha256 and no size; the .torrent's file entry is the size check."""
        fa = self.candidate("a", {"m.gguf": bytes([0x01]) * 10000})
        fb = self.candidate("b", {"m.gguf": bytes([0x02]) * (PLEN + 500)})
        self.write_local({"m.gguf": bytes([0x02]) * (PLEN + 500)})

        files = [{"path": "m.gguf", "sha256": "0" * 64}]
        self.stub(entry_for(files), {"Q_A": build_torrent(fa), "Q_B": build_torrent(fb)})
        try:
            self.assertEqual(matching_quant(REPO, self.src), "Q_B")
        finally:
            self.restore()

    def test_v1_pieces_settle_a_tie_when_piece_layers_are_absent(self):
        """Live site shape: v1 pieces, pieces root, no piece layers. Strip the layers and let the v1
        fallback settle the tie."""
        fa = self.candidate("a", {"m.gguf": bytes([0x01]) * (PLEN * 2 + 500)})
        fb = self.candidate("b", {"m.gguf": bytes([0x02]) * (PLEN * 2 + 500)})
        self.write_local({"m.gguf": bytes([0x02]) * (PLEN * 2 + 500)})

        files = [{"path": "m.gguf"}]
        self.stub(entry_for(files), {"Q_A": strip_layers(build_torrent(fa)), "Q_B": strip_layers(build_torrent(fb))})
        try:
            self.assertEqual(matching_quant(REPO, self.src), "Q_B")
        finally:
            self.restore()

    def test_single_quant_match_never_fetches(self):
        """One listed quant that matches: no .torrent is fetched, the default torrent stands."""
        self.write_local({"m.gguf": bytes([0x01]) * 1000})
        entry = entry_for([{"path": "m.gguf"}], quants=("Q_A",))
        self.stub(entry, {})
        try:
            self.assertIsNone(matching_quant(REPO, self.src))
            self.assertEqual(self.fetch_calls, [])
        finally:
            self.restore()

    def test_unverifiable_tie_keeps_list_order(self):
        """Both candidates unverifiable (no .torrent bytes): the listing's own order wins."""
        self.write_local({"m.gguf": bytes([0x01]) * 1000})
        self.stub(entry_for([{"path": "m.gguf"}]), {"Q_A": None, "Q_B": None})
        try:
            self.assertEqual(matching_quant(REPO, self.src), "Q_A")
        finally:
            self.restore()

    def test_rejected_tie_keeps_list_order(self):
        """Both candidates rejected by the .torrent entry length: the listing's own order wins."""
        fa = self.candidate("a", {"m.gguf": bytes([0x01]) * 500})
        fb = self.candidate("b", {"m.gguf": bytes([0x02]) * 500})
        self.write_local({"m.gguf": bytes([0x03]) * 7000})
        self.stub(entry_for([{"path": "m.gguf"}]), {"Q_A": build_torrent(fa), "Q_B": build_torrent(fb)})
        try:
            self.assertEqual(matching_quant(REPO, self.src), "Q_A")
        finally:
            self.restore()


if __name__ == "__main__":
    unittest.main()

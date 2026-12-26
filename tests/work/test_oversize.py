"""A file list that cannot be uploaded is given back before any file is read.

The .torrent length comes from the file list alone: exact when every multi-piece file has a known sha256,
otherwise a lower bound. A list whose estimate is already over the limit is refused. The submission body is
estimated from the same list: the .torrent in base64, the manifest JSON, and the small lease/proof fields.
A list at or under the limits must still be hashed, because the real torrent can be larger when same-sized
files with unknown SHA-256s differ.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface import ui
from pirateface.config import MAX_SUBMIT_FILES, MAX_UPLOAD_BYTES, SUBMIT_OVERSIZE_MESSAGE, TORRENT_OVERSIZE_MESSAGE
from pirateface.seed import hybrid
from pirateface.work import build, checkpoint, hf_file, site
from pirateface.work.errors import WorkError

TRACKERS = ["udp://tracker.test:6969/announce"]
ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _job(files):
    return {"repoId": "org/Wide", "revision": "a" * 40, "leaseId": "lease-1", "files": files}


def _short_names(count):
    """count unique short paths that avoid reserved device names."""
    names = []
    for i in range(count):
        name = ""
        for _ in range(3):
            name = ALPHABET[i % len(ALPHABET)] + name
            i //= len(ALPHABET)
        names.append("f" + name)
    return names


class OversizeBeforeHashTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", root / "work-lease.json"))

    def _lease(self):
        lease = Mock()
        lease.renew.return_value = 1
        return lease

    def _build(self, job, data, name=None):
        def download(_url, _headers, path, offset, _expected_size, _connections):
            def chunks():
                if data[path][offset:]:
                    yield data[path][offset:]

            return chunks()

        with (
            patch.object(hf_file, "Download", side_effect=download),
            patch.object(ui, "work_progress", return_value=Mock(disable=True)),
        ):
            return build.build(job, "key", TRACKERS, name, lease=self._lease())

    def test_a_list_over_the_upload_limit_is_refused_before_download(self):
        files = [{"path": f"f/{i:05d}.bin", "size": 1} for i in range(30_000)]
        self.assertGreater(hybrid.encoded_size("org--Wide@aaaaaaaaaaaa", files, TRACKERS), MAX_UPLOAD_BYTES)
        with patch("pirateface.work.build.source.open_file") as open_file, self.assertRaises(WorkError) as error:
            build.build(_job(files), "key", TRACKERS)
        self.assertIn(TORRENT_OVERSIZE_MESSAGE, str(error.exception))
        open_file.assert_not_called()

    def test_same_size_files_with_known_sha256_are_refused_before_download(self):
        # The old estimate collapsed these files into one piece layer and let the list through.
        size = (1 << 18) + 1000
        unknown = [{"path": "a.gguf", "size": size}, {"path": "b.gguf", "size": size}]
        files = [
            {"path": "a.gguf", "size": size, "sha256": "a" * 64},
            {"path": "b.gguf", "size": size, "sha256": "b" * 64},
        ]
        old_size = hybrid.encoded_size("org--Wide@aaaaaaaaaaaa", unknown, TRACKERS)
        new_size = hybrid.encoded_size("org--Wide@aaaaaaaaaaaa", files, TRACKERS)
        self.assertGreater(new_size, old_size)
        with (
            patch("pirateface.seed.user.MAX_UPLOAD_BYTES", old_size),
            patch("pirateface.work.build.source.open_file") as open_file,
            self.assertRaises(WorkError) as error,
        ):
            build.build(_job(files), "key", TRACKERS, lease=self._lease())
        self.assertIn(TORRENT_OVERSIZE_MESSAGE, str(error.exception))
        open_file.assert_not_called()

    def test_a_list_under_the_limit_still_starts_the_download(self):
        files = [{"path": "model.gguf", "size": 5000}]

        def reached(*_args, **_kwargs):
            raise RuntimeError("reached the download")

        with (
            patch("pirateface.work.build.source.open_file", side_effect=reached),
            self.assertRaisesRegex(RuntimeError, "reached the download"),
        ):
            build.build(_job(files), "key", TRACKERS, lease=self._lease())

    def test_a_submission_body_over_the_limit_is_refused_before_download(self):
        # Long non-ASCII paths count as their JSON escapes in the manifest, so the body passes the
        # .torrent limit while crossing the submission limit.
        count = 13_500
        files = [{"path": f"{i:06d}_" + ("😀" * 20), "size": 0} for i in range(count)]
        self.assertLess(hybrid.encoded_size("org--Wide@aaaaaaaaaaaa", files, TRACKERS), MAX_UPLOAD_BYTES)
        self.assertLessEqual(len(files), MAX_SUBMIT_FILES)
        with patch("pirateface.work.build.source.open_file") as open_file, self.assertRaises(WorkError) as error:
            build.build(_job(files), "key", TRACKERS, lease=self._lease())
        self.assertIn(SUBMIT_OVERSIZE_MESSAGE, str(error.exception))
        self.assertNotIn(TORRENT_OVERSIZE_MESSAGE, str(error.exception))
        open_file.assert_not_called()

    def test_a_list_over_the_file_count_limit_is_refused_before_download(self):
        files = [{"path": name, "size": 0} for name in _short_names(MAX_SUBMIT_FILES + 1)]
        with patch("pirateface.work.build.source.open_file") as open_file, self.assertRaises(WorkError) as error:
            build.build(_job(files), "key", TRACKERS, lease=self._lease())
        self.assertIn(str(MAX_SUBMIT_FILES), str(error.exception))
        self.assertIn(str(MAX_SUBMIT_FILES + 1), str(error.exception))
        open_file.assert_not_called()

    def test_a_list_at_the_file_count_limit_is_not_refused_for_its_count(self):
        files = [{"path": name, "size": 0} for name in _short_names(MAX_SUBMIT_FILES)]

        def reached(*_args, **_kwargs):
            raise RuntimeError("reached the download")

        with (
            patch("pirateface.work.build.source.open_file", side_effect=reached),
            self.assertRaisesRegex(RuntimeError, "reached the download"),
        ):
            build.build(_job(files), "key", TRACKERS, lease=self._lease())

    def test_the_body_estimate_is_not_below_the_real_body_with_a_non_ascii_path(self):
        path = "/".join(["😀" * 20] * 4) + "/model.bin"
        content = b"hello torrent"
        files = [{"path": path, "size": len(content)}]
        job = _job(files)
        data, manifest, _v1 = self._build(job, {path: content})

        sent = {}

        def post(_path, _key, body, timeout=120):
            sent.update(body)
            return 200, {}

        site.complete("key", job["leaseId"], data, manifest, {}, post=post)
        real_body = len(json.dumps(sent).encode())

        # A limit one byte below the real body must refuse before reading any file: the estimate is
        # at least the real body, including the non-ASCII path as JSON escapes it on the wire.
        with (
            patch.object(build, "MAX_SUBMIT_BYTES", real_body - 1),
            patch("pirateface.work.build.source.open_file") as open_file,
            self.assertRaises(WorkError) as error,
        ):
            build.build(job, "key", TRACKERS, lease=self._lease())
        self.assertIn(SUBMIT_OVERSIZE_MESSAGE, str(error.exception))
        open_file.assert_not_called()

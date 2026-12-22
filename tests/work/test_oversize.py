"""A file list that cannot be uploaded is given back before any file is read.

The length is a lower bound from the file list alone: files of the same size share one piece layer.
A list whose bound is already over the limit is refused. A list at or under the limit must still be
hashed, because the real torrent can be larger when same-sized files differ. Refusing one that would
have fit is worse than hashing an oversized one and catching it afterwards.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface.config import MAX_UPLOAD_BYTES, TORRENT_OVERSIZE_MESSAGE
from pirateface.seed import hybrid
from pirateface.work import build, checkpoint
from pirateface.work.errors import WorkError

TRACKERS = ["udp://tracker.test:6969/announce"]


def _job(files):
    return {"repoId": "org/Wide", "revision": "a" * 40, "leaseId": "lease-1", "files": files}


class OversizeBeforeHashTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(checkpoint, "STATE_FILE", root / "work-lease.json"))

    def test_a_list_over_the_upload_limit_is_refused_before_download(self):
        files = [{"path": f"f/{i:05d}.bin", "size": 1} for i in range(30_000)]
        self.assertGreater(hybrid.encoded_size("org--Wide@aaaaaaaaaaaa", files, TRACKERS), MAX_UPLOAD_BYTES)
        with patch("pirateface.work.build.source.open_file") as open_file, self.assertRaises(WorkError) as error:
            build.build(_job(files), "key", TRACKERS)
        self.assertIn(TORRENT_OVERSIZE_MESSAGE, str(error.exception))
        open_file.assert_not_called()

    def test_a_list_under_the_limit_still_starts_the_download(self):
        files = [{"path": "model.gguf", "size": 5000}]

        def reached(*_args, **_kwargs):
            raise RuntimeError("reached the download")

        lease = Mock()
        lease.renew.return_value = 1
        with (
            patch("pirateface.work.build.source.open_file", side_effect=reached),
            self.assertRaisesRegex(RuntimeError, "reached the download"),
        ):
            build.build(_job(files), "key", TRACKERS, lease=lease)

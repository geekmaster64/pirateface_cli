"""Files pf replaces while another program looks at them.

What a mistake here costs: on Windows a virus scanner, or `pf status`, that has the file open for a moment stops a
download, or ends pf work and gives its job back.
"""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pirateface._internal import atomic


class OpenElsewhere(unittest.TestCase):
    def setUp(self):
        self.file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.json"
        self.file.write_bytes(b"old")

    def test_it_is_replaced_once_the_other_program_closes_it(self):
        other = self.file.open("rb")  # Windows refuses to replace it until this is closed; other systems do not
        self.addCleanup(other.close)
        closing = threading.Timer(0.3, other.close)
        closing.start()
        self.addCleanup(closing.join)
        atomic.write_bytes(self.file, b"new")
        self.assertEqual(self.file.read_bytes(), b"new")

    def test_a_refusal_that_passes_is_not_an_error(self):
        replace, refusals = Path.replace, [PermissionError("in use")] * 3

        def refused(path, target):
            if refusals:
                raise refusals.pop()
            return replace(path, target)

        with mock.patch.object(Path, "replace", refused):
            atomic.write_bytes(self.file, b"new")
        self.assertEqual(self.file.read_bytes(), b"new")

    def test_a_refusal_that_stays_is_one_and_leaves_the_old_file(self):
        always = mock.patch.object(Path, "replace", side_effect=PermissionError("in use"))
        with mock.patch.object(atomic, "REPLACE_SECONDS", 0.2), always, self.assertRaises(PermissionError):
            atomic.write_bytes(self.file, b"new")
        self.assertEqual([path.read_bytes() for path in self.file.parent.iterdir()], [b"old"])


if __name__ == "__main__":
    unittest.main()

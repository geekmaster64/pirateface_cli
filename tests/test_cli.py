"""A missing Windows C++ runtime gives an install hint instead of a traceback."""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

from pirateface import cli

VC_REDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
WINDOWS = {"sys.platform": "win32", "os.name": "nt"}
LINUX = {"sys.platform": "linux", "os.name": "posix"}


class WindowsLibtorrentImport(unittest.TestCase):
    def run_main(self, error, platform):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "platform", platform["sys.platform"]),
            mock.patch.object(os, "name", platform["os.name"]),
            mock.patch.object(cli, "_main", side_effect=error),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = None
            with self.assertRaises(SystemExit) as stopped:
                code = cli.main()
            return stopped.exception.code, code, out.getvalue(), err.getvalue()

    def test_windows_dll_failure_prints_the_runtime_link(self):
        error = ImportError(
            "DLL load failed while importing libtorrent: The specified module could not be found.",
            name="libtorrent",
        )
        code, returned, out, err = self.run_main(error, WINDOWS)
        self.assertEqual((code, returned, out), (1, None, ""))
        self.assertIn("Microsoft Visual C++ Redistributable (x64)", err)
        self.assertIn(VC_REDIST_URL, err)
        self.assertNotIn("Traceback", err)

    def test_windows_dll_failure_without_the_module_name_is_still_detected(self):
        error = ImportError("DLL load failed while importing libtorrent: The specified module could not be found.")
        code, returned, out, err = self.run_main(error, WINDOWS)
        self.assertEqual((code, returned, out), (1, None, ""))
        self.assertIn(VC_REDIST_URL, err)

    def test_other_platforms_keep_the_import_error(self):
        error = ImportError("DLL load failed while importing libtorrent", name="libtorrent")
        with self.assertRaises(ImportError) as caught:
            self.run_main(error, LINUX)
        self.assertIs(caught.exception, error)

    def test_unrelated_import_error_on_windows_is_unchanged(self):
        error = ImportError("No module named 'something_else'", name="something_else")
        with self.assertRaises(ImportError) as caught:
            self.run_main(error, WINDOWS)
        self.assertIs(caught.exception, error)


if __name__ == "__main__":
    unittest.main()

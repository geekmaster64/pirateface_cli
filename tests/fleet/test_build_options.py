"""pf seed --build and pf smart-seed --build pass hashing threads and HTTP connections through to pf work's step.

PYTHONPATH=src python -m unittest tests.fleet.test_build_options
"""

import argparse
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pirateface.cli import seed, smart_seed
from pirateface.fleet.builder import work_options


def _parser():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    seed.register(sub)
    smart_seed.register(sub)
    return parser


class BuildOptions(unittest.TestCase):
    def test_defaults_are_one_thread_and_four_connections(self):
        previous = os.environ.pop("PF_HASHING_THREADS", None)
        try:
            options = work_options(SimpleNamespace(), "lane")
        finally:
            if previous is not None:
                os.environ["PF_HASHING_THREADS"] = previous
        self.assertEqual(options.hashing_threads, 1)
        self.assertEqual(options.connections, 4)
        self.assertEqual(options.name, "lane")

    def test_flags_are_used(self):
        options = work_options(SimpleNamespace(hashing_threads=3, connections=8), "azure-build")
        self.assertEqual((options.hashing_threads, options.connections, options.name), (3, 8, "azure-build"))

    def test_env_sets_threads_when_the_flag_is_absent(self):
        with patch.dict(os.environ, {"PF_HASHING_THREADS": "2"}):
            options = work_options(SimpleNamespace(hashing_threads=None, connections=None), "lane")
        self.assertEqual(options.hashing_threads, 2)
        self.assertEqual(options.connections, 4)

    def test_seed_build_accepts_both_flags(self):
        args = _parser().parse_args(
            ["seed", "--budget", "0", "--build", "--hashing-threads", "4", "--connections", "8"]
        )
        options = work_options(args, "lane")
        self.assertEqual((options.hashing_threads, options.connections), (4, 8))

    def test_smart_seed_build_accepts_both_flags(self):
        args = _parser().parse_args(
            ["smart-seed", "--budget", "0", "--build", "--hashing-threads", "2", "--connections", "8"]
        )
        options = work_options(args, "lane")
        self.assertEqual((options.hashing_threads, options.connections), (2, 8))

    def test_connections_without_a_budget_is_refused(self):
        args = _parser().parse_args(["seed", "--connections", "8", "org/model"])
        with self.assertRaises(SystemExit) as raised:
            seed.run(args)
        self.assertIn("require --budget", str(raised.exception))

    def test_connections_without_build_is_refused(self):
        args = _parser().parse_args(["smart-seed", "--budget", "1G", "--connections", "8"])
        with self.assertRaises(SystemExit) as raised:
            smart_seed.run(args)
        self.assertIn("--connections requires --build", str(raised.exception))


if __name__ == "__main__":
    unittest.main()

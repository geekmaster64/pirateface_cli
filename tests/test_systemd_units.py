"""The systemd user units in systemd/ are well-formed and run the commands they name.

These check structure with the stdlib configparser so they pass on any platform, including CI runners
without systemd. `systemd-analyze verify` is the stronger check but also requires the command to exist
locally, so it is left to a manual step (docs/systemd.md) rather than a test.
"""

import configparser
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNITS = {
    "pirateface-smart-seed.service": "smart-seed",
    "pirateface-work.service": "work",
}


def _parse(name):
    # interpolation=None keeps the %h home specifier literal; optionxform keeps key case.
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(ROOT / "systemd" / name)
    return parser


class SystemdUnits(unittest.TestCase):
    def test_units_have_the_sections_and_keys(self):
        for name in UNITS:
            with self.subTest(unit=name):
                parser = _parse(name)
                self.assertIn("Unit", parser)
                self.assertIn("Service", parser)
                self.assertIn("Install", parser)
                self.assertEqual(parser["Service"]["Type"], "simple")
                self.assertEqual(parser["Service"]["Restart"], "on-failure")
                self.assertEqual(parser["Install"]["WantedBy"], "default.target")

    def test_units_run_the_named_command(self):
        for name, command in UNITS.items():
            with self.subTest(unit=name):
                parser = _parse(name)
                exec_start = parser["Service"]["ExecStart"]
                self.assertIn(f"pf {command}", exec_start)
                self.assertTrue(exec_start.startswith("%h/.local/bin/pf"))

    def test_units_read_the_optional_env_file(self):
        for name in UNITS:
            with self.subTest(unit=name):
                parser = _parse(name)
                self.assertEqual(parser["Service"]["EnvironmentFile"], "-%h/.config/pirateface/pf.env")


if __name__ == "__main__":
    unittest.main()

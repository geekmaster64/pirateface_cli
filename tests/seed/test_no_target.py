import unittest
from unittest.mock import patch

from pirateface.cli import main


class NoTarget(unittest.TestCase):
    def test_bare_seed_names_the_budget_and_starts_nothing(self):
        with (
            patch("sys.argv", ["pf", "seed"]),
            patch("pirateface.fleet.run") as fleet,
            self.assertRaises(SystemExit) as stop,
        ):
            main()
        fleet.assert_not_called()
        message = str(stop.exception.code)
        self.assertTrue(message.startswith("error: pf seed needs a disk budget or a model\n"))
        for command in ("pf seed --budget 100G", "pf seed --build", "pf seed author/model", "pf seed --help"):
            self.assertIn(command, message)

"""The first Smart Seeding plan is asked for again after a failure, as every later one is, instead of ending
pf seed --budget: on a supervised node each exit meant a restart, a recheck of everything held and the same
failing request again, so the held files were seeded only for the seconds in between.

    uv run --frozen python -m unittest tests.fleet.test_first_plan_retry -v
"""

import contextlib
import io
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from pirateface.fleet import plan, runner
from pirateface.fleet.store import Store


class _Stop(Exception):
    """Raised by the stubbed loop: the run got past the first plan."""


class FirstPlan(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.held = Store(self.dir)
        self.client = types.SimpleNamespace(resume=lambda held: None, handles={}, name="test client")
        self.args = types.SimpleNamespace(budget=10**9, build=False)
        self.plan = plan.Plan(budget_bytes=10**9, allocated_bytes=0, models=(), evict=())

    def run_seed(self, answers):
        sleeps, loop = [], mock.Mock(side_effect=_Stop)
        err = io.StringIO()
        with (
            mock.patch.object(runner.plan, "fetch", side_effect=answers) as fetch,
            mock.patch.object(runner.heartbeat, "send"),
            mock.patch.object(runner.heartbeat, "start"),
            mock.patch.object(runner, "_loop", loop),
            mock.patch.object(runner.time, "sleep", sleeps.append),
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(_Stop),
        ):
            runner._seed(self.args, self.dir, self.held, self.client, None, "n" * 32, None, None)
        return fetch, sleeps, loop, err.getvalue()

    def test_a_5xx_at_start_is_asked_again_not_an_exit(self):
        down = plan.Unavailable("the server answered 500 to the Smart Seeding plan request")
        fetch, sleeps, loop, err = self.run_seed([down, down, self.plan])
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(sleeps, [runner.BACKOFF_START, runner.BACKOFF_START * 2])
        self.assertIs(loop.call_args.args[3], self.plan)
        self.assertIn("what is held stays seeded. Asking again in 60 s.", err)

    def test_the_pause_stops_growing_at_the_cap(self):
        down = plan.Unavailable("could not reach the Smart Seeding plan: timed out")
        _, sleeps, _, _ = self.run_seed([down] * 8 + [self.plan])
        self.assertEqual(max(sleeps), runner.BACKOFF_CAP)
        self.assertEqual(sleeps[-1], runner.BACKOFF_CAP)

    def test_a_plan_at_once_does_not_wait(self):
        _, sleeps, loop, err = self.run_seed([self.plan])
        self.assertEqual(sleeps, [])
        self.assertEqual(err, "")
        loop.assert_called_once()


if __name__ == "__main__":
    unittest.main()

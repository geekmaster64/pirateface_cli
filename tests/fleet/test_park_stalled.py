"""A planned model that keeps stalling must not hold the budget the rest of the plan needs.

    uv run --frozen python -m unittest tests.fleet.test_park_stalled -v

Seen on a node: the plan's top model was a 287 GB repo with no seeders that could only come from the web
seed, which was rate-limited. Every cycle its fetch stalled with nothing added, and decide() still reserved
the bytes its missing files need, so every other planned file was skipped for lack of budget.

Stalls (pure, clock supplied) parks a model after N passes in a row in which its fetch downloaded nothing; decide()
passes over parked models: their missing files are neither fetched nor reserved, their unfinished files may go
for other files, and their finished files stay.

What a mistake in this file costs: a node idling on one unreachable model (too eager to keep it), a model that is
downloading slowly being dropped from the plan (too eager to park it), or a network outage parking every model for
hours (counting failures that were never the model's).
"""

import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface import config
from pirateface.fleet import runner
from pirateface.fleet.apply import FetchJob, Stalls, decide
from pirateface.fleet.download import FetchError
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import HeldFile, Store, file_path


def model(name, size):
    return PlanModel(name, name, "", (PlanFile("weights", name, size, 0, 0),))


def on_disk(root, entry, size):
    target = file_path(root, entry)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x" * size)
    return entry


def never(*_args):
    raise AssertionError("asked whether pf is online when the pass already said so")


class StallsParkAfterRepeatedNoProgress(unittest.TestCase):
    def test_parks_after_the_limit_and_not_before(self):
        stalls = Stalls(3, 100)
        self.assertIsNone(stalls.record("a", False, 0))
        self.assertIsNone(stalls.record("a", False, 10))
        self.assertEqual(stalls.record("a", False, 20), 120)
        self.assertEqual(stalls.parked(50), {"a": 120})
        self.assertEqual(stalls.parked(120), {})

    def test_progress_resets_the_count(self):
        stalls = Stalls(3, 100)
        stalls.record("a", False, 0)
        stalls.record("a", False, 1)
        stalls.record("a", True, 2)
        self.assertIsNone(stalls.record("a", False, 3))
        self.assertIsNone(stalls.record("a", False, 4))
        self.assertEqual(stalls.parked(5), {})

    def test_one_more_failure_after_the_park_parks_it_again(self):
        stalls = Stalls(3, 100)
        for t in (0, 1, 2):
            stalls.record("a", False, t)
        self.assertEqual(stalls.record("a", False, 200), 300)

    def test_models_are_counted_separately(self):
        stalls = Stalls(2, 100)
        stalls.record("a", False, 0)
        stalls.record("b", False, 0)
        stalls.record("a", False, 1)
        self.assertEqual(set(stalls.parked(2)), {"a"})

    def test_zero_turns_parking_off(self):
        stalls = Stalls(0, 100)
        for t in range(10):
            self.assertIsNone(stalls.record("a", False, t))
        self.assertEqual(stalls.parked(10), {})


class AnOutageParksNothing(unittest.TestCase):
    """The review's simulation: three planned models, the network goes away, every fetch fails. On the old rule all
    three were parked on the third pass, about three minutes in, and stayed parked for six hours."""

    def test_three_offline_passes_park_nothing(self):
        stalls = Stalls(3, 6 * 3600)
        for t in (0, 60, 120, 180, 240):
            parked, counted = stalls.record_pass([("a", False), ("b", False), ("c", False)], lambda: False, t)
            self.assertEqual((parked, counted), ({}, False))
        self.assertEqual(stalls.parked(300), {})

    def test_the_outage_leaves_no_count_behind(self):
        stalls = Stalls(3, 100)
        for t in range(5):
            stalls.record_pass([("a", False)], lambda: False, t)
        stalls.record_pass([("a", False)], lambda: True, 10)
        stalls.record_pass([("a", False)], lambda: True, 11)
        self.assertEqual(stalls.parked(12), {})  # two counted failures, not seven

    def test_online_and_nothing_arrives_counts(self):
        stalls = Stalls(3, 100)
        for t in (0, 1):
            self.assertEqual(stalls.record_pass([("a", False)], lambda: True, t), ({}, True))
        self.assertEqual(stalls.record_pass([("a", False)], lambda: True, 2), ({"a": 102}, True))

    def test_another_model_downloading_counts_without_asking(self):
        stalls = Stalls(1, 100)
        parked, counted = stalls.record_pass([("a", False), ("b", True)], never, 0)
        self.assertEqual((parked, counted), ({"a": 100}, True))

    def test_a_pass_with_no_failure_does_not_ask(self):
        stalls = Stalls(1, 100)
        self.assertEqual(stalls.record_pass([("a", True)], never, 0), ({}, True))
        self.assertEqual(stalls.record_pass([], never, 0), ({}, False))


class ParkSettingsFromTheEnvironment(unittest.TestCase):
    def count(self, raw):
        env = {} if raw is None else {"PF_STALL_PARK_AFTER": raw}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(config, "_TIMEOUT_ERROR", None):
            if raw is None:
                os.environ.pop("PF_STALL_PARK_AFTER", None)
            return config._count("PF_STALL_PARK_AFTER", 3), config._TIMEOUT_ERROR

    def test_unset_is_the_default(self):
        self.assertEqual(self.count(None), (3, None))

    def test_zero_is_kept_so_parking_can_be_turned_off(self):
        self.assertEqual(self.count("0"), (0, None))

    def test_a_bad_value_falls_back_and_is_reported_not_raised(self):
        for raw in ("x", "-1", "2.5"):
            value, error = self.count(raw)
            self.assertEqual(value, 3)
            self.assertIn("PF_STALL_PARK_AFTER", error)


class DecidePassesOverParkedModels(unittest.TestCase):
    def test_a_parked_model_frees_its_reserve_for_the_next(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())
            stuck = decide(plan, [], 10, root)
            self.assertEqual([job.model.repo_id for job in stuck.jobs], ["big"])
            freed = decide(plan, [], 10, root, parked={"big": 999})
            self.assertEqual([job.model.repo_id for job in freed.jobs], ["small"])

    def test_a_parked_models_file_that_was_whole_stays(self):
        # A held file that failed one check, maybe only because it could not be read, is a partial without full_bytes.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            was_whole = on_disk(root, HeldFile("weights", "big", "big", "big", "big", 10, partial=True), 10)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())  # the plan names nothing to evict
            parked = decide(plan, [was_whole], 10, root, parked={"big": 999})
            self.assertEqual((parked.evictions, parked.jobs), ([], []))

    def test_a_parked_models_short_download_goes_too(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            short = HeldFile("weights", "big", "big", "big", "big", 0, partial=True, full_bytes=10, stalled=True)
            short = on_disk(root, short, 6)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())
            parked = decide(plan, [short], 10, root, incomplete={("big", "weights")}, parked={"big": 999})
            self.assertEqual(parked.evictions, [short])

    def test_an_unchecked_download_of_a_parked_model_stays(self):
        # pf could not check it, so it may be whole: the same caution decide() applies to any unfinished download
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            unchecked = HeldFile("weights", "big", "big", "big", "big", 0, partial=True, full_bytes=10, stalled=True)
            unchecked = on_disk(root, unchecked, 6)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())
            parked = decide(plan, [unchecked], 10, root, parked={"big": 999})
            self.assertEqual(parked.evictions, [])

    def test_a_parked_models_finished_file_stays(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            two = PlanModel("big", "big", "", (PlanFile("a", "a", 6, 0, 0), PlanFile("b", "b", 6, 0, 0)))
            done = on_disk(root, HeldFile("a", "a", "big", "big", "big", 6), 6)
            plan = Plan(10, 20, (two, model("small", 5)), ())
            parked = decide(plan, [done], 10, root, parked={"big": 999})
            self.assertEqual(parked.evictions, [])
            self.assertEqual(parked.jobs, [])  # small needs 5, only 4 are left, and the finished file is kept

    def test_no_parked_argument_is_the_old_behaviour(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())
            self.assertEqual(decide(plan, [], 10, root).jobs, decide(plan, [], 10, root, parked={}).jobs)


class _Handle:
    def __init__(self, downloaded):
        self.downloaded = downloaded

    def status(self):
        return SimpleNamespace(all_time_download=self.downloaded)


class _Client:
    """A client whose fetch fails after `arrived` bytes came in, having reserved the files' whole size on disk."""

    downloads = 4

    def __init__(self, fleet_dir, arrived):
        self.fleet_dir, self.arrived = fleet_dir, arrived
        self.handles = {}

    def fetching(self, model, files, _sharing, started):
        yield False
        self.handles[model.infohash] = handle = _Handle(0)
        started("big", files)
        for file in files:  # reserved up front, as libtorrent and qBittorrent do: blocks on disk, no payload
            target = Path(self.fleet_dir) / model.infohash / "big" / file.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"\0" * file.size_bytes)
        handle.downloaded += self.arrived
        raise FetchError(f"{model.repo_id}: the swarm stalled")

    def release(self, infohash):
        self.handles.pop(infohash, None)


class ProgressIsDownloadedBytes(unittest.TestCase):
    def fetch(self, arrived):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            big = model("big", 4096)
            client = _Client(root, arrived)
            with mock.patch("builtins.print"):
                return runner._fetch_all([FetchJob(big, big.files)], Store(root), client)[0][1]

    def test_space_reserved_on_disk_is_not_progress(self):
        self.assertFalse(self.fetch(0))

    def test_any_downloaded_byte_is_progress(self):
        self.assertTrue(self.fetch(1))  # no fixed threshold: a model of many small files may add little per try

    def test_a_slow_model_that_gets_nothing_in_its_last_attempt_did_not_fail(self):
        class Client:
            downloads = 4

            def __init__(self):
                self.handles, self.attempts = {"slow": _Handle(0)}, []

            def release(self, infohash):
                pass

            def fetching(self, model, files, _sharing, started):
                self.attempts.append(model.repo_id)
                if self.attempts.count("slow") == 1:
                    if model.repo_id == "slow":
                        self.handles["slow"].downloaded += 1
                    yield model.repo_id == "slow"  # slow beside the other one: it is stopped, and goes on alone
                if model.repo_id == "slow":
                    raise FetchError("slow: stalled")
                return model.repo_id, files

        with tempfile.TemporaryDirectory() as directory:
            jobs = [FetchJob(model(name, 1), model(name, 1).files) for name in ("slow", "other")]
            client = Client()
            with mock.patch("builtins.print"), mock.patch.object(runner, "FETCH_STEP_SECONDS", 0):
                outcomes = runner._fetch_all(jobs, Store(Path(directory)), client)
        self.assertEqual(client.attempts, ["slow", "other", "slow"])
        self.assertEqual({model.repo_id: progressed for model, progressed in outcomes}, {"slow": True, "other": True})

    def test_a_handle_that_is_gone_reads_as_nothing(self):
        self.assertEqual(runner._downloaded(SimpleNamespace(handles={}), "x"), 0)


class OnlineMeansBothAnswer(unittest.TestCase):
    def online(self, *answers):
        calls = iter(answers)

        def request(url, timeout, method=None):
            answer = next(calls)
            if isinstance(answer, Exception):
                raise answer
            return mock.MagicMock()

        with mock.patch.object(runner, "request", request):
            return runner._online()

    def test_both_answer(self):
        self.assertTrue(self.online("ok", "ok"))

    def test_a_refusal_is_an_answer(self):
        refused = urllib.error.HTTPError("https://huggingface.co/", 429, "Too Many Requests", {}, None)
        self.assertTrue(self.online("ok", refused))

    def test_a_server_error_is_offline(self):
        for code in (500, 503, 522):
            down = urllib.error.HTTPError("https://huggingface.co/", code, "down", {}, None)
            self.assertFalse(self.online(down, "ok"))
            self.assertFalse(self.online("ok", down))

    def test_no_connection_is_offline(self):
        self.assertFalse(self.online(urllib.error.URLError("no route"), "ok"))
        self.assertFalse(self.online("ok", TimeoutError()))


class CountStallsInTheRunner(unittest.TestCase):
    def setUp(self):
        self.stalls = Stalls(1, 100)
        patcher = mock.patch.object(runner, "_STALLS", self.stalls)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_offline_parks_nothing_and_says_so(self):
        with mock.patch.object(runner, "_online", return_value=False), mock.patch("builtins.print") as said:
            runner._count_stalls([(model("big", 10), False)])
        self.assertEqual(self.stalls.parked(0), {})
        self.assertIn("did not answer", said.call_args.args[0])

    def test_with_parking_off_nothing_is_asked_or_said(self):
        self.stalls.after = 0
        with mock.patch.object(runner, "_online", never), mock.patch("builtins.print") as said:
            runner._count_stalls([(model("big", 10), False)])
        said.assert_not_called()

    def test_online_parks_and_says_until_when(self):
        with mock.patch.object(runner, "_online", return_value=True), mock.patch("builtins.print") as said:
            runner._count_stalls([(model("big", 10), False)])
        self.assertIn("big", self.stalls.parked(0))
        self.assertIn("parked until", said.call_args.args[0])

    def test_a_model_that_never_arrives_makes_way_for_the_next_one(self):
        class Client:
            downloads = 4

            def __init__(self, root):
                self.root, self.handles, self.asked = root, {}, []

            def keep_seeding(self, held):
                pass

            def release(self, infohash):
                pass

            def fetching(self, model, files, _sharing, started):
                yield False
                self.asked.append(model.repo_id)
                if model.repo_id == "big":
                    raise FetchError("big: no peer sent the file list in time")
                started(model.repo_id, files)
                for file in files:
                    on_disk(self.root, HeldFile(file.path, "", model.infohash, "", model.repo_id, 0), file.size_bytes)
                return model.repo_id, files

        self.stalls.after = 2
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client, held = Client(root), Store(root)
            plan = Plan(10, 15, (model("big", 10), model("small", 5)), ())  # room for one of them
            with mock.patch.object(runner, "_online", return_value=True), mock.patch("builtins.print"):
                for _ in range(3):
                    runner._apply(10, plan, root, held, client)
            self.assertEqual(client.asked, ["big", "big", "small"])
            self.assertEqual([(entry.repo_id, entry.partial) for entry in held.entries], [("small", False)])


if __name__ == "__main__":
    unittest.main()

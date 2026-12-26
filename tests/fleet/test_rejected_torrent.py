"""A torrent libtorrent rejects is not fetched again this run. A stall is, until parking sets it aside."""

import errno
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface.client.torrent.helpers import _torrent_error
from pirateface.fleet import apply, download, runner
from pirateface.fleet.apply import Stalls, decide
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import Store
from tests.fleet.local_site import LocalSite
from tests.fleet.test_parallel_downloads import Case, _files


def _file():
    return PlanFile("a.bin", "ab" * 32, 10, 0, 0)


def _model(repo, infohash):
    return PlanModel(repo, infohash, "low_seeders", (_file(),))


class _Handle:
    def prioritize_files(self, _priorities):
        pass

    def prioritize_pieces(self, _priorities):
        pass

    def file_progress(self, _granularity):
        return [0]

    def status(self):
        return SimpleNamespace(state=lt.torrent_status.downloading)


class _Torrent:
    def num_files(self):
        return 1

    def num_pieces(self):
        return 1

    def name(self):
        return "model"

    def files(self):
        return SimpleNamespace(file_size=lambda _index: 10)


def _error(cause):
    with tempfile.TemporaryDirectory() as fleet:
        return download._stall_error(
            _model("org/bad", "cd" * 20), Path(fleet), _Handle(), _Torrent(), [(_file(), 0)], cause
        )


class RejectedFlag(unittest.TestCase):
    def test_a_torrent_error_is_not_retried_and_a_stall_is(self):
        refused = _error(RuntimeError("torrent error: v1 and v2 hashes do not describe the same data"))
        stalled = _error(TimeoutError("stalled for 60s"))
        self.assertTrue(refused.rejected)
        self.assertFalse(stalled.rejected)
        self.assertIn("0 of 1 files are on disk", str(refused))

    def test_a_storage_error_is_retriable_and_a_permanent_rejection_is_not(self):
        retriable = [
            RuntimeError("torrent error: No space left on device"),
            RuntimeError("torrent error: Permission denied"),
            RuntimeError("torrent error: Input/output error"),
            RuntimeError("torrent error: Read-only file system"),
            _torrent_error(lt.error_code(errno.ENOSPC, lt.system_category())),
            _torrent_error(lt.error_code(errno.EACCES, lt.system_category())),
        ]
        for cause in retriable:
            self.assertFalse(_error(cause).rejected, cause)
        permanent = [
            RuntimeError("torrent error: v1 and v2 hashes do not describe the same data"),
            RuntimeError("torrent error: mismatching info-hash"),
            RuntimeError("torrent error: missing or invalid 'info' section in torrent file"),
            _torrent_error(lt.error_code(217, lt.libtorrent_category())),
        ]
        for cause in permanent:
            self.assertTrue(_error(cause).rejected, cause)

    def test_a_rejected_infohash_is_skipped_on_the_next_plan_and_a_stall_is_not(self):
        bad, stall, good = "aa" * 20, "bb" * 20, "cc" * 20
        jobs = [
            apply.FetchJob(_model("org/bad", bad), (_file(),)),
            apply.FetchJob(_model("org/bad", bad), (_file(),)),
            apply.FetchJob(_model("org/stall", stall), (_file(),)),
            apply.FetchJob(_model("org/good", good), (_file(),)),
        ]
        calls = []

        def fetching(model, _files, _sharing, _started):
            yield from ()
            calls.append(model.repo_id)
            if model.repo_id == "org/bad":
                raise _error(RuntimeError("torrent error: v1 and v2 hashes do not describe the same data"))
            if model.repo_id == "org/stall":
                raise _error(TimeoutError("stalled for 60s"))
            return "model", ()

        client = SimpleNamespace(downloads=4, fetching=fetching, release=lambda _infohash: None, handles={})
        rejected = set()
        with tempfile.TemporaryDirectory() as fleet:
            held = Store(Path(fleet))
            out = StringIO()
            with redirect_stdout(out):
                runner._fetch_all(jobs, held, client, rejected=rejected)
            self.assertEqual(calls, ["org/bad", "org/stall", "org/good"])
            self.assertEqual(rejected, {bad})
            self.assertIn("will not be tried again this run", out.getvalue())
            self.assertIn("asking again later", out.getvalue())
            calls.clear()
            with redirect_stdout(StringIO()):
                runner._fetch_all(jobs, held, client, rejected=rejected)
        self.assertEqual(calls, ["org/stall", "org/good"])


class _PlanClient:
    downloads = 4

    def __init__(self, refuse):
        self.refuse = refuse
        self.asked = []
        self.handles = {}

    def keep_seeding(self, _held):
        pass

    def release(self, _infohash):
        pass

    def fetching(self, model, _files, _sharing, _started):
        yield False
        self.asked.append(model.repo_id)
        if model.infohash == self.refuse:
            cause = (
                RuntimeError("torrent error: v1 and v2 hashes do not describe the same data")
                if self.refuse == "bad"
                else TimeoutError("stalled for 60s")
            )
            raise _error(cause)
        return model.repo_id, ()


class RejectedDoesNotPark(unittest.TestCase):
    """Parking is for a stall that may clear. A torrent error is left out of that count, and out of the budget."""

    def _two_plans(self, infohash, repo):
        """Two passes over a plan whose budget fits one model. One empty fetch parks a stall."""
        stalls = Stalls(1, 100)
        client = _PlanClient(infohash)
        rejected = set()
        plan = Plan(10, 20, (_model(repo, infohash), _model("org/next", "next")), ())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            held = Store(root)
            with (
                mock.patch.object(runner, "_STALLS", stalls),
                mock.patch.object(runner, "_online", return_value=True),
                redirect_stdout(StringIO()),
            ):
                runner._apply(10, plan, root, held, client, rejected=rejected)
                runner._apply(10, plan, root, held, client, rejected=rejected)
        return client.asked, rejected, stalls.parked(0)

    def test_a_torrent_error_frees_the_budget_and_is_not_parked(self):
        asked, rejected, parked = self._two_plans("bad", "org/bad")
        self.assertEqual(asked, ["org/bad", "org/next"])
        self.assertEqual(rejected, {"bad"})
        self.assertEqual(parked, {})

    def test_a_stall_is_asked_again_until_it_is_parked(self):
        asked, rejected, parked = self._two_plans("stall", "org/stall")
        self.assertEqual(asked, ["org/stall", "org/next"])
        self.assertEqual(rejected, set())
        self.assertIn("stall", parked)

    def test_a_rejected_model_frees_its_reserve_for_the_next(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = Plan(10, 20, (_model("org/bad", "bad"), _model("org/next", "next")), ())
            held_back = decide(plan, [], 10, root)
            self.assertEqual([job.model.repo_id for job in held_back.jobs], ["org/bad"])
            freed = decide(plan, [], 10, root, rejected={"bad"})
            self.assertEqual([job.model.repo_id for job in freed.jobs], ["org/next"])

    def test_a_stall_still_holds_the_budget_until_it_is_parked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = Plan(10, 20, (_model("org/stall", "stall"), _model("org/next", "next")), ())
            # A stall is not rejected: the next plan still reserves it, and parking is what frees that reserve.
            still = decide(plan, [], 10, root, rejected=set())
            self.assertEqual([job.model.repo_id for job in still.jobs], ["org/stall"])
            parked = decide(plan, [], 10, root, parked={"stall": 999})
            self.assertEqual([job.model.repo_id for job in parked.jobs], ["org/next"])


class RejectedTorrent(Case):
    def test_a_rejected_torrent_is_not_fetched_on_the_next_plan(self):
        site = LocalSite(
            self, {"org/broken": _files(1), "org/good": _files(3), "org/stall": _files(2)}, slow={"org/stall": 0}
        )
        setup = """
from pirateface.fleet import download as fleet_download
watch = fleet_download.watch_download
def watch_download(h, ti, *args, **kwargs):
    if ti.name() == "model-0":
        raise RuntimeError("torrent error: v1 and v2 hashes do not describe the same data")
    return watch(h, ti, *args, **kwargs)
fleet_download.watch_download = watch_download
"""
        self.start(site, poll=1, setup=setup, environ={"PF_STALL_TIMEOUT": "2"})
        self.until(lambda: "org/good" in site.held() and site.plans >= 3, "a later plan, with the good model kept")
        shown = self.shown()
        self.assertEqual(shown.count("torrent error:"), 1)
        self.assertEqual(shown.count("will not be tried again this run"), 1)
        self.assertGreaterEqual(shown.count("org/stall: stalled for 2s"), 2)
        self.assertIn("asking again later", shown)
        self.assertNotIn("org/broken", shown[shown.index("will not be tried again this run") :])

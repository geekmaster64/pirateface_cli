"""pf work --seed, driven through run() with a scripted site: what is kept on disk and what is not. No network."""

import base64
import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import libtorrent as lt

from pirateface import cli
from pirateface.client import alerts
from pirateface.fleet import account, builder, hash_trees, heartbeat, store
from pirateface.fleet import plan as smart_plan
from pirateface.fleet import runner as fleet
from pirateface.fleet.apply import decide
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.seed import user
from pirateface.work import checkpoint, hf_file, keep, runner, site, state
from pirateface.work.errors import WorkUnreachable
from tests.fleet.local_site import listening_session

MIB = 1 << 20


class SeedWhatIsBuilt(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.fleet = root / "fleet"
        resume = keep._resume_held

        def resume_and_check(fleet_dir, held, handles):
            """libtorrent has the held files open while it checks them, and Windows lets no other take their place."""
            resume(fleet_dir, held, handles)
            while any(fleet._checking(handle) for handle in handles.values()):
                time.sleep(0.01)

        self.session = listening_session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False})
        alerts.start_pump(self.session, False)  # it answers the save at each stop
        self.addCleanup(alerts.stop_pump)
        for target, name, value in (
            (checkpoint, "STATE_FILE", root / "work-lease.json"),
            (user, "YES", True),
            (site, "request", self.site),
            (hf_file, "Download", self.hugging_face),
            (hf_file, "ensure_public_repo", Mock()),
            (keep, "_resume_held", resume_and_check),
            (heartbeat, "send", Mock()),
            (heartbeat, "start", Mock()),
            (account, "start", Mock()),
            (account, "_get_session", lambda: self.session),
            (hash_trees, "_get_session", lambda: self.session),
        ):
            self.enterContext(patch.object(target, name, value))
        for name in ("download", "torrent_file", "torrent_status"):
            self.enterContext(patch(f"pirateface.fleet.download.api.{name}", return_value=None))
        self.enterContext(patch("pirateface.fleet.download.api.TRACKERS", ()))
        env = {"PIRATEFACE_KEY": "pfct_" + "0" * 32, "PF_NO_BLOCK_PROOFS": "1"}
        self.enterContext(patch.dict(os.environ, env))
        self.asked = []  # the lease requests
        self.data = {"a": b"a" * 600001, "dir/b": b"b" * 32768, "empty": b""}
        self.offline, self.renewal, self.submitted, self.answer = (
            None,
            200,
            [],
            (200, {"ok": True, "status": "approved"}),
        )

    def site(self, path, key, body, timeout=120):
        if path == "/api/work/complete":
            self.submitted.append(base64.b64decode(body["torrent"]))
            return self.answer
        self.asked.append(body)
        if "leaseId" in body:
            return self.renewal, {"ok": True}
        files = [{"path": p, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for p, d in self.data.items()]
        return 200, {"repoId": self.repo, "revision": "abc123", "leaseId": "job", "files": files}

    def hugging_face(self, url, headers, path, offset, size, connections):
        if path == self.offline:
            raise WorkUnreachable("offline")
        return (chunk for chunk in [self.data[path][offset:]] if chunk)

    def work(self, repo="org/model", budget=100 * MIB, threads=1, seed=True):
        """One pf work --once run."""
        self.repo = repo
        args = SimpleNamespace(
            name=None, once=True, idle=1, max_size=None, max_download_rate=None, connections=1, hashing_threads=threads
        )
        args.clear_progress, args.yes = False, True
        args.seed, args.budget, args.dir = seed, budget, str(self.fleet)
        return runner.run(args, trackers_of=lambda key: ["https://t.invalid/a"])

    def smart_seed(self, *plans, budget=100 * MIB, build=True, max_size=None):
        """pf smart-seed through these plans, one turn of building after each, then Ctrl-C."""
        self.repo = "org/model"
        args = SimpleNamespace(budget=budget, dir=str(self.fleet), build=build, max_down=None, max_up=None)
        args.max_size = max_size
        args.stats_dir, args.unrecorded, args.name = None, "delete", None
        wait = builder.Builder.wait

        def with_a_turn(running, seconds):
            """The interval is so short that one step of the Windows clock can end it before anything is built."""
            before = running.ready
            for _ in range(10):
                wait(running, seconds)
                if running.ready != before or before > time.monotonic():
                    break

        # The first answer is applied twice: at the start, and again when the next one is asked for.
        with (
            patch.object(builder.Builder, "wait", with_a_turn),
            patch.object(smart_plan, "fetch", side_effect=[plans[0], *plans, KeyboardInterrupt]) as fetch,
            patch.object(fleet, "POLL_SECONDS", 0.0001),
            self.assertRaises(KeyboardInterrupt),
        ):
            fleet.run(args)
        self.assertEqual({call.args[0] for call in fetch.call_args_list}, {budget})

    def held(self):
        """{(repo, path): bytes on disk} of what the manifest names."""
        held = store.Store(self.fleet)
        held.load()
        self.assertEqual(store.unrecorded(self.fleet, held.entries), [])
        return {(e.repo_id, e.path): store.file_path(self.fleet, e).read_bytes() for e in held.entries}

    def expected(self, repo="org/model"):
        return {(repo, path): data for path, data in self.data.items()}

    def test_kept_files_match_and_the_torrent_does_not_change(self):
        self.work(seed=False)
        for threads in (1, 3):
            self.work(threads=threads)
            self.assertEqual(self.held(), self.expected())
        self.assertEqual(len(set(self.submitted)), 1)

    def test_a_full_budget_keeps_what_was_built_before(self):
        self.work("org/first")
        self.work("org/second", budget=MIB)
        self.assertEqual((len(self.submitted), self.held()), (2, self.expected("org/first")))
        held = store.Store(self.fleet)
        held.load()
        built = store.built_here(self.fleet, held.entries)
        wanted = PlanModel("org/new", "f" * 40, "", (PlanFile("x", "", MIB // 2, 0, 9),))
        plan = Plan(MIB, MIB, (wanted,), tuple(built))
        self.assertTrue(decide(plan, held.entries, MIB, self.fleet).evictions)
        self.assertEqual(decide(plan, held.entries, MIB, self.fleet, built).evictions, [])

    def test_a_refused_job_leaves_nothing(self):
        self.answer = 422, {"error": "no"}
        self.assertEqual(self.work(), 1)
        self.assertEqual(self.held(), {})

    def test_a_resumed_job_is_kept_only_when_its_bytes_are_on_disk(self):
        for damaged in (True, False):
            with self.subTest(damaged=damaged):
                self.offline = "dir/b"
                with self.assertRaises(SystemExit):
                    self.work()
                if damaged:
                    next((self.fleet / keep.STAGE).rglob("a")).write_bytes(b"short")
                self.offline = None
                self.work()
                self.assertEqual(self.held(), {} if damaged else self.expected())

    def test_submitted_files_are_deleted_only_on_a_plain_refusal(self):
        """The first answer is lost. Then the lease is gone, or the resubmission is refused, or another job comes."""
        for repo, lease, saved in (("org/model", 410, True), ("org/model", 200, True), ("org/next", 200, False)):
            with self.subTest(repo=repo, lease=lease):
                self.answer, self.renewal = (0, None), 200
                with self.assertRaises(SystemExit):
                    self.work()
                if not saved:
                    state.clear(files=True)
                self.answer, self.renewal = (422, {"error": "no"}), lease
                self.assertEqual(self.work(repo), 1)
                self.assertEqual(self.held(), self.expected())
                shutil.rmtree(self.fleet)
                state.clear(files=True)

    def test_a_held_copy_that_is_not_verified_does_not_replace_the_new_one(self):
        self.work()
        next(self.fleet.rglob("a")).write_bytes(b"x" * len(self.data["a"]))
        with patch.object(keep, "_checked", return_value={}):
            self.work()
        self.assertEqual(self.held(), self.expected())

    def test_a_run_stopped_after_the_site_accepted_is_finished_by_the_next(self):
        with patch.object(keep.Keeper, "_move_in", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.work()
        self.answer = 422, {"error": "the next job is refused"}
        self.work("org/next")
        self.assertEqual(self.held(), self.expected())
        self.assertEqual(json.loads((self.fleet / "state.json").read_text())["entries"][0]["repo_id"], "org/model")

    def test_a_start_without_build_moves_in_a_submitted_model_only_when_it_is_listed(self):
        with patch.object(keep.Keeper, "_move_in", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.work()
        listed = {"infohash": str(lt.torrent_info(self.submitted[0]).info_hashes().v1), "status": "approved"}
        for record, held in ((None, {}), (listed, self.expected())):
            with patch.object(keep.api, "torrent_status", return_value=record):
                self.smart_seed(Plan(MIB, 0, (), ()), build=False)  # with --unrecorded delete
            self.assertEqual(len(list(self.fleet.rglob("a"))), 1)
            saved = store.Store(self.fleet)
            saved.load()
            self.assertEqual({(e.repo_id, e.path) for e in saved.entries}, set(held))
        self.assertEqual(self.held(), self.expected())

    def test_smart_seed_builds_with_build_and_never_removes_it_without(self):
        nothing = Plan(MIB, 0, (), ())
        self.smart_seed(nothing, build=False)
        self.assertEqual(self.asked, [])
        self.smart_seed(nothing)
        self.assertEqual(self.held(), self.expected())
        self.assertRegex(self.asked[0]["name"], r"^seed-[0-9a-f]{8}$")
        self.assertEqual(self.asked[0]["maxBytes"], 25 * MIB - builder.api.MAX_TORRENT_BYTES)
        infohash = str(lt.torrent_info(self.submitted[0]).info_hashes().v1)
        wanted = PlanModel("org/new", "f" * 40, "", (PlanFile("x", "", 100 * MIB, 0, 9),))
        self.smart_seed(Plan(MIB, MIB, (wanted,), (infohash,)), build=False)
        self.assertEqual(self.held(), self.expected())

    def test_budget_zero_builds_without_a_plan_and_leaves_the_directory_alone(self):
        self.smart_seed(Plan(MIB, 0, (), ()))
        before = self.held()
        self.assertEqual(before, self.expected())
        self.data = {"a": b"c" * 600001, "b": b"d" * 600001}
        args = SimpleNamespace(budget=0, dir=str(self.fleet), build=True, max_size=None, max_down=None, max_up=None)
        args.stats_dir, args.unrecorded, args.name = None, None, None
        turn = builder.Builder._turn

        def once(running):
            turn(running)
            raise KeyboardInterrupt

        self.repo = "org/next"
        with (
            patch.object(smart_plan, "fetch") as fetch,
            patch.object(builder.Builder, "_turn", once),
            self.assertRaises(KeyboardInterrupt),
        ):
            fleet.run(args)
        fetch.assert_not_called()
        self.assertEqual(len(self.submitted), 2)
        self.assertEqual(self.held(), before)
        self.assertEqual(len(list(self.fleet.rglob("*.torrent"))), 1)

    def test_budget_zero_drops_a_deleted_file_while_it_does_not_build(self):
        self.smart_seed(Plan(MIB, 0, (), ()))
        args = SimpleNamespace(budget=0, dir=str(self.fleet), build=True, max_size=None, max_down=None, max_up=None)
        args.stats_dir, args.unrecorded, args.name = None, None, None
        turns = iter([next(self.fleet.rglob("a")).unlink])
        with (
            patch.object(builder.Builder, "wait", lambda *_: next(turns, Mock(side_effect=KeyboardInterrupt))()),
            self.assertRaises(KeyboardInterrupt),
        ):
            fleet.run(args)
        self.assertNotIn(("org/model", "a"), self.held())

    def test_budget_zero_needs_build(self):
        for command in ("seed", "smart-seed"):
            with patch("sys.argv", ["pf", command, "--budget", "0"]), self.assertRaisesRegex(SystemExit, "--build"):
                cli.main()

    def test_a_full_directory_loses_nothing_to_builds(self):
        """Files that were downloaded fill the budget. The plan names all of them for eviction, and a new small file."""
        held = store.Store(self.fleet)
        for n in range(4):
            entry = store.HeldFile("f", "", f"{n + 1}" * 40, "org/old", "old", 5 * MIB)
            store.file_path(self.fleet, entry).parent.mkdir(parents=True)
            store.file_path(self.fleet, entry).write_bytes(bytes(5 * MIB))
            held.entries.append(entry)
        held.save()
        small = PlanModel("org/new", "f" * 40, "", (PlanFile("x", "", MIB, 0, 9),))
        plan = Plan(MIB, MIB, (small,), tuple(entry.infohash for entry in held.entries))
        built = 0
        for budget in (20 * MIB, 26 * MIB):  # full, and with room for the small file or a build but not for both
            with self.subTest(budget=budget):
                fetched = self.enterContext(patch.object(fleet, "_fetch"))
                evicted = self.enterContext(patch.object(fleet, "_evict"))
                self.smart_seed(plan if budget > 20 * MIB else Plan(MIB, 0, (), plan.evict), budget=budget)
                self.assertEqual((fetched.call_count, evicted.call_count), (0, 0))
                built += 1  # without room it is built all the same, and not kept
                self.assertEqual(len(self.submitted), built)
                self.assertEqual(len(list(self.fleet.rglob("*.torrent"))), int(budget > 20 * MIB))
        self.assertTrue(all(store.file_path(self.fleet, entry).is_file() for entry in held.entries))

    def test_without_a_fitting_job_a_bigger_one_is_built_and_not_kept(self):
        answer = self.site

        def only_big(path, key, body, timeout=120):
            result = answer(path, key, body, timeout)
            fits = "leaseId" in body or body.get("maxBytes", 1 << 40) >= 1 << 30
            return result if fits else (204, None)

        for max_size, limit in ((None, None), (1, 1 << 30)):
            with self.subTest(max_size=max_size), patch.object(site, "request", only_big):
                self.asked, before = [], len(self.submitted)
                budget = 17 * MIB  # a quarter of it is just more than a .torrent may take
                self.smart_seed(Plan(MIB, 0, (), ()), budget=budget, max_size=max_size)
                polls = [body.get("maxBytes") for body in self.asked if "leaseId" not in body]
                self.assertEqual(polls, [budget // 4 - builder.api.MAX_TORRENT_BYTES, limit])
                self.assertEqual(len(self.submitted), before + 1)
                self.assertEqual([path for path in self.fleet.rglob("*") if path.stat().st_size > MIB // 4], [])

    def test_a_saved_job_over_a_lower_max_size_is_given_back_and_the_next_is_built(self):
        self.fleet.mkdir()
        lane = builder._lane(SimpleNamespace(name=None), self.fleet)
        files = [{"path": "a", "size": 2 << 30}]
        state.save({"repoId": "org/big", "revision": "abc123", "leaseId": "saved", "files": files}, lane)
        self.smart_seed(Plan(MIB, 0, (), ()), max_size=1)
        self.assertEqual(self.asked[0], {"leaseId": "saved", "release": True})
        self.assertEqual(self.held(), self.expected())

    def test_ctrl_c_during_a_build_gives_the_lease_back_and_keeps_the_progress(self):
        with patch.object(hf_file, "Download", side_effect=KeyboardInterrupt):
            self.smart_seed(Plan(MIB, 0, (), ()))
        self.assertTrue(self.asked[-1]["release"])
        self.assertIsNone(state.load(self.asked[0]["name"]))

    def test_a_built_model_restarts_from_resume_data(self):
        mask = lt.alert.category_t.storage_notification
        for start in ("built", "restarted"):
            self.session = lt.session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "alert_mask": mask})
            alerts.stop_pump()
            alerts.start_pump(self.session, False)
            seeding = Mock(side_effect=lambda *_args: self.seeding())
            with patch.object(heartbeat, "send", seeding), contextlib.redirect_stdout(io.StringIO()) as out:
                self.smart_seed(*[Plan(MIB, 0, (), ())] * 2, build=start == "built")  # built, then checked
        self.assertIn("re-added 1 of 1 held torrents from saved resume data", out.getvalue())
        self.assertEqual(self.held(), self.expected())

    def seeding(self):
        """Wait until libtorrent has checked what is held."""
        end = time.monotonic() + 30
        while not all(t.status().is_seeding for t in self.session.get_torrents()):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.02)

    @unittest.skipUnless(os.name == "posix", "SIGTERM ends the process on Windows")
    def test_sigterm_during_a_build_gives_the_lease_back_before_the_save(self):
        saves = []
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, lambda *_: saves.append("ended")))

        def open_file(*_args):
            os.kill(os.getpid(), signal.SIGTERM)

        def save(*_args):
            saves.append(self.asked[-1].get("release"))
            os.kill(os.getpid(), signal.SIGTERM)  # a repeat does not cut the save short
            saves.append("done")

        with patch.object(hf_file, "Download", open_file), patch.object(fleet, "save_resume", save):
            self.smart_seed(Plan(MIB, 0, (), ()))
        self.assertEqual(saves, [True, "done", "ended"])

    def test_build_needs_a_key(self):
        with patch.object(fleet, "read_key", return_value=None), self.assertRaisesRegex(SystemExit, "--build needs"):
            fleet.run(SimpleNamespace(max_down=None, max_up=None, build=True))

    def test_one_directory_takes_one_worker_and_no_smart_seed_beside_it(self):
        self.fleet.mkdir()
        with store.lock(self.fleet), store.lock(self.fleet), self.assertRaises(SystemExit):
            self.work()
        with store.lock(self.fleet, exclusive=True), self.assertRaises(store.DirectoryBusy):
            self.enterContext(store.lock(self.fleet))


if __name__ == "__main__":
    unittest.main()

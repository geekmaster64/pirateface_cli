"""The spec of build-only workers, run through pf's command line with a scripted site. No network."""

import base64
import contextlib
import hashlib
import json
import os
import signal
import tempfile
import threading
import unittest
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import libtorrent as lt

from pirateface import cli, config
from pirateface.fleet import account, builder, heartbeat, plan, runner, store
from pirateface.seed import command, user
from pirateface.work import checkpoint, hf_file, site, state

BUILD = ("seed", "--build")
MODEL = {"a": b"a" * 200_000, "b": b"b" * 200_000}


class BuildOnlyWorkers(unittest.TestCase):
    """Users start several workers by typing the same command again: pf seed --build. They must never have to choose
    a name, a budget or a folder for that. Each test is one promise of this; do not drop one to simplify the code."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.cache = root / "cache"
        for target, name, value in (
            (config, "CACHE_DIR", str(self.cache)),
            (runner, "POLL_SECONDS", 0),
            (checkpoint, "STATE_FILE", root / "config" / "work-lease.json"),
            (user, "YES", True),
            (command, "run", Mock(return_value="another mode ran")),  # it could reach a real torrent client
            (site, "request", self.site),
            (hf_file, "Download", self.hugging_face),
            (hf_file, "ensure_public_repo", Mock()),
            (heartbeat, "send", Mock()),
            (heartbeat, "start", Mock()),
            (account, "start", Mock()),
            (account, "_get_session", Mock()),
            (builder.api, "trackers", lambda key: ["https://t.invalid/a"]),
            (builder.Builder, "wait", self.one_turn(builder.Builder.wait)),
        ):
            self.enterContext(patch.object(target, name, value))
        # A node that runs when it should have been refused gets a Ctrl-C, instead of running for ever.
        plans = chain(repeat(plan.Plan(1 << 30, 0, (), ()), 20), repeat(KeyboardInterrupt))
        self.plan = self.enterContext(patch.object(plan, "fetch", side_effect=plans))
        self.enterContext(patch.dict(os.environ, {"PIRATEFACE_KEY": "pfct_" + "0" * 32, "PF_NO_BLOCK_PROOFS": "1"}))
        self.jobs = []  # the queued models
        self.leases = []  # (worker name, lease id) of each job the site gave out
        self.renewed = []  # the lease ids a worker came back for
        self.submitted = []
        self.fetched = []  # the paths read from Hugging Face
        self.on_fetch = lambda path: None
        self.workers = []  # every worker that ran, in the order they started building
        self.besides = []

    def site(self, path, key, body, timeout=120):
        if path == "/api/work/complete":
            self.submitted.append(lt.torrent_info(base64.b64decode(body["torrent"])).name())
            return 200, {"ok": True, "status": "approved"}
        if "leaseId" in body:
            if not body.get("release"):
                self.renewed.append(body["leaseId"])
            return 200, {"ok": True}
        if not self.jobs:
            return 204, None
        repo = self.jobs.pop()
        self.leases.append((body["name"], f"lease of {repo}"))
        files = [{"path": p, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for p, d in MODEL.items()]
        return 200, {"repoId": repo, "revision": "abc123", "leaseId": f"lease of {repo}", "files": files}

    def hugging_face(self, url, headers, path, offset, size, connections):
        self.on_fetch(path)
        self.fetched.append(path)
        return (chunk for chunk in [MODEL[path][offset:]])

    def one_turn(self, wait):
        def turn(running, seconds):
            folder = running.keeper.fleet_dir
            node = json.loads((folder / "node.json").read_text())["node_id"]
            self.workers.append(SimpleNamespace(name=running.name, folder=folder.name, node=node))
            beside = self.besides.pop()
            for _ in range(10):  # one step of the Windows clock can end the interval before the turn
                if not running.ready:
                    wait(running, 0.0001)
            beside()
            raise KeyboardInterrupt

        return turn

    def pf(self, *argv, beside=lambda: None):
        """Run one pf command. A worker takes one job, then beside() runs while it is still up, then it gets a Ctrl-C.
        Returns how pf ended: 130 after the Ctrl-C, or its error message."""
        self.besides.append(beside)
        with patch("sys.argv", ["pf", *argv]):
            try:
                return cli.main()
            except SystemExit as end:
                return end.code

    def beside_each_other(self, *commands):
        """Run the commands so that each starts while all earlier ones are up. Returns how each ended."""
        ends = []

        def start(first, *others):
            ends.append(self.pf(*first, beside=lambda: others and start(*others)))

        start(*commands)
        return ends[::-1]

    def folders(self):
        return {path.name for path in self.cache.iterdir()}

    def test_build_needs_no_budget_and_downloads_and_keeps_nothing(self):
        for name in ("seed", "smart-seed"):
            with self.subTest(command=name):
                self.jobs, self.submitted = ["org/model"], []
                self.assertEqual(self.pf(name, "--build"), 130)
                self.assertEqual(self.submitted, ["org--model@abc123"])
                self.plan.assert_not_called()  # the plan is what names downloads
                self.assertEqual([path for path in self.cache.rglob("*") if path.stat().st_size > 10_000], [])

    def test_the_same_command_again_starts_another_worker(self):
        self.assertEqual(self.beside_each_other(BUILD, BUILD, ("smart-seed", "--build")), [130] * 3)
        for what in ("name", "folder", "node"):
            self.assertEqual(len({getattr(worker, what) for worker in self.workers}), 3, what)
        self.assertEqual([worker.name for worker in self.workers[1:]], ["builder-2", "builder-3"])

    def test_workers_started_at_the_same_moment_never_share_a_name_or_a_lease(self):
        count = 6
        self.jobs = [f"org/model{n}" for n in range(count)]
        all_up = threading.Barrier(count, timeout=30)
        self.besides = [all_up.wait] * count  # none stops before the last one has its job

        def start():
            with contextlib.suppress(SystemExit, threading.BrokenBarrierError):
                cli.main()

        threads = [threading.Thread(target=start, daemon=True) for _ in range(count)]
        with patch("sys.argv", ["pf", *BUILD]), patch.object(signal, "signal"):  # a thread may not set a handler
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        self.assertEqual(len({worker.name for worker in self.workers}), count)
        self.assertEqual(len({name for name, _ in self.leases}), count)
        self.assertEqual(len({lease for _, lease in self.leases}), count)

    def test_after_a_restart_a_worker_has_its_node_id_again_and_resumes_the_saved_job(self):
        def killed(path):
            if path == "b":
                raise KeyboardInterrupt

        def third():
            self.jobs, self.on_fetch = ["org/model"], killed
            with patch.object(builder.Builder, "_give_back"):  # a killed process gives nothing back
                self.pf(*BUILD)
            self.jobs, self.on_fetch = [], lambda path: None

        self.pf(*BUILD, beside=lambda: self.pf(*BUILD, beside=third))
        before = {worker.name: worker.node for worker in self.workers}
        self.fetched.clear()
        self.beside_each_other(BUILD, BUILD, BUILD)
        self.assertEqual({worker.name: worker.node for worker in self.workers[3:]}, before)
        self.assertEqual(self.workers[4].name, "builder-3")  # its job goes before the free builder-2
        self.assertIn("lease of org/model", self.renewed)
        self.assertEqual((self.submitted, self.fetched), (["org--model@abc123"], ["b"]))

    def test_a_name_can_still_be_chosen_and_keeps_its_folder(self):
        named = (*BUILD, "--name", "b")
        self.assertEqual(self.beside_each_other(BUILD, named), [130, 130])
        self.assertEqual(self.pf(*named), 130)  # the default folder is free now
        self.assertEqual([(w.name, w.folder) for w in self.workers[1:]], [("b", "fleet-b")] * 2)
        self.assertEqual(self.workers[1].node, self.workers[2].node)

    def test_names_that_differ_in_a_dot_at_the_end_have_their_own_folders_on_windows_too(self):
        self.beside_each_other(BUILD, (*BUILD, "--name", "b"), (*BUILD, "--name", "b."))
        self.assertEqual(len({worker.node for worker in self.workers}), 3)
        self.assertFalse([name for name in self.folders() if name.endswith(".")])

    def test_the_same_name_twice_is_refused(self):
        named = (*BUILD, "--name", "b")
        for others in ((), (BUILD,)):  # b runs in the default folder, then in its own
            with self.subTest(beside=others):
                before = self.folders() if others else {"fleet"}
                self.assertRegex(self.beside_each_other(*others, named, named)[-1], "named b is already running")
                self.assertEqual(self.folders() - before, {"fleet-b"} if others else set())

    def test_an_error_after_the_start_ends_the_worker_and_starts_no_other(self):
        def fail():
            raise error("it broke")

        def failing_worker():
            try:
                ends.append(str(self.pf(*BUILD, beside=fail)))
            except error as e:
                ends.append(str(e))

        for error in (OSError, store.DirectoryBusy, state.CheckpointLocked):
            with self.subTest(error=error.__name__):
                ends, self.workers = [], []
                self.besides = [lambda: None] * 2  # for workers that must not start
                failing_worker()  # in the default folder
                self.pf(*BUILD, beside=failing_worker)  # in its own
                self.assertEqual(len(self.workers), 3)
                for end in ends:
                    self.assertIn("it broke", end)
                    self.assertNotIn("lock the name", end)

    def test_another_seed_mode_or_a_dry_run_is_refused_and_named(self):
        modes = ("--hf-cache", "--from-cache", "--update-per-file", "--upgrade", "--dual-seed", "--update-trackers")
        modes += ("--dry-run",)  # someone who asks for a preview must not publish a model
        for mode in (*((mode,) for mode in modes), ("--comfyui", "models")):
            for start in (BUILD, ("seed", "--budget", "1G")):
                with self.subTest(start=start, mode=mode):
                    self.assertIn(mode[0], str(self.pf(*start, *mode)))
        self.assertEqual(self.workers, [])

    def test_a_node_with_a_budget_never_gets_a_folder_picked_for_it(self):
        node = ("seed", "--budget", "1G", "--build")
        for second in (node, (*node, "--name", "b"), ("seed", "--budget", "1G")):
            with self.subTest(second=second):
                self.assertRegex(self.beside_each_other(node, second)[-1], '--dir ".*fleet2"')
                self.assertEqual(self.folders(), {"fleet"})

    def test_without_build_a_budget_is_still_required(self):
        for argv in (("smart-seed",), ("seed", "--max-down", "5")):
            with self.subTest(argv=argv):
                self.assertRegex(str(self.pf(*argv)), "(?s)--budget.*require|require.*--budget")
        self.assertEqual(self.workers, [])

    def test_pf_work_with_two_names_still_runs_side_by_side(self):
        self.jobs = ["org/first", "org/second"]

        def second(path):
            self.on_fetch = lambda path: None
            self.assertFalse(self.pf("work", "--once", "-y", "--name", "b"))

        self.on_fetch = second  # while a builds
        self.assertFalse(self.pf("work", "--once", "-y", "--name", "a"))
        self.assertEqual([name for name, _ in self.leases], ["a", "b"])
        self.assertEqual(len(self.submitted), 2)


if __name__ == "__main__":
    unittest.main()

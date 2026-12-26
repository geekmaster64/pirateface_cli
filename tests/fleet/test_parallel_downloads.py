"""pf seed --budget downloads several models at once. Run as a user runs it, against a local site that can hold back
the bytes of some models."""

import json
import os
import signal
import threading
import time
import unittest

from pirateface.fleet.store import allocated_bytes
from tests.fleet.local_site import LocalSite


def _big(size=400_000):
    return {"big.bin": os.urandom(size), "config.json": b"{}"}


def _files(n):
    return {f"weights-{n}.bin": bytes([n]) * 40_000, "config.json": b"{}"}


def received(site, path):
    """The bytes of a downloaded file that have arrived: its 16 kB blocks equal to the site's. The blocks it takes on
    disk do not tell: APFS on an encrypted volume (FileVault) takes the full length of a file of up to 16 MiB once a
    write to it reaches the disk."""
    got, whole = path.read_bytes(), (site.root / "web" / path.parent.name / path.name).read_bytes()
    return sum(
        len(got[at : at + 16384]) for at in range(0, len(got), 16384) if got[at : at + 16384] == whole[at : at + 16384]
    )


class Case(unittest.TestCase):
    def start(self, site, *options, **setup):
        pf = site.pf_seed(*options, **setup)
        self.output = []
        reader = threading.Thread(target=lambda: self.output.extend(line.decode() for line in pf.stdout), daemon=True)
        reader.start()

        def stop(how=None):
            if pf.poll() is None:
                pf.send_signal(how) if how else pf.kill()
            pf.wait(20)
            reader.join()
            pf.stdout.close()

        self.addCleanup(stop)
        return stop

    def shown(self):
        return "".join(self.output)

    def size(self, site, name):
        return sum(allocated_bytes(path) for path in site.fleet.rglob(name))

    def received(self, site, name):
        return sum(received(site, path) for path in site.fleet.rglob(name))

    def until(self, condition, what):
        deadline = time.monotonic() + 30
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"not within 30 s: {what}\n{self.shown()}")
            time.sleep(0.05)


class ParallelDownloads(Case):
    def test_a_slow_model_does_not_hold_back_the_others_and_a_kill_loses_none_of_them(self):
        others = {f"org/{n}": _files(n) for n in range(1, 7)}
        site = LocalSite(self, {"org/slow": _files(0), **others}, slow=["org/slow"])
        stop = self.start(site)
        self.until(lambda: site.held() == set(others), "every other model recorded while one is still downloading")
        stop()
        site.release()
        site.asked.clear()
        self.start(site)
        self.until(lambda: "org/slow" in site.held(), "the slow model after the restart")
        self.assertEqual((site.held(), set(site.asked)), ({"org/slow", *others}, {"org/slow"}))

    def test_four_models_download_at_once_the_first_of_the_plan_first_and_all_are_reported(self):
        models = {f"org/{n}": _files(n) for n in range(6)}
        site = LocalSite(self, models, slow=[*models])
        first = {model["infohash"] for model in site.models[:4]}
        stats = site.root / "stats"
        setup = "from pirateface.fleet import heartbeat; heartbeat.HEARTBEAT_SECONDS = 0.5"
        self.start(site, "--stats-dir", str(stats), setup=setup)
        self.until(lambda: len(set(site.asked)) >= 4, "four downloads")

        def snapshot():
            (path,) = stats.glob("smart-seed-*.json")
            return {row["infohash"] for row in json.loads(path.read_text())["torrents"]}

        self.until(lambda: snapshot() == first, "the four downloads in --stats-dir")
        self.until(
            lambda: {rate["file_root"] for rate in site.beats[-1]["file_rates"]} == first,
            "the four downloads in one heartbeat",
        )
        self.assertEqual(set(site.asked), {"org/0", "org/1", "org/2", "org/3"})
        site.release()
        self.until(lambda: site.held() == set(models), "all six models")

    def test_several_downloads_at_once_stay_in_the_budget_and_start_after_the_evictions(self):
        old = {f"old/{n}": {"w.bin": bytes([n]) * 200_000, "c": b""} for n in range(1, 5)}
        new = {f"new/{n}": {"w.bin": bytes([n]) * 200_000, "c": b""} for n in range(5, 11)}
        paths = {repo_id: ["w.bin"] for repo_id in [*old, *new]}
        site = LocalSite(self, old | new, paths, slow=[*new])
        plan = site.models
        site.models = plan[:4]
        stop = self.start(site, "--budget", "1M")  # room for five
        self.until(lambda: site.held() == set(old), "the first plan")
        stop()
        site.models, site.evict = plan[4:], [model["infohash"] for model in plan[:4]]
        self.start(site, "--budget", "1M")
        self.until(lambda: len(set(new) & set(site.asked)) == 4, "four downloads of the second plan")
        self.assertEqual([m["repo_id"] for m in plan[:4] if any((site.fleet / m["infohash"]).rglob("w.bin"))], [])
        site.release()
        self.until(lambda: "left of the budget" in self.shown(), "the end of the second plan")
        self.assertEqual(site.held(), {f"new/{n}" for n in range(5, 10)})
        self.assertLessEqual(sum(path.stat().st_size for path in site.fleet.rglob("*.bin")), 1 << 20)

    def test_models_that_fail_do_not_stop_or_fail_the_others(self):
        models = {
            "org/stalled": _files(1),
            "org/unknown": _files(2),
            "org/other-files": _files(3),
            "org/late": _big(),
        }
        slow = {"org/stalled": 0, "org/late": 20_000}
        site = LocalSite(self, models, {"org/other-files": ["gone.bin"]}, slow)
        site.models[1]["infohash"] = "ab" * 20  # no .torrent on the site, and no peer has it
        self.start(site, environ={"PF_STALL_TIMEOUT": "3", "PF_METADATA_TIMEOUT": "1"})
        self.until(lambda: "org/stalled: stalled for 3s" in self.shown(), "the stall")
        self.assertIn("org/unknown: no peer sent the file list", self.shown())
        self.assertIn("org/other-files: none of the plan's files are in its torrent", self.shown())
        self.assertEqual(site.held(), set())  # the late one is still being downloaded
        site.release("org/late")
        self.until(lambda: site.held() == {"org/late"}, "the model that did not fail")

    def test_a_slow_model_lets_a_waiting_one_go_first_and_is_not_dropped_for_sharing_the_connection(self):
        slow = {f"org/slow-{n}": 75_000 for n in range(4)}
        site = LocalSite(self, {**{repo_id: _big(450_000) for repo_id in slow}, "org/quick": _files(1)}, slow=slow)
        # 75 kB/s is under the 100 kB/s asked of a model, but over the quarter of it asked of four that share.
        setup = "from pirateface.fleet import download as d; d.MIN_RATE_WINDOW = 2; d.MIN_RATE_BPS = 100_000"
        self.start(site, setup=setup)
        self.until(lambda: "org/quick" in site.held(), "the waiting model")
        self.assertEqual(site.held(), {"org/quick"})
        site.release()
        self.until(lambda: site.held() == {*slow, "org/quick"}, "the slow models")
        self.assertNotIn("asking again later", self.shown())

    def test_slow_models_are_given_up_when_each_is_slow_alone_too(self):
        slow = {f"org/slow-{n}": 60_000 for n in range(4)}  # 50 s for each file
        site = LocalSite(self, {repo_id: _big(3_000_000) for repo_id in slow}, slow=slow)
        setup = "from pirateface.fleet import download as d; d.MIN_RATE_WINDOW = 2; d.MIN_RATE_BPS = 100_000"
        self.start(site, setup=setup)
        self.until(lambda: self.shown().count("asking again later") == 4, "the end of all four")

    def test_a_torrent_file_the_site_does_not_send_holds_up_no_other_model(self):
        models = {"org/hangs": _files(1), "org/one": _files(2), "org/two": _files(3)}
        site = LocalSite(self, models)
        site.hang.add(f"/api/torrents/{site.models[0]['infohash']}.torrent")
        self.start(site)
        self.until(lambda: site.held() == {"org/one", "org/two"}, "the models whose .torrent came")
        site.released.set()
        self.until(lambda: site.held() == set(models), "the model whose .torrent came late")

    def test_when_the_manifest_cannot_be_saved_all_downloads_stop_until_the_next_try(self):
        models = {"org/one": _files(1), "org/big": _big()}
        site = LocalSite(self, models, {"org/one": ["weights-1.bin"], "org/big": ["big.bin"]}, slow=["org/one"])
        site.cut = 200_000
        setup = """from pirateface.fleet import runner, store
runner.BACKOFF_START = 6
save = store.Store.save
def full_once(self):
    if any(not entry.partial for entry in self.entries):
        store.Store.save = save
        raise OSError(28, "No space left on device")
    save(self)
store.Store.save = full_once"""
        self.start(site, setup=setup)
        self.until(lambda: self.received(site, "big.bin") > 100_000, "half of the big model")
        site.release()
        self.until(lambda: "No space left on device; what is held stays seeded" in self.shown(), "the failed save")
        site.asked.clear()
        site.cut = None
        site.released.set()  # the connection ends here; a download still going on asks again after 2 s
        time.sleep(4)
        self.assertEqual(site.asked, [])
        self.assertLess(self.received(site, "big.bin"), 400_000)
        self.until(lambda: site.held() == set(models), "both models after the next try")

    def cut_short(self, how):
        """Four models are half there when pf ends. The next start finishes them first, asks nothing, keeps to the
        budget, which has no room for a second copy of a half, and fetches no more than what is missing."""
        old, new = {f"old/{n}": _big() for n in range(4)}, {"new/1": _big()}
        site = LocalSite(self, old | new, {repo_id: ["big.bin"] for repo_id in [*old, *new]})
        budget, plan = 4 * 400_000 + 64 * 1024, site.models
        site.models, site.cut = plan[:4], 200_000
        stop = self.start(site, "--budget", str(budget))
        folders = [site.fleet / model["infohash"] for model in plan[:4]]
        self.until(
            lambda: all(any(received(site, p) > 100_000 for p in f.rglob("big.bin")) for f in folders), "four halves"
        )
        stop(how)
        site.models, site.cut, site.sent = [plan[4], *plan[:4]], None, 0
        site.released.set()
        self.start(site, "--budget", str(budget))
        self.until(lambda: site.held() == set(old), "the four models")
        self.until(lambda: "left of the budget" in self.shown(), "the end of the plan")
        self.assertEqual(site.held(), set(old))
        self.assertNotIn("not in the manifest", self.shown())
        self.assertLess(site.sent, 4 * 400_000)
        self.assertLessEqual(self.size(site, "*.bin"), budget)

    def test_downloads_cut_short_by_a_kill_are_finished_first(self):
        self.cut_short(None)

    @unittest.skipIf(os.name == "nt", "no Ctrl-C to one child process on Windows")
    def test_downloads_cut_short_by_ctrl_c_are_finished_first(self):
        self.cut_short(signal.SIGINT)

    def test_a_smaller_budget_gives_up_what_was_cut_short_and_no_whole_file(self):
        """Each of four models has one whole file and half of another when pf is killed. No plan names them any more."""
        files = {f"old/{n}": {"a.bin": os.urandom(400_000), "b.bin": os.urandom(400_000)} for n in range(4)}
        site = LocalSite(self, files)
        site.cut, site.cut_path = 200_000, "b.bin"
        stop = self.start(site)

        def whole():
            found = [path.read_bytes() for path in site.fleet.rglob("a.bin")]
            return sorted(found) == sorted(model["a.bin"] for model in files.values())

        def halves():
            return sum(received(site, path) > 100_000 for path in site.fleet.rglob("b.bin"))

        self.until(lambda: whole() and halves() == 4, "four whole files and four halves")
        stop(None)
        site.models, site.cut = [], None
        site.released.set()
        budget = 4 * 400_000 + 64 * 1024
        self.start(site, "--budget", str(budget))
        self.until(lambda: site.held() == set(files), "only the whole files")
        self.assertTrue(whole())
        self.assertLessEqual(self.size(site, "*.bin"), budget)

    def test_two_plan_entries_for_one_torrent_both_arrive(self):
        site = LocalSite(self, {"org/model": _files(1)})
        (entry,) = site.models
        weights, config = entry["files"]
        site.models[:] = [{**entry, "files": [weights]}, {**entry, "files": [config]}]
        self.start(site)
        folder = site.fleet / entry["infohash"]
        self.until(
            lambda: (
                {path.name for path in folder.rglob("*") if path.is_file() and path.stat().st_size} >= set(_files(1))
            ),
            "both files",
        )

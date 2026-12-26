"""pf seed --budget stopped and started again, run as a user runs it against a local site.

What a mistake here costs: a restart offers to delete pf's own unfinished download, or fetches it all again, or goes
over the budget; the output reads like a failure; Ctrl-C leaves a terminal that does not answer.
"""

import json
import os
import signal
import threading
import time
import unittest

from pirateface.fleet.store import allocated_bytes
from tests.fleet.local_site import LocalSite

MB = 1_000_000


def noise(size):
    return os.urandom(size)


class Case(unittest.TestCase):
    def start(self, site, *options, **how):
        pf = site.pf_seed(*options, **how)
        if pf.stdout:
            self.addCleanup(pf.stdout.close)
        self.addCleanup(pf.wait)
        self.addCleanup(pf.kill)
        return pf

    def read_until(self, pf, *wanted, terminal=None):
        """pf's output, on its pipe or the terminal, until every one of these texts was in it."""
        timer = threading.Timer(40, pf.kill)
        timer.start()
        shown = b""
        while not all(text.encode() in shown for text in wanted):
            part = os.read(terminal or pf.stdout.fileno(), 65536)
            if not part:
                self.fail(f"pf ended before it said {wanted}:\n{shown.decode()}")
            shown += part
        timer.cancel()
        return shown.decode()

    def wait_for(self, what):
        deadline = time.monotonic() + 40
        while not what():
            self.assertLess(time.monotonic(), deadline, "pf never got there")
            time.sleep(0.05)

    def held(self, site):
        """{path: whether it is whole} from the manifest."""
        manifest = site.root / "cache" / "fleet" / "state.json"
        if not manifest.exists():
            return {}
        deadline = time.monotonic() + 10
        while True:
            try:
                return {entry["path"]: not entry["partial"] for entry in json.loads(manifest.read_text())["entries"]}
            except PermissionError:  # Windows, at the moment pf replaces it
                if time.monotonic() > deadline:
                    raise
            time.sleep(0.01)

    def wait_until_held(self, site, expected):
        deadline = time.monotonic() + 40
        while (held := self.held(site)) != expected:
            self.assertLess(time.monotonic(), deadline, f"pf holds {held}, not {expected}")
            time.sleep(0.05)

    def on_disk(self, site):
        folder = site.root / "cache" / "fleet"
        return sum(allocated_bytes(path) for path in folder.rglob("*.bin"))


class UnfinishedDownload(Case):
    def killed_halfway(self, new=MB):
        """A site whose first model, big.bin of 6 MB, was partly fetched when pf was killed."""
        site = LocalSite(
            self,
            {"org/big": {"big.bin": noise(6 * MB), "x": b"x"}, "org/new": {"new.bin": noise(new), "x": b"x"}},
            {"org/big": ["big.bin"], "org/new": ["new.bin"]},
        )
        site.cut = 3 * MB
        both, site.models = site.models, site.models[:1]  # not the new one yet: pf downloads several at once
        pf = self.start(site)
        self.wait_for(lambda: site.sent and self.on_disk(site) > 2 * MB)
        pf.kill()
        pf.wait()
        site.cut, site.sent = None, 0
        site.models = both
        site.released.set()
        return site

    def test_it_is_finished_first_from_the_bytes_on_disk_though_the_plan_no_longer_names_it(self):
        site = self.killed_halfway()
        del site.models[0]
        shown = self.read_until(self.start(site), "org/new  1 file")
        self.assertIn("org/big  1 file, 6.0 MB: big.bin", shown)
        self.assertNotIn("not in the manifest", shown)
        self.wait_until_held(site, {"big.bin": True, "new.bin": True})
        self.assertLess(site.sent, 6 * MB)

    def test_it_makes_room_when_it_no_longer_fits_the_budget(self):
        site = self.killed_halfway()
        shown = self.read_until(self.start(site, "--budget", "2M"), "org/new  1 file")
        self.assertNotIn("not in the manifest", shown)
        self.wait_until_held(site, {"new.bin": True})
        self.assertLess(self.on_disk(site), 2 * MB)

    def stalled(self, poll=None):
        """killed_halfway(), then a run in which big.bin gets no byte more. The plan names only new.bin, of 5 MB: it does
        not fit beside the 2 MB or more of big.bin."""
        site = self.killed_halfway(new=5 * MB)
        del site.models[0]
        site.released.clear()
        site.cut, site.cut_path = 0, "big.bin"
        pf = self.start(site, "--budget", "6100K", poll=poll, environ={"PF_STALL_TIMEOUT": "2"})
        # The second text comes after the stall is in the manifest.
        return site, pf, self.read_until(pf, "asking again later", "more wanted file")

    def test_it_makes_room_for_other_files_once_it_stalled(self):
        site, _, shown = self.stalled(poll=1)
        self.assertNotIn("not in the manifest", shown)
        self.wait_until_held(site, {"new.bin": True})

    def test_a_restart_tries_it_once_more_after_a_stall(self):
        site, pf, _ = self.stalled()
        pf.kill()
        pf.wait()
        site.cut = None
        site.released.set()
        self.read_until(self.start(site, "--budget", "6100K"), "org/big  1 file")
        self.wait_until_held(site, {"big.bin": True})

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to replace a file that is open")
    def test_it_goes_on_when_another_program_reads_the_manifest_for_a_moment(self):
        site = self.killed_halfway()
        fleet = site.root / "cache" / "fleet"
        with (fleet / "state.json").open():
            self.start(site)
            self.wait_for(lambda: any(fleet.glob(".*.part")))  # the new manifest, waiting to take its place
            time.sleep(0.3)
        self.wait_until_held(site, {"big.bin": True, "new.bin": True})

    def test_pf_0_3_14_still_reads_the_manifest(self):
        site = self.killed_halfway()
        known = {"path", "file_root", "infohash", "repo_id", "torrent_name", "size_bytes", "partial"}
        for entry in json.loads((site.root / "cache" / "fleet" / "state.json").read_text())["entries"]:
            self.assertLessEqual(set(entry), known)


class CompleteFiles(Case):
    """Only an unfinished download may go without the plan naming it, never a file that is or was whole."""

    def holding(self):
        """(a site whose first model pf holds, that file). The plan names only new.bin from now on."""
        site = LocalSite(
            self,
            {"org/held": {"held.bin": noise(3 * MB), "x": b"x"}, "org/new": {"new.bin": noise(2 * MB), "x": b"x"}},
            {"org/held": ["held.bin"], "org/new": ["new.bin"]},
        )
        new = site.models.pop()
        pf = self.start(site)
        self.wait_until_held(site, {"held.bin": True})
        pf.kill()
        pf.wait()
        file = site.root / "cache" / "fleet" / site.models[0]["infohash"] / "model-0" / "held.bin"
        site.models = [new]
        return site, file

    def two_plans_later(self, site):
        plans = site.plans + 2
        self.wait_for(lambda: site.plans > plans)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs file permissions")
    def test_a_held_file_that_could_not_be_read_at_the_start_is_kept(self):
        site, file = self.holding()
        file.chmod(0)
        self.start(site, "--budget", "4M", poll=1)
        self.wait_until_held(site, {"held.bin": False})
        file.chmod(0o600)
        self.two_plans_later(site)
        self.assertTrue(file.exists())

    def test_a_damaged_file_built_here_is_kept_after_a_stop_and_with_a_smaller_budget(self):
        site, file = self.holding()
        built = file.parents[1].name
        (file.parents[1] / f"{built}.torrent").write_bytes(site.torrents[f"/api/torrents/{built}.torrent"])
        with file.open("r+b") as f:
            f.write(b"damaged")
        site.cut = 0
        listing = {"path": "held.bin", "size_bytes": 3 * MB, "seeders": 1}
        new, site.models = site.models, [{"repo_id": "org/held", "infohash": built, "files": [listing]}]
        pf = self.start(site, poll=1)
        self.read_until(pf, "org/held  1 file")
        pf.kill()
        pf.wait()
        site.models, site.cut = new, None
        site.released.set()
        self.read_until(self.start(site, "--budget", "2M"), "over the budget")
        self.assertTrue(file.exists())

    def shard_and_half(self):
        """(a site, the whole a.bin of 3 MB): pf was killed while it fetched a.bin and b.bin, with 1 MB of b.bin."""
        site = LocalSite(
            self,
            {
                "org/big": {"a.bin": noise(3 * MB), "b.bin": noise(3 * MB)},
                "org/new": {"new.bin": noise(4 * MB), "x": b""},
            },
            {"org/new": ["new.bin"]},
        )
        site.cut, site.cut_path = MB, "b.bin"
        new = site.models.pop()  # not yet: pf downloads several at once
        pf = self.start(site)
        file = site.root / "cache" / "fleet" / site.models[0]["infohash"] / "model-0" / "a.bin"
        whole = (site.root / "web" / "model-0" / "a.bin").read_bytes()
        self.wait_for(lambda: file.exists() and file.read_bytes() == whole and self.on_disk(site) > 3 * MB)
        pf.kill()
        pf.wait()
        site.cut = None
        site.released.set()
        site.torrent = f"/api/torrents/{site.models[0]['infohash']}.torrent"
        site.models = [new]
        return site, file

    def test_a_smaller_budget_gives_up_the_incomplete_shard_and_keeps_the_whole_one(self):
        site, file = self.shard_and_half()
        self.start(site, "--budget", "2M")
        self.wait_until_held(site, {"a.bin": True})
        self.assertTrue(file.exists())

    def test_a_whole_shard_is_kept_while_its_torrent_cannot_be_had(self):
        site, file = self.shard_and_half()
        del site.torrents[site.torrent]
        for _ in range(2):
            pf = self.start(site, "--budget", "7500K", poll=1, environ={"PF_METADATA_TIMEOUT": "1"})
            # Not the GB it keeps: rounded, that depends on the file system (APFS on an encrypted volume takes the
            # half-downloaded b.bin at its full length).
            said = "org/big: its .torrent is not available, so its unfinished download keeps "
            self.read_until(pf, said, "GB of the budget, in ", file.parents[1].name)
            self.two_plans_later(site)
            pf.kill()
            pf.wait()
        self.assertTrue(file.exists())


class Output(Case):
    def test_a_restart_with_a_full_budget_says_what_is_seeded_and_what_does_not_fit(self):
        files = {f"org/{name}": {f"{name}.bin": noise(size), "x": b"x"} for name, size in SIZES.items()}
        site = LocalSite(self, files, {f"org/{name}": [f"{name}.bin"] for name in SIZES})
        pf = self.start(site, "--budget", "3M")
        self.wait_until_held(site, {"one.bin": True, "two.bin": True})
        pf.kill()
        pf.wait()
        site.hold_torrents = True
        pf = self.start(site, "--budget", "3M")
        self.read_until(pf, "looking up 2 held torrents")  # before the site answers
        site.released.set()
        shown = self.read_until(pf, "left of the budget", "2 files (0.00 GB) from the last run are checked and ready")
        self.assertIn("2 more wanted files do not fit", shown)
        self.assertNotIn("skipped", shown)


SIZES = {"one": MB, "two": MB, "large": 5 * MB, "larger": 6 * MB}


@unittest.skipIf(os.name == "nt", "no Ctrl-C to one child process on Windows")
class CtrlC(Case):
    def test_at_the_question_about_unrecorded_files_pf_ends(self):
        site = LocalSite(self, {"org/one": {"one.bin": b"1", "x": b"x"}})
        leftover = site.root / "cache" / "fleet" / ("d" * 40) / "leftover.bin"
        leftover.parent.mkdir(parents=True)
        leftover.write_bytes(b"d")
        ours, theirs = os.openpty()
        self.addCleanup(os.close, ours)
        self.addCleanup(os.close, theirs)
        pf = self.start(site, terminal=theirs)
        self.read_until(pf, "Delete them?", terminal=ours)
        time.sleep(0.5)  # into the wait for an answer: Python can miss a signal that comes just before it
        pf.send_signal(signal.SIGINT)
        self.assertEqual(pf.wait(10), 130)
        self.assertTrue(leftover.exists())

    def test_a_second_one_ends_the_wait_for_a_tracker_without_a_traceback(self):
        site = LocalSite(self, {"org/one": {"one.bin": noise(MB), "x": b"x"}})
        pf = self.start(site, tracker=True)
        self.wait_for(lambda: self.held(site).get("one.bin") and site.announced)
        pf.send_signal(signal.SIGINT)
        self.read_until(pf, "press Ctrl-C again")
        time.sleep(1)  # into libtorrent's own wait, where Python runs no signal handler
        self.assertIsNone(pf.poll())
        pf.send_signal(signal.SIGINT)
        pf.wait(3)
        self.assertNotIn(b"Traceback", pf.stdout.read())

    def test_sigterm_ends_the_wait_for_a_tracker(self):
        site = LocalSite(self, {"org/one": {"one.bin": noise(MB), "x": b"x"}})
        pf = self.start(site, tracker=True)
        self.wait_for(lambda: self.held(site).get("one.bin") and site.announced)
        pf.send_signal(signal.SIGINT)
        self.read_until(pf, "press Ctrl-C again")
        time.sleep(1)
        self.assertIsNone(pf.poll())
        pf.terminate()
        self.assertEqual(pf.wait(3), -signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()

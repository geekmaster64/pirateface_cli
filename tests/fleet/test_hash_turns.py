"""Torrents without `piece layers` learn their hashes from peers, one torrent at a time: several at once would take
several times the memory. Run as a user runs pf, against a local site without a peer that has hashes."""

import os
import signal
import time
import unittest
from unittest import mock

import libtorrent as lt

from pirateface.fleet import hash_trees
from tests.fleet.local_site import LocalSite, listening_session
from tests.fleet.test_hash_memory import OFF, _torrent
from tests.fleet.test_parallel_downloads import Case

FOREVER = 600
V1_KEYS = (b"files", b"pieces")


def _limits(quiet, turn=FOREVER):
    return f"from pirateface.fleet import hash_trees as h; h.QUIET_SECONDS = {quiet}; h.TURN_SECONDS = {turn}"


class Turns(Case):
    def site(self, old, new=0, slow=()):
        """A site whose plan names this many old torrents, without `piece layers`, and after them new ones."""
        repo_ids = [f"old/{n}" for n in range(old)] + [f"new/{n}" for n in range(new)]
        models = {repo_id: {"model.bin": os.urandom(40_000), "config.json": b"{}"} for repo_id in repo_ids}
        site = LocalSite(self, models, {repo_id: ["model.bin"] for repo_id in repo_ids}, slow=slow)
        for number, model in enumerate(site.models[:old]):
            folder = f"model-{number}"
            info, _ = _torrent(folder.encode(), (site.root / "web" / folder / "model.bin").read_bytes())
            data = lt.bencode({b"info": info, b"url-list": f"{site.url}/web/".encode()})
            model["infohash"] = str(lt.torrent_info(data).info_hashes().v1)
            site.torrents[f"/api/torrents/{model['infohash']}.torrent"] = data
        return site

    def the_one_that_waits(self, site, downloads):
        """Once this many downloads run: the old one of two that is not among them. The first .torrent there wins."""
        self.until(lambda: len(set(site.asked)) == downloads, f"{downloads} downloads")
        (waits,) = {"old/0", "old/1"} - set(site.asked)
        return waits

    def test_the_second_waits_and_no_new_torrent_waits_with_it(self):
        new = [f"new/{n}" for n in range(4)]
        site = self.site(2, new=4, slow=["old/0", "old/1", *new])
        self.start(site, setup=_limits(quiet=FOREVER))
        waits = self.the_one_that_waits(site, downloads=4)
        site.release(*new)
        self.until(lambda: site.held() == set(new), "the new ones")
        self.assertNotIn(waits, site.asked)

    def test_the_turn_ends_when_no_hashes_come_and_the_wait_counts_as_no_stall(self):
        site = self.site(2, slow={"old/0": 4000, "old/1": 4000})
        self.start(site, setup=_limits(quiet=5), environ={"PF_STALL_TIMEOUT": "3"})
        waits = self.the_one_that_waits(site, downloads=1)
        self.until(lambda: waits in site.asked, "the one that waited")
        self.assertEqual(site.held(), set())  # the first is not done yet
        site.release()
        self.until(lambda: site.held() == {"old/0", "old/1"}, "both")
        self.assertNotIn("asking again later", self.shown())

    def test_the_turn_ends_with_its_download(self):
        site = self.site(5)
        self.start(site, setup=_limits(quiet=FOREVER))
        self.until(lambda: len(site.held()) == 5, "all of them, though their hashes never came")

    def test_a_v2_torrent_without_hashes_is_refused_with_a_clear_message(self):
        site = self.site(1)
        old = f"/api/torrents/{site.models[0]['infohash']}.torrent"
        info = {key: value for key, value in lt.bdecode(site.torrents[old])[b"info"].items() if key not in V1_KEYS}
        data = lt.bencode({b"info": info})
        site.models[0]["infohash"] = str(lt.torrent_info(data).info_hashes().v2)
        site.torrents[f"/api/torrents/{site.models[0]['infohash']}.torrent"] = data
        self.start(site)
        self.until(lambda: "asking again later" in self.shown(), "the failure")
        self.assertIn("the torrent has no file list this client can read", self.shown())

    def test_the_turn_ends_though_hashes_go_on_coming(self):
        site = self.site(2, slow=["old/0", "old/1"])
        always = "; h.Watch.look = lambda self, pending: [handle.slow_down() for handle in pending.values()]"
        self.start(site, setup=_limits(quiet=2, turn=5) + always)
        waits = self.the_one_that_waits(site, downloads=1)
        self.until(lambda: waits in site.asked, "the one that waited")

    def test_the_turn_ends_when_its_download_fails(self):
        site = self.site(2, slow=["old/0", "old/1"])
        self.start(site, setup=_limits(quiet=FOREVER), environ={"PF_STALL_TIMEOUT": "2"})
        self.until(lambda: self.shown().count(": stalled for 2s") == 2, "the end of both, one after the other")

    def test_a_place_that_becomes_free_goes_to_the_one_that_waited(self):
        site = self.site(2, new=5, slow=["old/0", "old/1", *(f"new/{n}" for n in range(5))])
        self.start(site, setup=_limits(quiet=3))
        waits = self.the_one_that_waits(site, downloads=4)
        time.sleep(4)  # the turn is over by then
        self.assertNotIn(waits, site.asked)  # all four places are taken
        site.release("new/0")
        self.until(lambda: waits in site.asked, "the one that waited")
        self.assertNotIn("new/3", site.asked)

    @unittest.skipIf(os.name == "nt", "no Ctrl-C to one child process on Windows")
    def test_ctrl_c_while_one_waits_and_the_next_start(self):
        site = self.site(2, slow=["old/0", "old/1"])
        stop = self.start(site, setup=_limits(quiet=FOREVER))
        self.the_one_that_waits(site, downloads=1)
        stop(signal.SIGINT)
        self.assertNotIn("Traceback", self.shown())
        site.release()
        self.start(site, setup=_limits(quiet=1))
        self.until(lambda: site.held() == {"old/0", "old/1"}, "both")

    def test_unfinished_ones_take_turns_after_a_restart_too(self):
        site = self.site(2, new=1, slow=["old/0", "old/1", "new/0"])
        stop = self.start(site, setup=_limits(quiet=0))
        self.until(lambda: {"old/0", "old/1"} <= set(site.asked), "both at once")
        stop()
        site.asked.clear()
        self.start(site, setup=_limits(quiet=8))
        self.until(lambda: {"old/0", "new/0"} <= set(site.asked), "the first old one and the new one")
        self.assertNotIn("old/1", site.asked)
        site.release()
        self.until(lambda: site.held() == {"old/0", "old/1", "new/0"}, "all")

    def test_an_unfinished_one_finds_its_peers_again_after_the_wait(self):
        site = self.site(2, slow=["old/0", "old/1"])  # no byte of theirs comes from the site
        stop = self.start(site, setup=_limits(quiet=0))
        self.until(lambda: {"old/0", "old/1"} <= set(site.asked), "both at once")
        stop()
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(site.torrents[f"/api/torrents/{site.models[1]['infohash']}.torrent"])
        params.save_path, params.flags = str(site.root / "web"), lt.torrent_flags.seed_mode
        peer = listening_session(OFF)
        self.addCleanup(peer.pause)
        peer.add_torrent(params)
        site.peers[params.ti.info_hashes().v1.to_bytes()] = peer.listen_port()
        self.start(site, setup=_limits(quiet=6), tracker=True)
        self.until(lambda: site.held() == {"old/1"}, "the one that waited")


class WhichMustLearn(unittest.TestCase):
    def test_only_large_torrents_whose_hashes_are_not_known(self):
        info, layers = _torrent()
        old = lt.bencode({b"info": info})
        v1 = {key: value for key, value in info.items() if key not in (b"file tree", b"meta version")}
        cache = LocalSite(self, {}).root
        (cache / "piece-layers").mkdir()
        (cache / "piece-layers" / "saved").write_bytes(lt.bencode(layers))
        with mock.patch.object(hash_trees, "CACHE_DIR", cache):
            saved = hash_trees.with_layers(old, "saved")
        cases = {
            "old": (old, True),
            "new": (lt.bencode({b"info": info, b"piece layers": layers}), False),
            "saved": (saved, False),
            "v1": (lt.bencode({b"info": v1}), False),
        }
        for name, (data, expected) in cases.items():
            with self.subTest(name):
                params = lt.add_torrent_params()
                params.ti = lt.torrent_info(data)
                self.assertEqual(hash_trees.must_learn(params), expected)


if __name__ == "__main__":
    unittest.main()

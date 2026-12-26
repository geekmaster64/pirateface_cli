"""What a user sees while pf seed --budget seeds: the real command, on a terminal of a known width and without one.

What a mistake here costs: a seeder that works looks dead, or says that it sends to people who take nothing; a log
fills with lines that were meant to be redrawn.
"""

import itertools
import os
import re
import select
import signal
import socket
import struct
import subprocess
import threading
import time
import unittest

import libtorrent as lt

from tests.fleet.local_site import LocalSite
from tests.fleet.screen import Screen

MB = 1_000_000
IDLE = "0 B/s, nobody is downloading | 0 B sent | 0 peers connected"
HOLDING = r"\n    seeding     2 files, 6\.0 MB, from 1 model \| running .+\n"


class Seeder:
    """pf seeding one model of 6 MB, and whoever downloads it."""

    def __init__(self, test, columns=None, site=None, term="xterm", budget="1G", **options):
        self.test = test
        site = self.site = site or LocalSite(test, {"org/one": {"one.bin": os.urandom(6 * MB), "x": b"x"}})
        terminal = None
        if columns:
            self.ours, terminal = os.openpty()
            test.addCleanup(os.close, self.ours)
            test.addCleanup(os.close, terminal)
            self.terminal = terminal
            self.screen, self.output = Screen(columns), ""
            self.set_columns(columns)
        self.pf = site.pf_seed("--budget", budget, terminal=terminal, environ={"TERM": term}, **options)
        test.addCleanup(self.pf.wait)
        test.addCleanup(self.pf.kill)

    def set_columns(self, columns):
        import fcntl
        import termios

        fcntl.ioctl(self.ours, termios.TIOCSWINSZ, struct.pack("HHHH", 40, columns, 0, 0))
        self.screen.resize(columns)

    def leech(self):
        """Take the model from pf alone, too slowly to be done before the limit is lifted: (session, handle)."""
        off = dict.fromkeys(("enable_dht", "enable_lsd", "enable_upnp", "enable_natpmp"), False)
        session = lt.session({"listen_interfaces": "127.0.0.1:0", **off})
        [torrent] = self.site.torrents.values()
        atp = lt.load_torrent_buffer(torrent)
        atp.url_seeds, atp.save_path, atp.download_limit = [], str(self.site.root / "leecher"), MB // 20
        handle = session.add_torrent(atp)
        handle.connect_peer(("127.0.0.1", self.site.port))
        return session, handle

    def see(self, *patterns):
        """The screen, as soon as it shows every pattern."""
        deadline = time.monotonic() + 60  # only ends a hang
        while not all(re.search(pattern, self.screen.text()) for pattern in patterns):
            self.test.assertLess(time.monotonic(), deadline, f"no {patterns} in:\n{self.screen.text()}")
            if select.select([self.ours], [], [], 0.1)[0]:
                output = os.read(self.ours, 65536).decode()
                self.output += output
                self.screen.feed(output)
        return self.screen.text()


@unittest.skipIf(os.name == "nt", "needs a pseudo-terminal")
class OnATerminal(unittest.TestCase):
    def test_idle_then_a_leecher_then_the_closing_line(self):
        seeder = Seeder(self, columns=80, tracker=True)  # which hears the port of pf
        seeder.see(
            HOLDING
            + "    up          "
            + re.escape(IDLE)
            + r"\n    down        0 B/s \| all downloads done, next check"
        )
        session, leecher = seeder.leech()
        shown = seeder.see(
            HOLDING + r"    up          [\d.]+ [kM]B/s to 1 leecher \| .* sent \| 1 peer connected\n"
            r"    down        0 B/s \| .*\n {16}org/one  [\d.]+ [kM]B/s to 1$"
        )
        self.assertNotIn("nobody", shown)
        leecher.set_download_limit(0)
        seeder.see(r"\| 6\.0 MB sent")
        del leecher, session  # it stops
        shown = seeder.see(r"up          0 B/s, nobody is downloading \| 6\.0 MB sent, last .+ ago")
        self.assertNotIn("leecher", shown)
        for once in ("    up  ", "    down  ", "pledged", "swarm   org/one"):
            self.assertEqual(len(re.findall(once, shown)), 1, shown)
        seeder.site.released.set()  # the tracker answers the goodbye
        seeder.pf.send_signal(signal.SIGINT)
        shown = seeder.see(r"seeded for .+, sent 6\.0 MB to 1 leecher\n", "Stopped")
        self.assertNotIn("nobody", shown)

    def test_downloads_are_drawn_below_and_who_sends_or_never_answers_is_no_peer(self):
        files = {f"org/{name}": {f"{name}.bin": os.urandom(20 * MB), "x": b"x"} for name in ("one", "two")}
        site = LocalSite(self, files, slow=dict.fromkeys(files, MB // 4))  # longer than see() waits
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        site.peers = {bytes.fromhex(model["infohash"]): silent.getsockname()[1] for model in site.models}
        seeder = Seeder(self, columns=100, site=site, tracker=True)
        shown = seeder.see(r"down        [\d.]+ MB/s, 2 downloads\nmodel-0 .* MB/s\nmodel-1 .* (?!0\.0)[\d.]+ MB/s")
        self.assertIn("0 peers connected", shown)
        self.assertNotRegex(seeder.output, r"[1-9]\d* peers? connected")  # nor before the first bytes came
        self.assertEqual(shown.count("files ·"), 2, shown)

    def test_models_that_start_after_the_first_redraw_keep_their_lines(self):
        files = {f"org/m{number}": {f"{number}.bin": os.urandom(MB), "x": b"x"} for number in range(9)}
        site = LocalSite(self, files, slow=dict.fromkeys(files, MB // 2))  # four at a time, two seconds each
        shown = Seeder(self, columns=80, site=site).see(r"seeding     18 files", "all downloads done")
        self.assertEqual(sorted(re.findall(r"(?m)^swarm   (org/m\d)  2 files", shown)), sorted(files), shown)
        for once in ("    seeding  ", "    up  ", "    down  "):
            self.assertEqual(shown.count(once), 1, shown)

    def test_small_downloads_that_fill_the_budget_end_in_a_calm_state(self):
        names = ("one", "two", "three", "four")
        files = {f"org/{name}": {f"{name}.bin": os.urandom(MB), "x": b"x"} for name in names}
        files["org/large"] = {"large.bin": b"1" * 9 * MB, "x": b"x"}
        rates = {repo_id: MB // number for number, repo_id in enumerate(files, 1)}  # the last bar ends last
        for term in ("xterm", "dumb"):
            with self.subTest(term):
                site = LocalSite(self, files, {repo_id: [next(iter(files[repo_id]))] for repo_id in files}, slow=rates)
                seeder = Seeder(self, columns=300, site=site, term=term, budget="6M")
                shown = seeder.see(r"1 more wanted file does not fit in .* makes room")
                self.assertRegex(shown, r"(?m)^\[pirateface\] smart-seed: 1 more wanted file")
                if term == "xterm":
                    shown = seeder.see(
                        r"seeding     4 files, 4\.0 MB, from 4 models",
                        r"\n    down        0 B/s \| budget full, next check for new files in \d\d min$",
                    )
                self.assertNotIn("files ·", shown)

    def test_a_narrower_window_leaves_nothing_behind(self):
        seeder = Seeder(self, columns=80)
        seeder.see(re.escape(IDLE))
        seeder.set_columns(40)
        shown = seeder.see(r"0 B/s, nobody is dow\.\.\.")
        self.assertEqual(len(re.findall("nobody", shown)), 1, shown)
        self.assertEqual(len(re.findall(r"seeding     2 files", shown)), 1, shown)

    def test_a_terminal_that_takes_no_output_does_not_keep_pf_alive(self):
        import termios

        seeder = Seeder(self, columns=80)
        seeder.see(re.escape(IDLE))
        termios.tcflow(seeder.terminal, termios.TCOOFF)  # what Ctrl-S does
        time.sleep(2.5)  # the next redraw waits in there now
        seeder.pf.terminate()
        self.assertEqual(seeder.pf.wait(10), -signal.SIGTERM)

    def test_an_error_in_the_closing_line_changes_nothing_about_the_stop(self):
        seeder = Seeder(self, columns=80, setup="from pirateface.fleet import live; live.Status.closing = None")
        seeder.see(re.escape(IDLE))
        seeder.pf.send_signal(signal.SIGINT)
        shown = seeder.see(r"\nStopped\.")
        self.assertNotIn("Traceback", shown)
        self.assertNotIn("nobody", shown)
        self.assertEqual(seeder.pf.wait(10), 130)


class WithoutATerminal(unittest.TestCase):
    def read(self, seeder, interval, lines, last=""):
        """What pf printed until there are this many status lines and one of them matches last. No two may be closer
        than the interval: how many there are depends on how long the download takes."""
        timer = threading.Timer(50, seeder.pf.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        shown, after = "", [0]  # how long pf had run at each status line
        while len(after) <= lines or not re.search(last, shown):
            read = seeder.pf.stdout.readline().decode()
            self.assertTrue(read, shown)
            shown += read
            after += map(int, re.findall(r"\| running (\d+) s \|", read))
        for before, seconds in itertools.pairwise(after):
            self.assertGreaterEqual(seconds - before, interval, shown)
        self.assertEqual(shown.count("running "), len(after) - 1, shown)  # none in another form
        return shown

    def test_one_plain_line_for_each_interval(self):
        seeder = Seeder(self, setup="from pirateface.fleet import live; live.PLAIN_SECONDS = 3")
        final = r"\[pirateface\] smart-seed: seeding 2 files, 6\.0 MB, from 1 model \| running .+ \| up 0 B/s, nobody is downloading from you right now \| 0 B sent \| 0 peers connected \| down 0 B/s \| all downloads done, next check for new files in \d\d min"
        shown = self.read(seeder, 3, 2, final)
        self.assertNotRegex(shown, r"\x1b|\r(?!\n)|(?m:^ *(up|down)  )")  # nothing made to be redrawn
        seeder.pf.terminate()
        rest = seeder.pf.communicate()[0].decode()
        if os.name != "nt":  # there it ends without a word
            self.assertRegex(rest, r"seeded for .+, sent nothing: nobody downloaded")
            self.assertEqual(seeder.pf.returncode, -signal.SIGTERM)

    def test_lines_due_while_no_torrent_was_open_are_not_printed_later(self):
        site = LocalSite(self, {"org/one": {"one.bin": b"1", "x": b"x"}})
        site.hold_torrents = True
        seeder = Seeder(self, site=site, setup="from pirateface.fleet import live; live.PLAIN_SECONDS = 2")
        threading.Timer(8, site.released.set).start()  # three lines are due by then
        self.read(seeder, 2, 3)

    def test_a_held_model_without_a_torrent_is_neither_seeded_nor_a_download(self):
        site = LocalSite(self, {f"org/{name}": {f"{name}.bin": name.encode(), "x": b"x"} for name in ("one", "two")})
        setup = "from pirateface.fleet import live; live.PLAIN_SECONDS = 1"
        first = Seeder(self, site=site, setup=setup)
        self.read(first, 1, 1, "seeding 4 files, .* all downloads done")
        first.pf.kill()
        first.pf.wait()
        site.torrents.pop(f"/api/torrents/{site.models[0]['infohash']}.torrent")
        seeding = (
            r"seeding 2 files, .* from 1 model \| running \d+ s \| 2 files without a \.torrent \| up .* next check"
        )
        shown = self.read(Seeder(self, site=site, setup=setup), 1, 1, seeding)
        self.assertNotRegex(shown, r"\d downloads?\b(?! failed)")

    def test_quiet_says_nothing_of_it(self):
        site = LocalSite(self, {"org/one": {"one.bin": b"1" * MB, "x": b"x"}})
        setup = "from pirateface.fleet import live; live.PLAIN_SECONDS = 1"
        pf = site.pf_seed(environ={"PF_QUIET": "1"}, setup=setup)
        self.addCleanup(pf.wait)
        with self.assertRaises(subprocess.TimeoutExpired):
            pf.communicate(timeout=6)
        pf.terminate()
        self.assertNotIn(b"running ", pf.communicate()[0])  # no status line, however far the download got


if __name__ == "__main__":
    unittest.main()

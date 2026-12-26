"""What Smart Seeding does right now: a few lines at the bottom of the terminal, redrawn every second, or one plain
line every ten minutes where nothing can be redrawn. No peer addresses are shown."""

import contextlib
import math
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface.magnet import _CHECKING

LOOK_SECONDS = 1
PLAIN_SECONDS = 10 * 60
MODELS = 3  # the busiest ones are named


def _files(entries):
    return ui.many(len(entries), "file") + f", {ui.size(sum(entry.size_bytes for entry in entries))}"


class Status:
    """Looks at the open torrents; its texts say what it saw last."""

    def __init__(self, held, stats):
        self.held, self.stats = held, stats
        self.started = time.monotonic()  # stands still while the computer sleeps, on Linux and macOS
        self.leechers = set()  # addresses that got anything from us in this run; only their number is shown
        self.last_upload = None
        self.sent = self.connected = 0
        self.pulling = {}  # infohash -> addresses that receive bytes right now
        self.row = {"torrents": []}

    def look(self):
        self.row, statuses = self.stats.snapshot_with_statuses()
        self.pulling, self.connected = {}, 0
        for torrent in self.row["torrents"]:
            state = statuses[torrent["infohash"]].state
            if not (torrent["upload_Bps"] or torrent["download_Bps"] or state == lt.torrent_status.downloading):
                self.connected += torrent["peers"]
                continue  # asking for the peers costs more than all the rest
            with contextlib.suppress(Exception):  # removed meanwhile
                peers = self.stats.handles[torrent["infohash"]].get_peer_info()
                # Neither a web seed nor an address that has not answered is a connected peer.
                self.connected += sum(
                    peer.connection_type == peer.standard_bittorrent
                    and not peer.flags & (peer.connecting | peer.handshake)
                    for peer in peers
                )
                self.leechers |= {peer.ip[0] for peer in peers if peer.total_upload}
                if now := {peer.ip[0] for peer in peers if peer.payload_up_speed and not peer.flags & peer.seed}:
                    self.pulling[torrent["infohash"]] = now
        if self.row["uploaded_bytes"] > self.sent:
            self.sent, self.last_upload = self.row["uploaded_bytes"], time.monotonic()

    def rows(self, width):
        """(label, text) for each line, no text wider than this if a shorter one says it: always the same three
        rows, then the models being pulled."""
        rows = [("seeding", self.seeding()), ("up", self.up()), ("down", self.down())]
        rows = [(label, next((text for text in texts if len(text) <= width), texts[-1])) for label, texts in rows]
        return rows + ([("", self.models(width))] if self.pulling else [])

    # Each of these three returns its texts, the fullest first.

    def seeding(self):
        """The files that peers can get from us, those they cannot get yet, and how long this run lasts."""
        seen, whole = self.stats.statuses, [entry for entry in self.held.entries if not entry.partial]
        failed = [e for e in whole if e.infohash in seen and seen[e.infohash].errc.value()]
        checking = [e for e in whole if e.infohash in seen and seen[e.infohash].state in _CHECKING and e not in failed]
        # Without its .torrent, a peer has to send the file list before the files can be checked and offered.
        unlisted = [e for e in whole if e.infohash in seen and not seen[e.infohash].has_metadata and e not in failed]
        ready = [e for e in whole if e.infohash in seen and e not in checking + failed + unlisted]
        models = f"from {ui.many(len({e.repo_id for e in ready}), 'model')}"
        long = f" | checking {_files(checking)}" if checking else ""
        long += f" | {ui.many(len(unlisted), 'file')} without a .torrent" if unlisted else ""
        long += f" | {ui.many(len(failed), 'file')} with a disk error" if failed else ""
        short = f", checking {len(checking)}" if checking else ""
        short += f", {len(unlisted)} without a .torrent" if unlisted else ""
        short += f", {len(failed)} failed" if failed else ""
        running = f"running {self.running()}"
        return [
            f"{_files(ready)}, {models} | {running}{long}",
            f"{_files(ready)}, {models}{short} | {running}",
            f"{ui.many(len(ready), 'file')} {models}{short} | {running}",
        ]

    def up(self):
        """Who gets bytes from us right now, and what this run has sent."""
        sent, peers = f"{ui.size(self.sent)} sent", f"{ui.many(self.connected, 'peer')} connected"
        if self.pulling:
            leechers = ui.many(len(set().union(*self.pulling.values())), "leecher")
            now = f"{ui.size(self.row['upload_Bps'])}/s to {leechers}"
            return [f"{now} | {sent} | {peers}", f"{now} | {sent}"]
        if self.last_upload:
            sent += f", last {ui.duration(time.monotonic() - self.last_upload)} ago"
        now = "0 B/s, nobody is downloading"
        return [f"{now} from you right now | {sent} | {peers}", f"{now} | {sent} | {peers}", f"{now} | {sent}"]

    def down(self):
        """What we download right now, or why nothing and when pf looks again."""
        plan, now = self.stats.plan, "0 B/s"  # libtorrent's rate takes a while to fall to zero after the last download
        if downloads := sum(status.state == lt.torrent_status.downloading for status in self.stats.statuses.values()):
            return [f"{ui.size(self.row['download_Bps'])}/s, {ui.many(downloads, 'download')}"]
        if plan["next_plan_at"] is None:  # without a budget pf only waits, and never looks
            return [now if plan["phase"] == "waiting" else f"{now} | looking for new files"]
        left = ui.duration(max(plan["next_plan_at"] - time.time(), 0))
        if plan["phase"] == "retry":
            return [f"{now} | the last check for new files failed, next try in {left}", f"{now} | next try in {left}"]
        why = ["budget full"] if plan["budget_skips"] else []
        why += [f"{ui.many(plan['failures'], 'download')} failed"] if plan["failures"] else []
        why = f"{now} | {', '.join(why) or 'all downloads done'}, next check"
        return [f"{why} for new files in {left}", f"{why} in {left}"]

    def models(self, width):
        """The models being pulled, fastest first, as many as fit."""
        names = {entry.infohash: ui.printable(entry.repo_id) for entry in self.held.entries}
        rows = [row for row in self.row["torrents"] if row["infohash"] in self.pulling]
        rows.sort(key=lambda row: -row["upload_Bps"])
        names = [names.get(row["infohash"], "?") for row in rows]
        rates = [f"  {ui.size(row['upload_Bps'])}/s to {len(self.pulling[row['infohash']])}" for row in rows]
        for count in range(min(len(rows), MODELS), 0, -1):
            more = f" and {len(rows) - count} more" if count < len(rows) else ""
            text = " | ".join(map("".join, zip(names[:count], rates, strict=False))) + more
            if len(text) <= width:
                return text
        room = max(int(width) - len(rates[0] + more) - 3, 0)
        return f"{names[0][:room]}...{rates[0]}{more}"

    def running(self):
        return ui.duration(time.monotonic() - self.started)

    def closing(self):
        sent = self.stats.snapshot()["uploaded_bytes"]
        to = f" to {ui.many(len(self.leechers), 'leecher')}" if self.leechers else ""  # one may come and go unseen
        return f"seeded for {self.running()}, sent {ui.size(sent) if sent else 'nothing: nobody downloaded'}{to}"


class Terminal:
    """Keeps a block of lines below everything pf prints. While it is open, sys.stdout and sys.stderr go through it,
    and the download bars are drawn as lines of the block."""

    def __init__(self, status):
        self.status, self.drawn, self.lock, self.open = status, [], threading.RLock(), True
        self.streams = sys.stdout, sys.stderr

    def __enter__(self):
        sys.stdout, sys.stderr = (Above(self, stream) for stream in self.streams)
        return self

    def __exit__(self, *_):
        with self.lock:
            self.open = False
            above, (sys.stdout, sys.stderr) = (sys.stdout, sys.stderr), self.streams
            for stream, real in zip(above, self.streams, strict=True):
                self.put(stream.rest, real)  # a line without its end

    def put(self, text="", stream=None, lines=()):
        """Print text where the block was, and the block with these lines below it."""
        out, (width, height) = self.streams[1], shutil.get_terminal_size()
        with self.lock:
            # A terminal made narrower has wrapped the lines that are there.
            rows = min(sum(-(-max(len(line), 1) // width) for line in self.drawn), height - 1)
            # Line by line: tmux keeps a copy of all that is erased from the top of the window downwards.
            out.write("\r\x1b[2K" + "\x1b[A\x1b[2K" * rows if rows else "")
            if text:
                out.flush()
                stream.write(text)
                stream.flush()
            self.drawn = [
                line if len(line) < width else line[: max(width - 4, 0)] + "..." for line in lines[: height - 1]
            ]
            out.write("".join(f"{line}\n" for line in self.drawn))
            out.flush()

    def show(self):
        # Below the facts pf printed at the start, in the same columns.
        rows = self.status.rows(shutil.get_terminal_size().columns - 1 - 16)
        lines = [f"    {label:<10}  {text}".encode("ascii", "backslashreplace").decode() for label, text in rows]
        lines.insert(0, "")
        lines += ui.bars()  # before the lock: ui.say() holds the lock of the bars while it waits for this one
        with self.lock:
            if self.open:
                self.put(lines=lines)


class Above:
    """A stream whose lines appear above the block."""

    def __init__(self, terminal, stream):
        self.terminal, self.stream, self.rest = terminal, stream, ""
        self.bars = Path(os.devnull).open("w", encoding="utf-8")  # noqa: SIM115  the bars write here

    def write(self, text):
        with self.terminal.lock:
            whole, newline, self.rest = (self.rest + text).rpartition("\n")
            if newline:
                self.terminal.put(whole + newline, self.stream, self.terminal.drawn)
        return len(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


@contextlib.contextmanager
def shown(held, stats, redraw=True):
    """Show the status while pf seeds, and one closing line at the end. redraw: False to print plain lines only."""
    if ui.QUIET:
        yield
        return
    status, stop = Status(held, stats), threading.Event()
    redraw = redraw and ui.redraws(sys.stdout) and ui.redraws(sys.stderr)

    def end():
        if stop.is_set():
            return
        stop.set()
        with contextlib.suppress(Exception):  # nor may it get in the way of the stop
            if redraw:
                terminal.__exit__()
            if stats.previous:  # any torrent was open
                print(f"[pirateface] smart-seed: {status.closing()}", file=sys.stderr, flush=True)

    def follow():
        plain = time.monotonic() + PLAIN_SECONDS
        while not stop.wait(LOOK_SECONDS):
            try:
                status.look()
                if redraw:
                    terminal.show()
                elif time.monotonic() >= plain and status.row["torrents"]:
                    line = " | ".join(f"{label} {text}".strip() for label, text in status.rows(math.inf))
                    ui.say(f"[pirateface] smart-seed: {line}", sys.stderr)
                    plain = time.monotonic() + PLAIN_SECONDS
            except Exception as e:  # what is shown must never take down a running seeder
                end()
                print(f"[pirateface] smart-seed: stopped showing the status: {e}", file=sys.stderr)

    def terminated(number, _frame):
        last = threading.Thread(target=end, daemon=True)
        last.start()
        last.join(1)  # a terminal that takes no output (Ctrl-S, a lost connection) must not keep pf alive
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    terminal = Terminal(status).__enter__() if redraw else None
    main = threading.current_thread() is threading.main_thread()
    if ours := main and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
        signal.signal(signal.SIGTERM, terminated)
    threading.Thread(target=follow, daemon=True).start()
    try:
        yield
    finally:
        end()
        if ours:  # libtorrent may take its time to stop, and Python's handlers do not run meanwhile
            signal.signal(signal.SIGTERM, signal.SIG_DFL)

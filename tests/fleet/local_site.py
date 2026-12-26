"""A Pirate Face site on loopback for tests that run pf seed --budget as a user does: one plan, its .torrents and a
web seed per model. Nothing leaves this machine."""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import warnings
from pathlib import Path

import libtorrent as lt

SRC = Path(__file__).parents[2] / "src"
# The public trackers are the one address PF_API does not replace.
PF = "from pirateface.client import api; api.TRACKERS[:] = {}; {}\nfrom pirateface import cli; cli.main()"


def listening_session(settings):
    """A libtorrent session that other sessions can reach. On Windows another program may have the UDP port of the
    number that the system picked, and libtorrent then does not listen at all."""
    for _ in range(300):
        session = lt.session(settings)
        if session.listen_port():
            return session
    raise OSError("no port to listen on")


class LocalSite:
    """models: {repo id: {path: bytes}}, in plan order. listed: the plan's paths of a model, default all of them.
    slow: repo ids whose bytes are not sent before release(); as a dict, the bytes per second until then."""

    def __init__(self, test, models, listed=None, slow=()):
        self.root = Path(test.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.fleet = self.root / "cache" / "fleet"
        self.slow = {repo_id: threading.Event() for repo_id in slow}
        self.rates = slow if isinstance(slow, dict) else {}
        self.hang = set()  # paths of .torrents not answered before released is set
        test.addCleanup(self.release)
        self.asked = []  # the repo id of every request for a model's bytes
        self.beats = []
        self.evict = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler(list(models)))
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.server.handle_error = lambda *_: None  # pf was stopped during an answer
        self.torrents, self.models = {}, []
        self.cut = None  # answer a request with this many bytes, then nothing until released is set
        self.cut_path = ""  # only for files whose path ends so
        self.plans = 0  # plans sent
        self.hold_torrents = False  # answer no .torrent until released is set
        self.released = threading.Event()
        test.addCleanup(self.released.set)
        self.sent = 0  # bytes of model files
        self.announced = False
        self.port = None  # where pf listens, as announced
        self.peers = {}  # {info hash as announced: port on this machine}
        for number, (repo_id, files) in enumerate(models.items()):
            infohash = self._torrent(f"model-{number}", files)
            listing = [
                {"path": path, "size_bytes": len(files.get(path, b"")), "seeders": 1}
                for path in (listed or {}).get(repo_id, files)
            ]
            self.models.append({"repo_id": repo_id, "infohash": infohash, "files": listing})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _torrent(self, name, files):
        folder = self.root / "web" / name
        for path, data in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_bytes(data)
        with warnings.catch_warnings(action="ignore", category=DeprecationWarning):
            storage = lt.file_storage()
            lt.add_files(storage, str(folder))
            torrent = lt.create_torrent(storage, 16 * 1024)
        torrent.add_url_seed(f"{self.url}/web/")
        lt.set_piece_hashes(torrent, str(folder.parent))
        data = lt.bencode(torrent.generate())
        infohash = str(lt.torrent_info(data).info_hashes().v1)
        self.torrents[f"/api/torrents/{infohash}.torrent"] = data
        return infohash

    def _handler(site, repo_ids):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def answer(self, status, body, cut=None, pause=None, **headers):
                self.send_response(status)
                for name, value in {"Content-Length": len(body), **headers}.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                for at in range(0, len(body[:cut]), 4096):
                    self.wfile.write(body[:cut][at : at + 4096])
                    if pause:
                        pause(at + 4096)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/heartbeat"):
                    site.beats.append(body)
                plan = {"budget_bytes": 1 << 30, "allocated_bytes": 0, "models": site.models, "evict": site.evict}
                site.plans += self.path.endswith("/plan")
                self.answer(200, json.dumps(plan).encode())

            def do_HEAD(self):
                self.answer(200, b"")

            def do_GET(self):
                if self.path in site.hang:
                    site.released.wait()
                if self.path in site.torrents:
                    if site.hold_torrents:
                        site.released.wait()
                    return self.answer(200, site.torrents[self.path])
                if self.path.startswith("/announce"):
                    if "event=stopped" in self.path:  # a tracker that does not answer the goodbye
                        site.released.wait()
                        self.close_connection = True
                        return None
                    site.announced = True
                    query = dict(part.split("=", 1) for part in self.path.partition("?")[2].split("&") if "=" in part)
                    site.port = int(query["port"])
                    port = site.peers.get(urllib.parse.unquote_to_bytes(query["info_hash"]))
                    peers = b"\x7f\0\0\x01" + port.to_bytes(2, "big") if port else b""
                    return self.answer(200, lt.bencode({b"interval": 1800, b"peers": peers}))
                if not self.path.startswith("/web/"):
                    return self.answer(404, b"")
                folder = self.path.split("/")[2]
                repo_id = repo_ids[int(folder.removeprefix("model-"))]
                site.asked.append(repo_id)
                rate = site.rates.get(repo_id)
                if repo_id in site.slow and not rate:
                    site.slow[repo_id].wait()
                data = (site.root / urllib.parse.unquote(self.path[1:])).read_bytes()
                first, last = self.headers["Range"].removeprefix("bytes=").split("-")
                body = data[int(first) : int(last) + 1]
                cut = site.cut if self.path.endswith(site.cut_path) else None
                site.sent += len(body[:cut])
                pause = None
                if rate:
                    # Paced against the clock, not by one sleep per 4 kB: a sleep can run long (we measured over
                    # twice as long on a Mac), and the time lost is made up afterwards instead of lowering the rate.
                    begun = time.monotonic()

                    def pause(sent):
                        site.slow[repo_id].wait(max(0.0, begun + sent / rate - time.monotonic()))

                self.answer(206, body, cut, pause, Content_Range=f"bytes {first}-{last}/{len(data)}")
                if cut is not None:
                    site.released.wait()
                    self.close_connection = True

            def log_message(self, *args):
                pass

        return Handler

    def release(self, *repo_ids):
        """Send the bytes of these slow models, default all of them."""
        for repo_id in repo_ids or self.slow:
            self.slow[repo_id].set()

    def held(self):
        """The repo ids whose files the manifest records as whole."""
        try:
            entries = json.loads((self.fleet / "state.json").read_text())["entries"]
        except OSError:  # not there yet, or on Windows just being replaced
            return set()
        return {entry["repo_id"] for entry in entries} - {entry["repo_id"] for entry in entries if entry["partial"]}

    def pf_seed(self, *options, terminal=None, tracker=False, poll=None, environ=None, setup=""):
        """pf seed --budget in its own process, stdout and stderr in one pipe. terminal: a file descriptor to use
        for all three instead. tracker: announce to this site. poll: seconds between two plans.
        setup: Python to run before it."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PF_", "PIRATEFACE_"))}
        env |= {
            "PYTHONPATH": str(SRC),
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
            "HOME": str(self.root),
            "USERPROFILE": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "PF_API": self.url,
            "HF_ENDPOINT": self.url,  # smart-seed asks whether Hugging Face answers when nothing arrived: stay local
            "PF_CACHE": str(self.root / "cache"),
            "PF_LISTEN": "127.0.0.1:0",
            "PF_NO_DHT": "1",
        } | (environ or {})
        code = PF.format([f"{self.url}/announce"] if tracker else [], setup)
        if poll:
            code = f"from pirateface.fleet import runner; runner.POLL_SECONDS = {poll}; {code}"
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                code,
                "seed",
                "--budget",
                "1G",
                *options,
            ],
            env=env,
            stdin=terminal or subprocess.DEVNULL,
            stdout=terminal or subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

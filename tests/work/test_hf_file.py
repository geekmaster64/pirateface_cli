"""How pf work reads a file from Hugging Face, against local servers: one is Hugging Face, one its download server.
hf_xet is a stand-in with the same calls."""

import _thread
import contextlib
import hashlib
import http.server
import importlib.metadata
import io
import os
import socket
import struct
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import hf_xet

from pirateface import config, ui
from pirateface.seed import hub
from pirateface.work import hf_file, source
from pirateface.work.errors import WorkError, WorkUnreachable

DATA = bytes(range(256)) * 160  # 40,960 bytes
LINE = "The download from Hugging Face is stuck, trying another way"


class Handler(http.server.BaseHTTPRequestHandler):
    """Answers with DATA, or with the server's next planned answer: an HTTP status with headers, "hangs" before
    the first byte, "stops" halfway through the body, "drops" or "resets" the connection there, is "slow", "trickles", is "cut" in a chunked body, or is
    "unsized": it does not say its length."""

    def do_GET(self):
        server = self.server
        server.seen.append((self.path, self.headers["Range"], self.headers["Authorization"]))
        plan = server.plan.pop(0) if server.plan else server.always
        if plan == "cut":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5000\r\n" + DATA[:20480][:10_000])
            return
        if plan == "hangs":
            server.released.wait(20)
            return
        if isinstance(plan, tuple):
            status, headers = plan
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        wanted, start, end = self.headers["Range"], 0, len(DATA) - 1
        if wanted:
            start, end = map(int, wanted.removeprefix("bytes=").split("-"))
        body = DATA[start : end + 1]
        self.send_response(206 if wanted else 200)
        if plan != "unsized":
            self.send_header("Content-Length", str(len(body)))
        if wanted:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
        self.end_headers()
        if plan == "slow":
            for at in range(0, len(body), 4096):
                self.wfile.write(body[at : at + 4096])
                time.sleep(0.15)
            return
        if plan == "trickles":
            for byte in body[:200]:
                self.wfile.write(bytes([byte]))
                time.sleep(0.05)
            return
        self.wfile.write(body[: len(body) // 2] if plan in ("stops", "drops", "resets") else body)
        if plan == "resets":
            self.wfile.flush()
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
            )
            self.connection.close()
        if plan == "stops":
            server.released.wait(20)

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # pf hangs up on purpose


class Xet:
    """hf_xet. fails: what the next reads do after 10,000 bytes, "stalls" until the session is aborted or "breaks"."""

    def __init__(self):
        self.fails, self.reads, self.tokens, self.settings, self.aborted = [], [], [], {}, 0

    def XetConfig(self):
        return SimpleNamespace(with_config=lambda settings: settings)

    def XetFileInfo(self, digest, size):
        return digest, size

    def XetSession(self, config):
        self.settings, aborted = config, threading.Event()

        def abort():
            self.aborted += 1
            aborted.set()

        def stream(info, start, end):
            self.reads.append((info, start, end))
            fails = self.fails.pop(0) if self.fails else None
            yield DATA[start : min(start + 10_000, end)]
            if fails:
                if fails == "stalls":
                    aborted.wait(20)
                raise RuntimeError("Internal Writer Error")
            yield DATA[start + 10_000 : end]

        def group(token_refresh_url, token_refresh_headers):
            self.tokens.append((token_refresh_url, token_refresh_headers.get("Authorization")))
            return SimpleNamespace(download_stream=stream)

        return SimpleNamespace(new_download_stream_group=group, sigint_abort=abort)


class HuggingFace(unittest.TestCase):
    def setUp(self):
        self.released = threading.Event()
        self.hub, self.cdn = self.serve(), self.serve()
        self.addCleanup(self.released.set)
        self.address = f"http://127.0.0.1:{self.hub.server_port}"
        self.redirect = {"Location": f"http://127.0.0.1:{self.cdn.server_port}/link"}
        self.hub.always = (302, self.redirect)
        self.xet = Xet()
        self.enterContext(mock.patch.dict(sys.modules, {"hf_xet": self.xet}))
        self.version = self.enterContext(mock.patch.object(importlib.metadata, "version", return_value="1.7.0"))
        self.enterContext(
            mock.patch.dict(os.environ, {"HF_TOKEN": "secret", "no_proxy": "*", "HF_HUB_DISABLE_XET": ""})
        )
        self.enterContext(mock.patch.object(hub, "HF", self.address))
        self.enterContext(mock.patch.object(ui, "_announced", set()))
        short = {"BUDGET": 3.0, "STALL": 0.4, "FIRST_WAIT": 0.3, "LONG_WAIT": 0.8, "backoff": lambda failures: 0.01}
        short |= {"WINDOW": 0.8, "CHUNK": 4096}
        self.enterContext(mock.patch.object(config, "MIN_RATE_BPS", 10_000))
        for name, value in {**short, "_xet": hf_file._Xet()}.items():
            self.enterContext(mock.patch.object(hf_file, name, value))

    def serve(self):
        server = Server(("127.0.0.1", 0), Handler)
        server.seen, server.plan, server.always, server.released = [], [], None, self.released
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def in_xet(self, host=None):
        self.auth = f"{host or self.address}/api/models/org/model/xet-read-token/abc"
        self.redirect |= {
            "X-Linked-Size": str(len(DATA)),
            "X-Xet-Hash": "d1",
            "Link": f'<{self.auth}>; rel="xet-auth", <https://cas.test/>; rel="other"',
        }

    def read(self, offset=0, size=40_960, limiter=None):
        """Read the file from offset, check it, and return what pf printed."""
        out, ended = io.StringIO(), []
        args = ("org/model", "main", "f", lambda n: None, lambda *a: ended.append(a))
        with (
            contextlib.redirect_stdout(out),
            source.open_file(*args, limiter, offset=offset, expected_size=size) as stream,
        ):
            data = b"".join(iter(lambda: stream.read(16384), b""))
        self.assertEqual(data, DATA[offset:])
        self.assertEqual(ended, [("f", hashlib.sha256(data).hexdigest(), len(DATA))])
        return out.getvalue()

    def ranges(self, server):
        return [wanted for _path, wanted, _token in server.seen]


class PlainLink(HuggingFace):
    def test_a_file_hugging_face_serves_itself_takes_one_request_without_a_range(self):
        self.hub.always = None
        self.read()
        self.assertEqual(self.hub.seen, [("/org/model/resolve/main/f", None, "Bearer secret")])

    def test_the_token_stays_on_hugging_face(self):
        self.hub.plan = [(307, {"Location": "/moved"})]
        self.assertEqual(self.read(), "")
        self.assertEqual([seen[::2] for seen in self.hub.seen], [(seen[0], "Bearer secret") for seen in self.hub.seen])
        self.assertEqual(self.cdn.seen, [("/link", None, None)])

    def test_a_resumed_file_starts_at_its_offset(self):
        self.read(offset=16384)
        self.assertEqual(self.ranges(self.cdn), ["bytes=16384-40959"])

    def test_a_large_file_is_asked_for_in_pieces(self):
        with mock.patch.object(hf_file, "PIECE", 20_000):
            self.read()
        self.assertEqual(self.ranges(self.cdn), ["bytes=0-19999", "bytes=20000-39999", "bytes=40000-40959"])

    def test_a_body_that_ends_or_stops_halfway_goes_on_where_it_stopped(self):
        self.cdn.plan = ["drops", "stops"]
        self.assertEqual(self.read(), "")
        self.assertEqual(self.ranges(self.cdn), [None, "bytes=20480-40959", "bytes=30720-40959"])

    def test_a_reset_or_a_chunked_body_cut_short_goes_on(self):
        for plan in ("resets", "cut"):
            with self.subTest(plan):
                self.cdn.seen.clear()
                self.cdn.plan = [plan]
                self.read()
                self.assertEqual(len(self.cdn.seen), 2)

    def test_only_a_file_larger_than_a_piece_takes_ranges(self):
        for piece, count in ((len(DATA) + 1, 1), (len(DATA), 1), (len(DATA) - 1, 2)):
            with self.subTest(piece=piece), mock.patch.object(hf_file, "PIECE", piece):
                self.cdn.seen.clear()
                self.read()
                self.assertEqual((len(self.cdn.seen), None in self.ranges(self.cdn)), (count, count == 1))

    def test_a_link_that_is_refused_is_replaced_once(self):
        self.cdn.plan = [(503, {}), (403, {})]
        self.read()
        self.assertEqual((len(self.hub.seen), len(self.cdn.seen)), (3, 3))
        self.hub.seen.clear()
        self.cdn.always = (403, {})
        with self.assertRaisesRegex(WorkError, r"f: Hugging Face refused the request \(403\)") as raised:
            self.read()
        self.assertNotIsInstance(raised.exception, WorkUnreachable)
        self.assertEqual(len(self.hub.seen), 2)

    def test_a_refusal_by_hugging_face_is_final(self):
        self.hub.always = (404, {})
        with self.assertRaisesRegex(WorkError, r"refused the request \(404\)"):
            self.read()
        self.assertEqual(len(self.hub.seen), 1)

    def test_a_file_of_another_size_is_refused(self):
        for offset in (0, 16384):
            with (
                self.subTest(offset=offset),
                self.assertRaisesRegex(WorkError, "40960 bytes from Hugging Face, not 50"),
            ):
                self.read(offset=offset, size=50_000)

    def test_a_redirect_whose_size_is_not_a_number_is_refused(self):
        for linked in ("junk", "40960 bytes", "12.5", "1 2"):
            with self.subTest(linked=linked):
                self.redirect["X-Linked-Size"] = linked
                with self.assertRaisesRegex(WorkError, "not a number"):
                    self.read()
        self.assertEqual((self.xet.reads, self.cdn.seen), ([], []))

    def test_an_answer_longer_than_the_file_is_refused(self):
        self.cdn.always = "unsized"
        with self.assertRaisesRegex(WorkError, "f is more than 30000 bytes"):
            self.read(size=30_000)

    def test_a_slow_download_may_take_longer_than_the_budget(self):
        self.cdn.always = "slow"
        with mock.patch.object(hf_file, "BUDGET", 0.7):
            self.read()
        self.assertEqual(len(self.cdn.seen), 1)


class Limits(HuggingFace):
    def give_up(self, message):
        """Seconds until pf gives the file up for this round."""
        started = time.monotonic()
        with self.assertRaisesRegex(WorkUnreachable, message):
            self.read()
        return time.monotonic() - started

    def test_whatever_hangs_or_fails_the_budget_ends_it(self):
        cases = {
            "Hugging Face hangs": ("hangs", None, False),
            "the link hangs": ((302, self.redirect), "hangs", False),
            "both routes hang": ((302, self.redirect), "hangs", True),
            "the link trickles": ((302, self.redirect), "trickles", False),
            "the link trickles, Xet hangs": ((302, self.redirect), "trickles", True),
            "Hugging Face trickles": ("trickles", None, False),
            "server errors": ((302, self.redirect), (504, {}), True),
        }
        for name, (self.hub.always, self.cdn.always, in_xet) in cases.items():
            with self.subTest(name):
                if in_xet:
                    self.in_xet()
                    self.xet.XetSession = mock.Mock(side_effect=RuntimeError("no session"))
                with mock.patch.object(hf_file, "BUDGET", 2.0), mock.patch.object(hf_file, "backoff", lambda n: 0.2):
                    self.assertLess(self.give_up("could not read f from Hugging Face"), 3.5)

    def test_a_trickle_goes_on_by_the_other_route(self):
        self.in_xet()
        hf_file._xet.resting_until = time.monotonic() + 60
        self.cdn.always = "trickles"
        self.assertEqual(self.read().count(LINE), 1)
        self.assertEqual(len(self.xet.reads), 1)
        self.assertGreater(self.xet.reads[0][1], 0)  # what trickled in is kept

    def test_the_limit_the_user_set_is_not_a_trickle(self):
        """At a rate below the minimum, with every byte there in time."""
        with mock.patch.object(config, "MIN_RATE_BPS", 60_000), mock.patch.object(hf_file, "BUDGET", 1.0):
            self.assertEqual(self.read(limiter=source.RateLimiter(15_000)), "")
        self.assertEqual(len(self.cdn.seen), 1)

    def test_files_read_at_the_same_time_share_the_minimum_rate(self):
        """Each at 27 KB/s: too slow for one file at 80 KB/s, enough for ten."""
        self.cdn.always = "slow"
        with mock.patch.object(config, "MIN_RATE_BPS", 80_000), mock.patch.object(hf_file, "WINDOW", 0.6):
            with mock.patch.object(hf_file, "_reading", set(range(9))):
                self.read()
            self.assertEqual(len(self.cdn.seen), 1)
            self.read()
        self.assertGreater(len(self.cdn.seen), 2)

    def test_the_public_check_returns_the_paths_of_the_repo(self):
        """The runner compares them with a job that an older pf saved."""
        siblings = [{"rfilename": "a.bin"}, {"rfilename": "id_ed25519"}, {"rfilename": 1}, "junk"]
        for data, names in (({"siblings": siblings}, ["a.bin", "id_ed25519"]), ({}, []), ({"siblings": None}, [])):
            with self.subTest(data=data), mock.patch.object(hf_file, "request_json", return_value=(200, data)):
                self.assertEqual(hf_file.ensure_public_repo("org/model", "main"), names)

    def test_a_retry_after_beyond_the_budget_is_not_waited_out(self):
        self.hub.always = (429, {"Retry-After": "60"})
        self.assertLess(self.give_up("rate limiting this run"), 1)
        self.assertEqual(len(self.hub.seen), 1)


class XetFirst(HuggingFace):
    def setUp(self):
        super().setUp()
        self.in_xet()

    def test_a_file_in_xet_is_read_there(self):
        self.assertEqual(self.read(), "")
        self.read(offset=16384)
        self.assertEqual(self.xet.reads, [(("d1", len(DATA)), start, len(DATA)) for start in (0, 16384)])
        self.assertEqual(self.xet.tokens, [(self.auth, "Bearer secret")])  # one session for both
        self.assertFalse(self.xet.settings["telemetry.enabled"])
        self.assertEqual((self.cdn.seen, self.xet.aborted), ([], 0))

    def test_a_client_that_is_too_old_or_of_unknown_version_is_not_used(self):
        """hf_xet 1.6 freezes the whole process in a stall."""
        missing = importlib.metadata.PackageNotFoundError("hf-xet")
        for version in ("1.6.0", "1.6.99", "0.9.0", "", "junk", None, missing):
            with self.subTest(version=version):
                self.version.side_effect = [version]
                self.xet.reads.clear()
                self.assertEqual(self.read(), "")
                self.assertEqual(self.xet.reads, [])
        for version in ("1.7.0", "1.10.2", "2.0"):
            with self.subTest(version=version):
                self.version.side_effect = [version]
                self.xet.reads.clear()
                self.read()
                self.assertEqual(len(self.xet.reads), 1)

    def test_a_client_that_cannot_be_imported_is_not_used(self):
        for error in (ImportError("no module"), OSError("wrong architecture"), RuntimeError("broken")):
            finder = SimpleNamespace(find_spec=mock.Mock(side_effect=error))
            with self.subTest(error=error), mock.patch.object(sys, "meta_path", [finder, *sys.meta_path]):
                sys.modules.pop("hf_xet", None)
                self.cdn.seen.clear()
                self.assertEqual(self.read(), "")
                self.assertEqual((self.xet.reads, len(self.cdn.seen)), ([], 1))

    def test_a_file_of_another_size_is_refused_before_a_byte_is_read(self):
        for real in (len(DATA) + 1000, len(DATA) - 1):
            for offset in (0, 16384):
                self.redirect["X-Linked-Size"] = str(real)
                with self.subTest(real=real, offset=offset), self.assertRaisesRegex(WorkError, f"{real} bytes from"):
                    self.read(offset=offset)
        self.assertEqual((self.xet.reads, self.cdn.seen), ([], []))

    def test_a_file_whose_size_the_redirect_does_not_say_takes_the_plain_link(self):
        del self.redirect["X-Linked-Size"]
        self.read()
        self.assertEqual((self.xet.reads, len(self.cdn.seen)), ([], 1))

    def test_the_installed_client_takes_every_setting_and_has_telemetry_off(self):
        self.xet.XetConfig = hf_xet.XetConfig
        self.read()
        self.assertEqual(len(self.xet.reads), 1)
        self.assertIs(self.xet.settings.get("telemetry.enabled"), False)
        self.assertEqual(self.xet.settings.get("reconstruction.download_buffer_limit"), hf_file.XET_BUFFER)

    def test_a_read_that_stalls_or_breaks_goes_on_with_the_plain_link(self):
        for fails in ("stalls", "breaks"):
            with self.subTest(fails):
                hf_file._xet.resting_until = 0.0
                self.cdn.seen.clear()
                self.xet.fails, self.xet.aborted = [fails], 0
                self.assertEqual(self.read().count(LINE), fails == "stalls")  # one line for one outage
                self.assertEqual(self.ranges(self.cdn), ["bytes=10000-40959"])
                self.assertEqual(self.xet.aborted, 1)

    def test_after_a_failure_the_next_file_starts_with_the_plain_link_and_can_come_back(self):
        self.xet.fails = ["breaks"]
        self.read()
        self.cdn.plan = ["hangs"]
        self.read()
        self.assertEqual([start for _info, start, _end in self.xet.reads], [0, 0])
        self.assertEqual(self.ranges(self.cdn), ["bytes=10000-40959", None])

    def test_stalls_leave_no_threads(self):
        self.xet.fails = ["stalls"] * 5
        for _ in range(5):
            hf_file._xet.resting_until = 0.0
            self.read()
        deadline = time.monotonic() + 5
        while (left := [t for t in threading.enumerate() if t.name == "pf-xet"]) and time.monotonic() < deadline:
            left[0].join(0.1)
        self.assertEqual((left, self.xet.aborted), ([], 5))

    def test_ctrl_c_during_a_stall_ends_the_read(self):
        self.xet.fails = ["stalls"]
        started = time.monotonic()
        with mock.patch.object(hf_file, "STALL", 20.0), self.assertRaises(KeyboardInterrupt):
            threading.Timer(0.5, _thread.interrupt_main).start()
            self.read()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.xet.aborted, 1)

    def test_the_token_is_not_offered_to_another_host(self):
        self.in_xet("https://elsewhere.test")
        self.read()
        self.assertEqual((self.xet.tokens, len(self.cdn.seen)), ([], 1))

    def test_without_the_client_or_with_xet_turned_off_the_plain_link_is_used(self):
        for change in (
            mock.patch.dict(sys.modules, {"hf_xet": None}),
            mock.patch.dict(os.environ, HF_HUB_DISABLE_XET="1"),
        ):
            with change:
                self.assertEqual(self.read(), "")
        self.assertEqual((self.xet.reads, len(self.cdn.seen)), ([], 2))


if __name__ == "__main__":
    unittest.main()

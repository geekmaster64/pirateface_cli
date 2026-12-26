"""Tests for the qBittorrent client against a local stub of its Web API.

The bug these pin: pf seed asked qBittorrent to add a torrent that was already there. qBittorrent
refuses or ignores a duplicate, and the client then deleted the PRE-EXISTING torrent as if it were
the one it had just added.
"""

import contextlib
import http.server
import io
import json
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from pirateface.seed import command, hybrid, package
from pirateface.seed.clients import AlreadyPresent, QBittorrent
from pirateface.seed.clients.common import RecheckStatus
from pirateface.seed.user import SeedError

TRACKERS = ["udp://tracker.test:6969/announce"]


def _sample_torrent():
    """(data, v1, v2) of a small real hybrid torrent, so package.info() can read its infohashes."""
    tmp = tempfile.TemporaryDirectory()
    root = pathlib.Path(tmp.name) / "acme-model"
    (root / "UD-Q8_K_XL").mkdir(parents=True)
    (root / "UD-Q8_K_XL" / "part-00001.gguf").write_bytes(b"A" * 3000)
    data, v1, v2 = hybrid.build(root, TRACKERS, ["UD-Q8_K_XL/part-00001.gguf"])
    _KEEP.append(tmp)
    return data, v1, v2


_KEEP = []
DATA, V1, V2 = _sample_torrent()


def _row(torrent_hash, save_path, *, state="uploading", progress=1.0, amount_left=0, v1=None, v2=""):
    return {
        "hash": torrent_hash,
        "infohash_v1": torrent_hash if v1 is None else v1,
        "infohash_v2": v2,
        "name": "model",
        "save_path": save_path,
        "state": state,
        "progress": progress,
        "amount_left": amount_left,
    }


class _Stub:
    """A qBittorrent Web API stub: rows for torrents/info, a scripted torrents/add, and a call log."""

    def __init__(self, *, rows=(), add="json", recheck_complete=False, recheck_http_error=False, on_info=None):
        self.rows = {r["hash"]: dict(r) for r in rows}
        self.add_mode = add
        self.recheck_complete = recheck_complete
        self.recheck_http_error = recheck_http_error
        self.on_info = on_info
        self.calls = []
        self.deleted = []

    def save_path_from(self, body):
        marker = b'name="savepath"\r\n\r\n'
        start = body.index(marker) + len(marker)
        return body[start:].split(b"\r\n", 1)[0].decode()

    def handle_add(self, body, send):
        self.calls.append("torrents/add")
        if self.add_mode == "409":
            return send(409, b"Conflict")
        if self.add_mode == "409_race":
            # Someone else added the torrent just before us; 5.2+ answers 409.
            self.rows[V1] = _row(V1, "/seeds/someone-else", state="uploading", progress=1.0, amount_left=0)
            return send(409, b"Conflict")
        if self.add_mode == "fails_race":
            # Someone else added it before us; before 5.2 a duplicate add answers 200 with "Fails.".
            self.rows[V1] = _row(V1, "/seeds/someone-else", state="uploading", progress=1.0, amount_left=0)
            return send(200, b"Fails.")
        if self.add_mode in ("json", "text_create"):
            path = self.save_path_from(body)
            self.rows[V1] = _row(V1, path, state="stoppedUP", progress=0.0, amount_left=1)
        reply = {
            "json": json.dumps({"added_torrent_ids": [V1], "failure_count": 0, "pending_count": 0, "success_count": 1}),
            "json_empty": json.dumps(
                {"added_torrent_ids": [], "failure_count": 1, "pending_count": 0, "success_count": 0}
            ),
            "text": "Ok.",
            "text_create": "Ok.",
        }[self.add_mode]
        return send(200, reply.encode())

    def handle_recheck(self, body, send):
        self.calls.append("torrents/recheck")
        if self.recheck_http_error:
            return send(500, b"Internal Server Error")
        for row in self.rows.values():
            if self.recheck_complete:
                row.update(state="uploading", progress=1.0, amount_left=0)
            else:
                row.update(state="stalledUP", progress=0.9, amount_left=10)
        return send(200, b"Ok.")

    def handle_delete(self, body, send):
        self.calls.append("torrents/delete")
        hashes = urllib.parse.parse_qs(body.decode()).get("hashes", [""])[0]
        for h in filter(None, hashes.split("|")):
            for key in [k for k, r in self.rows.items() if h.lower() in (k.lower(), r.get("infohash_v1", "").lower())]:
                self.deleted.append(self.rows.pop(key)["hash"])
        return send(200, b"Ok.")

    def handle_start(self, body, send):
        self.calls.append("torrents/start")
        return send(200, b"Ok.")


class _QbtServer(http.server.ThreadingHTTPServer):
    stub: _Stub


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _QbtServer

    def log_message(self, format, *args):
        pass

    def _send(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        stub = self.server.stub
        path = urllib.parse.urlsplit(self.path).path
        stub.calls.append(path.removeprefix("/api/v2/"))
        if path == "/api/v2/app/version":
            return self._send(200, b"v5.3.1")
        if path == "/api/v2/torrents/info":
            if stub.on_info:
                stub.on_info()
            return self._send(200, json.dumps(list(stub.rows.values())).encode(), "application/json")
        return self._send(200, b"Ok.")

    def do_POST(self):
        stub = self.server.stub
        path = urllib.parse.urlsplit(self.path).path.removeprefix("/api/v2/")
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if path == "torrents/add":
            stub.handle_add(body, self._send)
        elif path == "torrents/recheck":
            stub.handle_recheck(body, self._send)
        elif path == "torrents/delete":
            stub.handle_delete(body, self._send)
        elif path in ("torrents/start", "torrents/resume"):
            stub.handle_start(body, self._send)
        else:
            stub.calls.append(path)
            self._send(200, b"Ok.")


class _Server:
    """Context manager: a threaded stub server plus QBT_URL pointing the client at it."""

    def __init__(self, stub):
        self.stub = stub
        self.httpd = _QbtServer(("127.0.0.1", 0), _Handler)
        self.httpd.stub = stub
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        self.env = mock.patch.dict(
            os.environ, {"QBT_URL": f"http://127.0.0.1:{self.httpd.server_address[1]}"}, clear=False
        )
        self.env.start()
        os.environ.pop("QBT_USER", None)
        return self

    def __exit__(self, *exc):
        self.env.stop()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class _Clock:
    """Stands in for the client's time module: only its own sleeps pass, so a slow machine cannot use up a limit."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Case(unittest.TestCase):
    def drive(self, stub, save_dir="/seeds/dest", timeout=0.5):
        with _Server(stub):
            qbt = QBittorrent()
            return qbt.add_paused_and_recheck(DATA, pathlib.Path(save_dir), V1, timeout=timeout)


class PreExisting(_Case):
    def test_a_preexisting_torrent_is_reported_before_the_client_is_asked_to_add(self):
        # The client already holds it, so the look raises before any torrents/add: the stub's 409 mode
        # would be the reply if it were asked, and the log proves it is not.
        stub = _Stub(rows=[_row(V1, "/seeds/original")], add="409")
        with self.assertRaises(AlreadyPresent) as caught:
            self.drive(stub)
        self.assertIn("/seeds/original", str(caught.exception))
        self.assertEqual(stub.deleted, [])
        self.assertIn(V1, stub.rows)
        self.assertNotIn("torrents/delete", stub.calls)
        self.assertNotIn("torrents/add", stub.calls)

    def test_a_preexisting_torrent_with_an_incomplete_recheck_is_reported_and_kept(self):
        stub = _Stub(rows=[_row(V1, "/seeds/original", state="stalledUP", progress=0.9, amount_left=10)])
        with self.assertRaises(AlreadyPresent) as caught:
            self.drive(stub)
        self.assertIn("/seeds/original", str(caught.exception))
        self.assertEqual(stub.deleted, [])
        self.assertIn(V1, stub.rows)

    def test_a_preexisting_torrent_at_the_same_save_dir_is_reported_and_kept(self):
        stub = _Stub(rows=[_row(V1, "/seeds/dest", state="stalledUP", progress=0.9, amount_left=10)])
        with self.assertRaises(AlreadyPresent) as caught:
            self.drive(stub, save_dir="/seeds/dest")
        self.assertIn("/seeds/dest", str(caught.exception))
        self.assertEqual(stub.deleted, [])
        self.assertIn(V1, stub.rows)
        self.assertNotIn("torrents/add", stub.calls)

    def test_a_v2_only_torrent_already_present_is_reported_and_kept(self):
        row = _row(V2[:40], "/seeds/original", v1="", v2=V2)
        stub = _Stub(rows=[row], add="409")
        # For a v2-only torrent package.info() gives v1 as 40 zeros; the row can only be found by its v2.
        with (
            _Server(stub),
            mock.patch.object(package, "info", return_value=("model", "0" * 40, V2, False)),
        ):
            qbt = QBittorrent()
            with self.assertRaises(AlreadyPresent) as caught:
                qbt.add_paused_and_recheck(DATA, pathlib.Path("/seeds/dest"), "0" * 40, timeout=0.5)
        self.assertIn("/seeds/original", str(caught.exception))
        self.assertEqual(stub.deleted, [])
        self.assertIn(V2[:40], stub.rows)

    def test_a_torrent_that_only_appears_when_the_add_is_refused_is_reported_and_kept(self):
        stub = _Stub(add="409_race")
        with self.assertRaises(AlreadyPresent) as caught:
            self.drive(stub)
        self.assertIn("/seeds/someone-else", str(caught.exception))
        self.assertEqual(stub.deleted, [])
        self.assertIn(V1, stub.rows)
        self.assertIn("torrents/add", stub.calls)

    def test_an_older_clients_fails_reply_removes_nothing(self):
        # Before 5.2 a duplicate add answers 200 "Fails."; add() raises and nothing is rechecked or removed.
        stub = _Stub(add="fails_race")
        with self.assertRaises(RuntimeError) as caught:
            self.drive(stub)
        self.assertIn("did not take the torrent", str(caught.exception))
        self.assertEqual(stub.deleted, [])
        self.assertIn(V1, stub.rows)
        self.assertNotIn("torrents/recheck", stub.calls)


class OwnTorrent(_Case):
    def test_our_own_torrent_that_fails_its_check_is_removed(self):
        stub = _Stub(add="json", recheck_complete=False)
        status = self.drive(stub, save_dir="/seeds/dest")
        self.assertEqual(status, RecheckStatus.INCOMPLETE)
        self.assertEqual(len(stub.deleted), 1)
        self.assertEqual(stub.rows, {})

    def test_our_own_torrent_that_passes_its_check_starts(self):
        stub = _Stub(add="json", recheck_complete=True)
        status = self.drive(stub, save_dir="/seeds/dest")
        self.assertEqual(status, RecheckStatus.SEEDING)
        self.assertEqual(stub.deleted, [])
        self.assertIn("torrents/start", stub.calls)

    def test_an_older_client_answering_Ok_still_gets_its_failed_check_cleaned_up(self):
        stub = _Stub(add="text_create", recheck_complete=False)
        status = self.drive(stub, save_dir="/seeds/dest")
        self.assertEqual(status, RecheckStatus.INCOMPLETE)
        self.assertEqual(len(stub.deleted), 1)

    def test_our_own_torrent_is_removed_when_the_recheck_call_fails(self):
        stub = _Stub(add="json", recheck_http_error=True)
        with self.assertRaises(urllib.error.HTTPError):
            self.drive(stub, save_dir="/seeds/dest")
        self.assertEqual(len(stub.deleted), 1)
        self.assertEqual(stub.rows, {})

    def test_a_409_from_the_recheck_after_our_own_add_is_not_called_already_present(self):
        stub = _Stub(add="json", recheck_http_error=False)

        def refuse_recheck(body, send):
            return send(409, b"Conflict")

        stub.handle_recheck = refuse_recheck
        with self.assertRaises(urllib.error.HTTPError):
            self.drive(stub, save_dir="/seeds/dest")
        self.assertEqual(len(stub.deleted), 1)

    def test_recheck_waits_past_async_startup_lag_before_failing(self):
        stub = _Stub(add="json", recheck_complete=True)
        # Simulate qBittorrent staying in stoppedDL briefly after torrents/recheck before checkingDL -> uploading.
        states = iter(
            [
                {"state": "stoppedDL", "progress": 0.0, "amount_left": 100},
                {"state": "checkingDL", "progress": 0.5, "amount_left": 50},
                {"state": "uploading", "progress": 1.0, "amount_left": 0},
            ]
        )

        def async_recheck(body, send):
            stub.calls.append("torrents/recheck")
            stub.rows[V1].update(next(states))
            return send(200, b"Ok.")

        stub.handle_recheck = async_recheck
        with _Server(stub):
            qbt = QBittorrent()
            real_find = qbt.find_by_hash
            polls = {"n": 0}

            def advancing_find(*ids):
                row = real_find(*ids)
                if row and "torrents/recheck" in stub.calls:
                    polls["n"] += 1
                    if polls["n"] > 1:
                        with contextlib.suppress(StopIteration):
                            stub.rows[V1].update(next(states))
                            row = real_find(*ids)
                return row

            with (
                mock.patch.object(qbt, "find_by_hash", side_effect=advancing_find),
                mock.patch("pirateface.seed.clients.qbittorrent.time", _Clock()),
            ):
                status = qbt.add_paused_and_recheck(DATA, pathlib.Path("/seeds/dest"), V1, timeout=5)
        self.assertEqual(status, RecheckStatus.SEEDING)
        self.assertEqual(stub.deleted, [])
        self.assertIn("torrents/start", stub.calls)

    def test_recheck_waits_past_checking_resume_data_then_stopped_before_checking(self):
        # Newly added torrents can pass through checkingResumeData -> stoppedDL -> checkingDL -> uploading;
        # checkingResumeData must not poison saw_checking and bypass _RECHECK_START_GRACE.
        states = iter(
            [
                {"state": "checkingResumeData", "progress": 0.0, "amount_left": 100},
                {"state": "stoppedDL", "progress": 0.0, "amount_left": 100},
                {"state": "checkingDL", "progress": 0.5, "amount_left": 50},
                {"state": "uploading", "progress": 1.0, "amount_left": 0},
            ]
        )

        def advance_after_recheck():
            if "torrents/recheck" in stub.calls and V1 in stub.rows:
                with contextlib.suppress(StopIteration):
                    stub.rows[V1].update(next(states))

        stub = _Stub(add="json", recheck_complete=False, on_info=advance_after_recheck)
        stub.handle_recheck = lambda body, send: (stub.calls.append("torrents/recheck"), send(200, b"Ok."))[1]
        with mock.patch("pirateface.seed.clients.qbittorrent.time", _Clock()):
            status = self.drive(stub, save_dir="/seeds/dest", timeout=5)
        self.assertEqual(status, RecheckStatus.SEEDING)
        self.assertEqual(stub.deleted, [])
        self.assertIn("torrents/start", stub.calls)

        # Once checkingDL has actually started, an incomplete non-checking state still fails immediately.
        fail_states = iter(
            [
                {"state": "checkingResumeData", "progress": 0.0, "amount_left": 100},
                {"state": "stoppedDL", "progress": 0.0, "amount_left": 100},
                {"state": "checkingDL", "progress": 0.5, "amount_left": 50},
                {"state": "stalledUP", "progress": 0.9, "amount_left": 10},
            ]
        )

        def advance_fail():
            if "torrents/recheck" in stub_fail.calls and V1 in stub_fail.rows:
                with contextlib.suppress(StopIteration):
                    stub_fail.rows[V1].update(next(fail_states))

        stub_fail = _Stub(add="json", recheck_complete=False, on_info=advance_fail)
        stub_fail.handle_recheck = lambda body, send: (stub_fail.calls.append("torrents/recheck"), send(200, b"Ok."))[1]
        clock = _Clock()
        with mock.patch("pirateface.seed.clients.qbittorrent.time", clock):
            status_fail = self.drive(stub_fail, save_dir="/seeds/dest", timeout=5)
        self.assertEqual(status_fail, RecheckStatus.INCOMPLETE)
        self.assertLess(clock.now, 5)  # it did not wait for the limit
        self.assertEqual(len(stub_fail.deleted), 1)
        self.assertNotIn("torrents/start", stub_fail.calls)

    def test_our_own_torrent_is_removed_on_keyboard_interrupt_during_recheck(self):
        stub = _Stub(add="json", recheck_complete=False)
        with _Server(stub):
            qbt = QBittorrent()
            real_call = qbt.call

            def interrupt_on_recheck(path, *args, **kwargs):
                if path == "torrents/recheck":
                    raise KeyboardInterrupt
                return real_call(path, *args, **kwargs)

            with (
                mock.patch.object(qbt, "call", side_effect=interrupt_on_recheck),
                self.assertRaises(KeyboardInterrupt),
            ):
                qbt.add_paused_and_recheck(DATA, pathlib.Path("/seeds/dest"), V1, timeout=5)
        self.assertEqual(len(stub.deleted), 1)
        self.assertEqual(stub.rows, {})


class Refusals(_Case):
    def test_a_409_with_no_torrent_present_is_a_plain_refusal(self):
        stub = _Stub(add="409")
        with self.assertRaises(RuntimeError) as caught:
            self.drive(stub)
        self.assertIn("409", str(caught.exception))
        self.assertNotIn("already", str(caught.exception).lower())
        self.assertEqual(stub.deleted, [])
        self.assertEqual(stub.calls.count("torrents/add"), 1)


class CommandPath(unittest.TestCase):
    def test_recheck_linked_lets_already_present_through(self):
        stub = _Stub(rows=[_row(V1, "/seeds/original")], add="409")
        env = {"TR_HOST": "127.0.0.1:1", "SPILL_SOCKET": "/nonexistent/spill.sock"}
        with _Server(stub), mock.patch.dict(os.environ, env), self.assertRaises(AlreadyPresent) as caught:
            command._recheck_linked(DATA, pathlib.Path("/seeds/dest"), V1)
        text = str(caught.exception)
        self.assertIn("already has this torrent", text)
        self.assertIn("/seeds/original", text)
        self.assertNotIn("removed", text)
        self.assertEqual(stub.deleted, [])

    def _run_seed_listed(self, stub, tmp, env, link, called=None):
        seeds = pathlib.Path(tmp) / "seeds"
        called = called if called is not None else {"clear": 0}

        def clear(_dest):
            called["clear"] += 1

        with (
            _Server(stub),
            mock.patch.dict(os.environ, env),
            mock.patch.object(command, "matching_quant", return_value=None),
            mock.patch.object(command.api, "torrent_file", return_value=DATA),
            # The lookup torrent_file() would have memoized, and a listing with nothing to compare: no request.
            mock.patch.object(command.api, "lookup", return_value=command.api.SiteAnswer(command.api.Status.FOUND, {})),
            mock.patch.object(command.api, "current_files", return_value=None),
            mock.patch.object(command.api, "trackers", return_value=TRACKERS),
            mock.patch.object(command, "SEEDS", seeds),
            mock.patch.object(command.package, "seeds_folder", return_value="acme--model"),
            mock.patch.object(command.package, "link_existing", return_value=link),
            mock.patch.object(command.package, "clear_links", side_effect=clear),
            mock.patch.object(QBittorrent, "_RECHECK_START_GRACE", 0.01),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            command.seed_listed("acme/model", pathlib.Path(tmp) / "src", "pfct_" + "0" * 32)
        return out.getvalue(), called["clear"]

    def test_seed_listed_reports_an_already_held_torrent_and_keeps_its_links(self):
        env = {"TR_HOST": "127.0.0.1:1", "SPILL_SOCKET": "/nonexistent/spill.sock"}
        seen = {"clear": 0}
        with tempfile.TemporaryDirectory() as tmp:
            stub = _Stub(rows=[_row(V1, "/elsewhere")], add="409")
            with self.assertRaises(SeedError) as caught:
                self._run_seed_listed(stub, tmp, env, link=1, called=seen)
        self.assertEqual(seen["clear"], 0, "the links the kept torrent may use must not be cleared")
        text = str(caught.exception)
        self.assertIn("already has this torrent", text)
        self.assertIn("will not add or remove it", text)
        self.assertIn("/elsewhere", text)
        self.assertNotIn("torrents/add", stub.calls)
        self.assertNotIn("torrents/delete", stub.calls)
        self.assertEqual(stub.deleted, [])

    def test_seed_listed_clears_the_links_when_the_recheck_comes_up_short(self):
        env = {"TR_HOST": "127.0.0.1:1", "SPILL_SOCKET": "/nonexistent/spill.sock"}
        with tempfile.TemporaryDirectory() as tmp:
            stub = _Stub(add="json", recheck_complete=False)
            seen = {"clear": 0}
            with self.assertRaises(SeedError) as caught:
                self._run_seed_listed(stub, tmp, env, link=1, called=seen)
            self.assertIn("recheck was below 100%", str(caught.exception))
            self.assertTrue(seen["clear"] > 0, "the staged links must be cleared when the check fails")
            self.assertEqual(len(stub.deleted), 1)

    def test_seed_listed_still_revives_a_stuck_torrent(self):
        env = {"TR_HOST": "127.0.0.1:1", "SPILL_SOCKET": "/nonexistent/spill.sock"}
        with tempfile.TemporaryDirectory() as tmp:
            row = _row(V1, "/elsewhere", state="missingFiles", progress=0.0, amount_left=10)
            stub = _Stub(rows=[row])
            out, _cleared = self._run_seed_listed(stub, tmp, env, link=0)
            self.assertIn("Was stuck in qBittorrent", out)
            self.assertIn("torrents/recheck", stub.calls)
            self.assertEqual(stub.deleted, [])

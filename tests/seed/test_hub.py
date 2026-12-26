"""hub.model and hub.gate_problem against a local Hugging Face stub, including the large-repo split list."""

import http.server
import json
import os
import threading
import unittest
import urllib.error
from unittest import mock

from pirateface.seed import hub
from pirateface.seed.plan import plan

SHA = "678cf581bcac23b74641533f5f11b514c1e8bb4e"
REPO = "org/model"
EARLY_LFS = "a" * 64
LATE_LFS = "b" * 64


def _cut_siblings():
    """9,544 files in 456 parent directories: the list plus its directories reaches 10,000."""
    siblings = [{"rfilename": f"d{directory:03d}/file.bin", "blobId": "f" * 40, "size": 1} for directory in range(456)]
    siblings.extend(
        {"rfilename": f"d000/file_{index}.bin", "blobId": "e" * 40, "size": 1} for index in range(9544 - 456)
    )
    return siblings


CUT_SIBLINGS = _cut_siblings()


class Stub(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        server.seen.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith(f"/api/models/{REPO}/revision/"):
            self._send(200, json.dumps(server.revision).encode(), {})
            return
        if self.path.startswith(f"/api/models/{REPO}/tree/"):
            status, headers, body = server.tree_pages.pop(0) if server.tree_pages else (404, {}, b"")
            self._send(status, body, headers)
            return
        self._send(404, b"", {})

    def _send(self, status, body, headers):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Hub(unittest.TestCase):
    def setUp(self):
        self.server = Stub(("127.0.0.1", 0), Handler)
        self.server.seen, self.server.tree_pages = [], []
        self.server.revision = {
            "sha": SHA,
            "cardData": {"license": "-"},
            "siblings": [],
            "gated": False,
            "private": False,
        }
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        self.enterContext(mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*", "HF_TOKEN": "secret"}))
        self.enterContext(mock.patch.object(hub, "HF", self.address))

    def tree_path(self, cursor=None):
        suffix = f"&cursor={cursor}" if cursor else ""
        return f"/api/models/{REPO}/tree/{SHA}?recursive=true{suffix}"

    def tree_url(self, cursor=None):
        return self.address + self.tree_path(cursor)

    def page(self, items, next_cursor=None):
        headers = {}
        if next_cursor:
            headers["Link"] = f'<{self.tree_url(next_cursor)}>; rel="next"'
        return 200, headers, json.dumps(items).encode()

    def test_a_cut_off_list_pages_the_tree_and_plans_every_file(self):
        self.server.revision["siblings"] = CUT_SIBLINGS
        pages = [
            self.page(
                [
                    {"type": "directory", "path": "d000", "oid": "dir", "size": 0},
                    {
                        "type": "file",
                        "path": "d000/early.safetensors",
                        "oid": "1" * 40,
                        "size": 10,
                        "lfs": {"oid": EARLY_LFS, "size": 10, "pointerSize": 130},
                    },
                    {"type": "file", "path": "README.md", "oid": "2" * 40, "size": 3},
                    {"type": "file", "path": ".hidden", "oid": "3" * 40, "size": 1},
                ],
                next_cursor="p2",
            ),
            self.page(
                [{"type": "file", "path": "d001/config.json", "oid": "4" * 40, "size": 2}],
                next_cursor="p3",
            ),
            self.page(
                [
                    {
                        "type": "file",
                        "path": "d001/late.safetensors",
                        "oid": "5" * 40,
                        "size": 20,
                        "lfs": {"oid": LATE_LFS, "size": 20, "pointerSize": 130},
                    }
                ]
            ),
        ]
        self.server.tree_pages = list(pages)

        commit, _card, files, gated, private = hub.model(REPO, "main")
        self.assertEqual((commit, gated, private), (SHA, False, False))
        self.assertEqual(
            files,
            {
                "d000/early.safetensors": (EARLY_LFS, True),
                "README.md": ("2" * 40, False),
                "d001/config.json": ("4" * 40, False),
                "d001/late.safetensors": (LATE_LFS, True),
            },
        )
        tree_requests = [path for path, _auth in self.server.seen if "/tree/" in path]
        self.assertEqual(tree_requests, [self.tree_path(), self.tree_path("p2"), self.tree_path("p3")])
        self.assertTrue(all(auth == "Bearer secret" for _path, auth in self.server.seen))

        self.server.tree_pages = list(pages)
        _answer, listed = next(hub.revisions(REPO, SHA))
        _name, files = plan(REPO, SHA, listed)
        self.assertEqual(
            [(f["path"], f["size"]) for f in files],
            [("README.md", 3), ("d000/early.safetensors", 10), ("d001/config.json", 2), ("d001/late.safetensors", 20)],
        )

    def test_a_small_repo_reads_only_the_revision_endpoint(self):
        self.server.revision["siblings"] = [
            {"rfilename": "README.md", "blobId": "2" * 40, "size": 3},
            {
                "rfilename": "weights.safetensors",
                "blobId": "1" * 40,
                "size": 10,
                "lfs": {"sha256": EARLY_LFS, "size": 10, "pointerSize": 130},
            },
        ]
        _commit, _card, files, _gated, _private = hub.model(REPO, "main")
        self.assertEqual(files, {"README.md": ("2" * 40, False), "weights.safetensors": (EARLY_LFS, True)})
        self.assertEqual([path for path, _auth in self.server.seen], [f"/api/models/{REPO}/revision/main?blobs=true"])

    def test_a_failing_tree_page_raises(self):
        self.server.revision["siblings"] = CUT_SIBLINGS
        self.server.tree_pages = [
            self.page([{"type": "file", "path": "README.md", "oid": "2" * 40, "size": 3}], next_cursor="p2"),
            (500, {}, b""),
        ]
        with self.assertRaises(urllib.error.HTTPError):
            hub.model(REPO, "main")
        self.assertEqual(len([path for path, _auth in self.server.seen if "/tree/" in path]), 2)

    def test_a_gated_repo_is_refused_without_a_tree_read_when_the_tree_fails(self):
        self.server.revision["gated"] = "manual"
        self.server.revision["siblings"] = CUT_SIBLINGS
        self.server.tree_pages = [(500, {}, b"")]
        reason = hub.gate_problem(REPO, "main")
        self.assertEqual(reason, f"{REPO} is gated on Hugging Face")
        self.assertEqual([path for path, _auth in self.server.seen], [f"/api/models/{REPO}/revision/main?blobs=true"])
        with self.assertRaises(urllib.error.HTTPError):
            hub.model(REPO, "main")

    def test_a_next_page_link_off_hugging_face_is_refused(self):
        self.server.revision["siblings"] = CUT_SIBLINGS
        self.server.tree_pages = [
            (200, {"Link": '<https://elsewhere.test/tree?cursor=p2>; rel="next"'}, json.dumps([]).encode())
        ]
        with self.assertRaisesRegex(ValueError, "outside Hugging Face"):
            hub.model(REPO, "main")
        self.assertEqual(len([path for path, _auth in self.server.seen if "/tree/" in path]), 1)

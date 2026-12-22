"""#426: a Smart Seeding node carries a stable identity (fleet/node.py's node_id, and the optional --name)
in every heartbeat and plan request, so the site can tell two nodes on one account apart once it keys by
(account, node_id).

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Every case goes through the public entry points (fleet.node.node_id, fleet.heartbeat.payload/send,
fleet.plan.fetch, fleet.store.unrecorded) and stubs only the HTTP transport or the terminal. What a
mistake in this file costs: two nodes on one account overwriting each other's row, or node.json being
deleted by unrecorded-file cleanup and the node losing its id on restart."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface.config import API
from pirateface.fleet import heartbeat, plan, runner
from pirateface.fleet.node import NODE_FILE, node_id
from pirateface.fleet.store import HeldFile, Store, remove_unrecorded, unrecorded


def _entry(infohash="a" * 40, name="Name", path="x.bin", size=4):
    return HeldFile(path=path, file_root="", infohash=infohash, repo_id="org/Name", torrent_name=name, size_bytes=size)


class _Answer:
    """The context manager plan.fetch and heartbeat.send expect from request()."""

    def __init__(self, body=b"{}"):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class NodeIdTests(unittest.TestCase):
    """#426: the id is generated once per Smart Seeding directory and survives restarts."""

    def test_generated_once_and_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            first = node_id(fleet)
            self.assertEqual(first, node_id(fleet))
            saved = json.loads((fleet / NODE_FILE).read_text())["node_id"]
            self.assertEqual(first, saved)

    def test_each_directory_has_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            one, two = node_id(Path(tmp) / "one"), node_id(Path(tmp) / "two")
            self.assertNotEqual(one, two)

    def test_a_bad_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            (fleet / NODE_FILE).write_text("not json")
            fresh = node_id(fleet)
            self.assertEqual(fresh, node_id(fleet))
            self.assertEqual(fresh, json.loads((fleet / NODE_FILE).read_text())["node_id"])

    def test_a_file_the_shape_cannot_use_still_identifies_this_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            (fleet / NODE_FILE).mkdir()  # node.json cannot be read or written
            self.assertEqual(len(node_id(fleet)), 32)


class BeatIdentityTests(unittest.TestCase):
    """#426: the beat's body carries the node's id, and the --name label only when one was given."""

    def test_payload_names_the_node(self):
        body = heartbeat.payload(1024, [_entry()], node_id="1" * 32, name="attic")
        self.assertEqual(body["node_id"], "1" * 32)
        self.assertEqual(body["name"], "attic")

    def test_payload_without_an_identity_has_neither_field(self):
        body = heartbeat.payload(1024, [_entry()])
        self.assertNotIn("node_id", body)
        self.assertNotIn("name", body)

    def test_send_posts_the_identity(self):
        sent = {}

        def request(url, timeout, method, headers, data):
            sent["url"], sent["data"] = url, data
            return _Answer()

        key = mock.patch.object(heartbeat, "read_key", return_value=None)
        call = mock.patch.object(heartbeat, "request", request)
        with key, call:
            heartbeat.send(1024, [_entry()], node_id="1" * 32, name="attic")
        body = json.loads(sent["data"])
        self.assertEqual(body["node_id"], "1" * 32)
        self.assertEqual(body["name"], "attic")
        self.assertIn("/api/smart-seed/heartbeat", sent["url"])


class PlanIdentityTests(unittest.TestCase):
    """#426: the plan request carries the node's id and label in the POST JSON body."""

    def _fetch(self, **kwargs):
        asked = {}
        answer = json.dumps({"budget_bytes": 0, "allocated_bytes": 0, "models": [], "evict": []}).encode()

        def request(url, timeout, *, method=None, headers=None, data=None):
            asked.update(url=url, method=method, data=data)
            return _Answer(answer)

        with mock.patch.object(plan, "request", request):
            fetched = plan.fetch(0, [], **kwargs)
        return asked, fetched

    def test_fetch_asks_with_the_identity(self):
        asked, fetched = self._fetch(node_id="1" * 32, name="attic")
        self.assertEqual(asked["url"], f"{API}/api/smart-seed/plan")
        self.assertEqual(asked["method"], "POST")
        body = json.loads(asked["data"])
        self.assertEqual(body["node_id"], "1" * 32)
        self.assertEqual(body["name"], "attic")
        self.assertEqual(body["budget_bytes"], 0)
        self.assertEqual(body["holding"], [])
        self.assertEqual(fetched.models, ())

    def test_fetch_without_an_identity_sends_neither(self):
        asked, _fetched = self._fetch()
        body = json.loads(asked["data"])
        self.assertNotIn("node_id", body)
        self.assertNotIn("name", body)


class NodeFileCleanupTests(unittest.TestCase):
    """#426: node.json is not an unrecorded file, so cleanup never deletes the node's identity."""

    def test_node_file_is_not_unrecorded_and_survives_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            first = node_id(fleet)
            self.assertEqual(unrecorded(fleet, []), [])
            self.assertEqual(remove_unrecorded(fleet, unrecorded(fleet, [])), (0, 0))
            self.assertTrue((fleet / NODE_FILE).is_file())
            self.assertEqual(node_id(fleet), first)

    def test_delete_cleanup_keeps_node_file_and_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            first = node_id(fleet)
            stray = fleet / "OldModel" / "big.safetensors"
            stray.parent.mkdir(parents=True)
            stray.write_bytes(b"leftover")
            with mock.patch.object(runner, "print", create=True):
                runner._handle_unrecorded(fleet, Store(fleet), "delete")
            self.assertFalse(stray.exists())
            self.assertTrue((fleet / NODE_FILE).is_file())
            self.assertEqual(node_id(fleet), first)


if __name__ == "__main__":
    unittest.main()

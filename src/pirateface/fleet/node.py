"""This Smart Seeding node's identity: one stable id per Smart Seeding directory, so two nodes on one
account can be two rows instead of one row that flips to whichever beat arrived last (#426). The id is
generated once and kept in a file beside the manifest; it is never derived from the machine, its user
or anything that identifies either."""

import contextlib
import json
import re
import uuid
from pathlib import Path

from pirateface._internal.atomic import write_bytes

NODE_FILE = "node.json"

_HEX32 = re.compile(r"[0-9a-f]{32}")


def node_id(fleet_dir):
    """The directory's stable node id: the one in node.json, or a fresh one saved there when the file is
    missing, unreadable or malformed (a bad file is replaced, never trusted). A directory that cannot
    be written still gets this run's id: it identifies the node for as long as the process lives."""
    path = Path(fleet_dir) / NODE_FILE
    try:
        found = json.loads(path.read_text())
        if isinstance(found, dict) and isinstance(found.get("node_id"), str) and _HEX32.fullmatch(found["node_id"]):
            return found["node_id"]
    except (OSError, ValueError):
        pass
    made = uuid.uuid4().hex
    with contextlib.suppress(OSError):
        write_bytes(path, json.dumps({"node_id": made}, indent=1).encode())
    return made

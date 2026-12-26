"""Origin lookup for pf origin: live trust-API (POST {base}/api/trust/by-sha256) or offline --index."""

import gzip
import json
import os
import re
import sys

from pirateface._internal.http import NO_REDIRECTS, request_json
from pirateface.config import API

MAX_HASHES_PER_CALL = 200  # the site's documented cap
MAX_LINE_BYTES = 1_048_576  # cap a single JSONL line to bound memory
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


def base():
    return (os.environ.get("PF_API_BASE") or API).rstrip("/")


def _drain_line(fh):
    """Discard the rest of an oversized line in bounded chunks until newline or EOF."""
    while True:
        chunk = fh.readline(65_536)
        if not chunk or chunk.endswith(b"\n"):
            return


def load_index(path, *, wanted=None, max_line_bytes=MAX_LINE_BYTES):
    """{sha256: [row, ...]} from a trust-index.jsonl.gz; unreadable or oversized lines are skipped with a note."""
    rows = {}
    wanted_lower = {h.lower() for h in wanted} if wanted is not None else None
    with gzip.open(path, "rb") as fh:
        lineno = 0
        while True:
            raw = fh.readline(max_line_bytes + 1)
            if not raw:
                break
            lineno += 1
            if len(raw) > max_line_bytes and not raw.endswith(b"\n"):
                _drain_line(fh)
                print(f"warning: {path} line {lineno}: line exceeds {max_line_bytes} bytes", file=sys.stderr)
                continue
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError) as e:
                print(f"warning: {path} line {lineno}: {e}", file=sys.stderr)
                continue
            if not isinstance(obj, dict):
                continue
            digest = obj.get("sha256")
            if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                continue
            key = digest.lower()
            if wanted_lower is not None and key not in wanted_lower:
                continue
            rows.setdefault(key, []).append(obj)
    return rows


def lookup_live(base_url, hashes):
    """{sha256: [rows]} for hashes from the site, tolerating omitted keys and empty results."""
    out = {}
    for i in range(0, len(hashes), MAX_HASHES_PER_CALL):
        chunk = hashes[i : i + MAX_HASHES_PER_CALL]
        status, body = request_json(
            f"{base_url}/api/trust/by-sha256",
            30,
            headers={"Content-Type": "application/json"},
            policy=NO_REDIRECTS,
            method="POST",
            data=json.dumps({"hashes": chunk}).encode(),
        )
        if status != 200:
            raise ValueError(f"the site answered HTTP {status}")
        if not isinstance(body, dict):
            raise TypeError("the site's answer was not a JSON object")
        results = body.get("results")
        if results is None:
            results = {}
        if not isinstance(results, dict):
            raise TypeError("the site's answer had a malformed results map")
        for digest in chunk:
            rows = results.get(digest) or results.get(digest.lower()) or []
            if not isinstance(rows, list):
                raise TypeError(f"the site's answer was malformed for {digest}")
            out[digest] = [r for r in rows if isinstance(r, dict)]
    return out

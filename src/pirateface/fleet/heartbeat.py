"""The Smart Seeding heartbeat: POST /api/smart-seed/heartbeat while `pf smart-seed` runs, telling the node what it holds. It beats on start, after every plan rotation, and every five minutes. Failures are silent by design:
the beat informs the node -- it never delays, blocks, or stops seeding."""

import contextlib
import json
import re
import threading
import time

from pirateface.client.api import request
from pirateface.config import API
from pirateface.seed.user import read_key

HEARTBEAT_SECONDS = 5 * 60  # one beat every five minutes while Smart Seeding runs
TIMEOUT = 10  # a beat is fire-and-forget: a slow endpoint is skipped, never waited on
MAX_ACTIVE_INFOHASHES = 500  # the most active Smart Seeding torrents one beat reports

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX40_OR_64 = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _active_file_roots(entries):
    """The held files' file roots for the beat: deduplicated, lowercased, only well-formed file roots, at most MAX_ACTIVE_INFOHASHES of them. Accepts 40-hex v1 file roots and 64-hex file roots (the backend matches both fr.root 64-hex and fr.infohash 40-hex). Falls back to the infohash, as held_roots() does, when an entry carried no file root."""
    roots, seen = [], set()
    for entry in entries:
        root = str(entry.file_root or entry.infohash).strip().lower()
        if _HEX40_OR_64.fullmatch(root) and root not in seen:
            seen.add(root)
            roots.append(root)
            if len(roots) == MAX_ACTIVE_INFOHASHES:
                break
    return roots


def _active_infohashes(entries):
    """The held torrents' infohashes for the beat: deduplicated, lowercased, only well-formed 40-character
    v1 infohashes, at most MAX_ACTIVE_INFOHASHES of them."""
    active, seen = [], set()
    for entry in entries:
        infohash = str(entry.infohash).strip().lower()
        if _HEX40.fullmatch(infohash) and infohash not in seen:
            seen.add(infohash)
            active.append(infohash)
            if len(active) == MAX_ACTIVE_INFOHASHES:
                break
    return active


def _clamp01(value):
    """A per-file progress in [0.0, 1.0]: progress past the file's own size or below nothing is dropped."""
    return min(1.0, max(0.0, float(value)))


def _file_rate(item, rates, progress, default_progress):
    """The file_rates entry for one held entry or pending item: a validated 40/64-hex root, the live
    rates when the snapshot carried one for it (0/0 otherwise) and the live progress (default when the
    snapshot carried none). Returns None when the entry names no well-formed root."""
    root = str(item.file_root or item.infohash).strip().lower()
    if not _HEX40_OR_64.fullmatch(root):
        return None
    key = (item.infohash, item.path)
    up, down = rates.get(key, (0, 0))
    p = progress.get(key, default_progress)
    return {
        "file_root": root,
        "upload_bps": int(up),
        "download_bps": int(down),
        "progress": _clamp01(p),
    }


def _file_rates(entries, pending, rates, progress):
    """The file_rates list: one dedup pass over the held entries (default progress 1.0) then the pending
    plan files (default progress 0.0), held winning the dedup, keyed by (infohash, path) and file_root."""
    rates = rates or {}
    progress = progress or {}
    seen_keys = set()
    seen_roots = set()
    file_rates = []

    def add(item, default_progress):
        if len(file_rates) == MAX_ACTIVE_INFOHASHES:
            return  # the same cap the beat's other lists keep: one entry per file is bounded too
        rate = _file_rate(item, rates, progress, default_progress)
        if rate is None:
            return
        key = (item.infohash, item.path)
        if key in seen_keys or rate["file_root"] in seen_roots:
            return
        seen_keys.add(key)
        seen_roots.add(rate["file_root"])
        file_rates.append(rate)

    for entry in entries:
        add(entry, 1.0)
    for item in pending or []:
        add(item, 0.0)
    return file_rates


def payload(budget_bytes, entries, rates=None, download_bps=0, progress=None, pending=None, node_id=None, name=None):
    """One beat's JSON body: what the node pledged, how many files it holds, which file roots and which
    torrents are active, plus the live transfer rates and per-file download progress when a rates snapshot
    was passed (defaults to 0 / [] when nothing is live yet, e.g. the startup beat). rates maps
    (infohash, path) to (upload_bps, download_bps); progress maps (infohash, path) to a float in [0.0, 1.0].
    pending is the selected-but-still-downloading files the current plan names, each with .path, .file_root
    and .infohash; held files win the dedup over them, and held files with no live progress report 1.0.
    node_id is this node's stable identity (fleet.node.node_id) and name the optional --name label; the
    site currently keys one row per account and ignores both, until it keys by (account, node_id) (#426).
    """
    body = {
        "pledged_bytes": int(budget_bytes),
        "active_file_count": len(entries),
        "active_infohashes": _active_infohashes(entries),
        "active_file_roots": _active_file_roots(entries),
        "download_bps": int(download_bps or 0),
        "file_rates": _file_rates(entries, pending, rates, progress),
    }
    if node_id:
        body["node_id"] = node_id
    if name:
        body["name"] = name
    return body


def send(budget_bytes, entries, live=None, node_id=None, name=None):
    """One beat to POST /api/smart-seed/heartbeat, carrying the account key when one is saved, and this
    node's identity (node_id, and the optional --name label) so the site can tell two nodes on one account
    apart (#426). `live` is a callable entries -> (rates, progress, download_bps, pending); the startup beat
    passes nothing, so it reports 0 / [].
    Partials are not reported: they are not usable files yet.
    A snapshot that raises is not an outage of the beat. The pledge and the held files are still posted,
    with zero rates, the same body the startup beat sends. The /seed row is the heartbeat; dropping the
    POST because one handle could not be read removes the node while seeding continues.
    Never raises: an unreachable site, a refused request, or a malformed body is an outage of the beat,
    not of the node."""
    entries = [entry for entry in entries if not entry.partial]
    try:
        rates, progress, download_bps, pending = live(entries) if live is not None else ({}, {}, 0, [])
    except Exception:
        rates, progress, download_bps, pending = {}, {}, 0, []
    with contextlib.suppress(Exception):
        headers = {"Content-Type": "application/json"}
        key = read_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = json.dumps(
            payload(budget_bytes, entries, rates, download_bps, progress, pending, node_id, name)
        ).encode()
        with request(f"{API}/api/smart-seed/heartbeat", TIMEOUT, method="POST", headers=headers, data=body) as answer:
            answer.read()


def start(budget_bytes, held, live=None, node_id=None, name=None):
    """The background beat: one every HEARTBEAT_SECONDS for as long as the process runs. A daemon thread --
    startup never waits on it, and seeding never does either."""
    threading.Thread(target=_tick, args=(budget_bytes, held, live, node_id, name), daemon=True).start()


def _tick(budget_bytes, held, live=None, node_id=None, name=None):
    while True:
        time.sleep(HEARTBEAT_SECONDS)
        send(budget_bytes, held.entries, live, node_id, name)

"""The Smart Seeding heartbeat: POST /api/smart-seed/heartbeat while `pf smart-seed` runs, telling the node what it holds. It beats on start, after every plan rotation, and every five minutes. A failed beat never delays, blocks, or stops seeding; a refused beat is logged once to stderr, not repeated every five minutes."""

import json
import re
import sys
import threading
import time
import urllib.error

from pirateface.client.api import request
from pirateface.config import API
from pirateface.seed.user import read_key

HEARTBEAT_SECONDS = 5 * 60  # one beat every five minutes while Smart Seeding runs
TIMEOUT = 10  # a beat is fire-and-forget: a slow endpoint is skipped, never waited on
MAX_ACTIVE_INFOHASHES = 500  # file roots and infohashes one beat reports; the body stays under the site's limit

_last_refused_status = None  # the HTTP status of the last refused beat: the same refusal is logged once

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX40_OR_64 = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _active(entries, value_of, pattern):
    """The values for the beat: deduplicated, lowercased, only well-formed matches of pattern, at most MAX_ACTIVE_INFOHASHES."""
    values, seen = [], set()
    for entry in entries:
        value = str(value_of(entry)).strip().lower()
        if pattern.fullmatch(value) and value not in seen:
            seen.add(value)
            values.append(value)
            if len(values) == MAX_ACTIVE_INFOHASHES:
                break
    return values


def _torrent_groups(entries):
    """Entries grouped by infohash, in the order each torrent and each of its files was first seen."""
    groups = {}
    order = []
    for entry in entries:
        key = str(getattr(entry, "infohash", "") or "").strip().lower()
        bucket = groups.get(key)
        if bucket is None:
            groups[key] = bucket = []
            order.append(key)
        bucket.append(entry)
    return order, groups


def _pick(entries, take, seen, limit):
    """Up to `limit` entries whose take() token is new.

    One file from each torrent comes out before a second file from any torrent. A token of None, or one
    already in `seen`, tries the next file of that same torrent instead of giving the turn away. The
    site counts a model from any one of its file roots, and the beat can name at most MAX_ACTIVE_INFOHASHES
    of them. Walking the held list in order spent that on the oldest torrent's shards, so a model finished
    later never reached /seed.
    """
    order, groups = _torrent_groups(entries)
    chosen = []
    while len(chosen) < limit:
        added = False
        for key in order:
            bucket = groups[key]
            while bucket and len(chosen) < limit:
                entry = bucket.pop(0)
                token = take(entry)
                if token is None or token in seen:
                    continue
                seen.add(token)
                chosen.append(entry)
                added = True
                break
            if len(chosen) == limit:
                return chosen
        if not added:
            return chosen
    return chosen


def _root_token(entry):
    """The file root a beat can name, or None. A missing root falls back to the infohash, as held_roots() does."""
    root = str(getattr(entry, "file_root", "") or getattr(entry, "infohash", "")).strip().lower()
    if _HEX40_OR_64.fullmatch(root):
        return root
    return None


def _active_file_roots(entries):
    """The held files' file roots for the beat: deduplicated, lowercased, only well-formed file roots, at most
    MAX_ACTIVE_INFOHASHES of them, spread so each torrent keeps a root while any torrent is still uncovered.
    Accepts 40-hex v1 file roots and 64-hex file roots (the backend matches both fr.root 64-hex and
    fr.infohash 40-hex)."""
    return [_root_token(entry) for entry in _pick(entries, _root_token, set(), MAX_ACTIVE_INFOHASHES)]


def _active_infohashes(entries):
    """The held torrents' infohashes for the beat: deduplicated, lowercased, only well-formed 40-character
    v1 infohashes, at most MAX_ACTIVE_INFOHASHES of them."""
    return _active(entries, lambda entry: entry.infohash, _HEX40)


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
    """The file_rates list: held entries first (default progress 1.0), then the pending plan files (default
    progress 0.0). Held wins the dedup. The same cap and the same per-torrent spread as the file roots:
    one file of each held torrent, then another, and a pending file only fills a slot the held files left
    open. Keyed by (infohash, path) and file_root."""
    rates = rates or {}
    progress = progress or {}
    seen_roots = set()
    seen_keys = set()

    def take(default_progress):
        def token(item):
            rate = _file_rate(item, rates, progress, default_progress)
            if rate is None:
                return None
            key = (item.infohash, item.path)
            if key in seen_keys:
                return None
            seen_keys.add(key)
            return rate["file_root"]

        return token

    held = _pick(entries, take(1.0), seen_roots, MAX_ACTIVE_INFOHASHES)
    waiting = _pick(pending or [], take(0.0), seen_roots, MAX_ACTIVE_INFOHASHES - len(held))
    chosen = [(entry, 1.0) for entry in held] + [(item, 0.0) for item in waiting]
    return [_file_rate(item, rates, progress, default) for item, default in chosen]


def payload(budget_bytes, entries, rates=None, download_bps=0, progress=None, pending=None, node_id=None, name=None):
    """One beat's JSON body: what the node pledged, how many files it holds, which file roots and which
    torrents are active, plus the live transfer rates and per-file download progress when a rates snapshot
    was passed (defaults to 0 / [] when nothing is live yet, e.g. the startup beat). rates maps
    (infohash, path) to (upload_bps, download_bps); progress maps (infohash, path) to a float in [0.0, 1.0].
    pending is the files this cycle is downloading or still has queued, each with .path, .file_root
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
    not of the node. A server refusal (HTTPError) is logged once to stderr; the same status repeats
    silently until a beat succeeds or the status changes."""
    global _last_refused_status
    entries = [entry for entry in entries if not entry.partial]
    try:
        rates, progress, download_bps, pending = live(entries) if live is not None else ({}, {}, 0, [])
    except Exception:
        rates, progress, download_bps, pending = {}, {}, 0, []
    body = b""
    try:
        headers = {"Content-Type": "application/json"}
        key = read_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = json.dumps(
            payload(budget_bytes, entries, rates, download_bps, progress, pending, node_id, name),
            separators=(",", ":"),
        ).encode()
        with request(f"{API}/api/smart-seed/heartbeat", TIMEOUT, method="POST", headers=headers, data=body) as answer:
            answer.read()
    except urllib.error.HTTPError as error:
        error.close()
        if _last_refused_status != error.code:
            _last_refused_status = error.code
            print(
                f"[pirateface] smart-seed: heartbeat refused (HTTP {error.code}, {len(body)} bytes)",
                file=sys.stderr,
            )
        return
    except Exception:  # an unreachable site, a timeout, or a malformed body: the beat stays silent
        return
    _last_refused_status = None


def start(budget_bytes, held, live=None, node_id=None, name=None):
    """The background beat: one every HEARTBEAT_SECONDS for as long as the process runs. A daemon thread --
    startup never waits on it, and seeding never does either."""
    threading.Thread(target=_tick, args=(budget_bytes, held, live, node_id, name), daemon=True).start()


def _tick(budget_bytes, held, live=None, node_id=None, name=None):
    while True:
        time.sleep(HEARTBEAT_SECONDS)
        send(budget_bytes, held.entries, live, node_id, name)

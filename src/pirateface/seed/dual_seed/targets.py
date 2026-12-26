"""The client's torrents by infohash, and the Packing 1.0 torrents among them to dual-seed."""

from pathlib import Path

from pirateface._internal.folders import repo_folder
from pirateface._internal.regex import REPO_STRICT
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import clients
from pirateface.seed.dual_seed.v11 import _HEX40, _is_already_v11, _is_v11_name
from pirateface.seed.user import SeedError


def _v1_hash(entry):
    """The 40-char v1 infohash of a client entry, or None for a v2-only torrent (e.g. a per-file swarm)."""
    v1 = entry.get("infohash_v1") if entry.get("infohash_v2") else (entry.get("infohash_v1") or entry.get("hash"))
    if isinstance(v1, str) and _HEX40.fullmatch(v1) and v1.strip("0"):
        return v1.lower()
    return None


def _repo_from_status(status):
    repo = status.get("repo") if isinstance(status, dict) else None
    return repo if isinstance(repo, str) and REPO_STRICT.fullmatch(repo) else None


def _index_client_torrents(rows):
    """Map every non-zero infohash/hash in a client.torrents() snapshot to its entry for O(1) lookups."""
    index = {}
    for row in rows:
        for field in ("hash", "infohash_v1", "infohash_v2"):
            value = row.get(field)
            if isinstance(value, str) and value and value.strip("0"):
                index[value.casefold()] = row
    return index


def _register_client_torrent(client_index, new_v1, new_v2, new_name, save_dir):
    """Record a newly added v1.1 torrent in client_index so later targets in the same run see it."""
    if client_index is None:
        return
    entry = {
        "hash": new_v2[:40] if new_v2 else new_v1,
        "infohash_v1": new_v1,
        "infohash_v2": new_v2 or "",
        "name": new_name,
        "save_path": str(save_dir),
        "content_path": str(Path(save_dir) / new_name),
        "progress": 1.0,
    }
    for key in (new_v1, new_v2, new_v2[:40] if new_v2 else None):
        if isinstance(key, str) and key and key.strip("0"):
            client_index[key.casefold()] = entry


def _entry_size(client_entry, api_row=None):
    """Best-known payload size in bytes from a client entry (preferred) or API row, or None."""
    for source, fields in (
        (client_entry, ("size", "total_size")),
        (api_row, ("size", "totalSize", "total_size")),
    ):
        if not isinstance(source, dict):
            continue
        for field in fields:
            value = source.get(field)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
    return None


def _client_v10_torrents(client, client_rows=None):
    """(entry, old_v1) for every non-v1.1 Pirate Face torrent in the client (both hybrid 1.0 and v1-only 1.0)."""
    found = []
    rows = client.torrents() if client_rows is None else client_rows
    for t in rows:
        content_name = Path(t["content_path"]).name if t.get("content_path") else None
        if _is_v11_name(t.get("name")) or _is_v11_name(content_name):
            continue
        old_v1 = _v1_hash(t)
        if not old_v1:
            continue  # v2-only torrent (e.g. a per-file swarm)
        try:
            trackers = client.trackers(t["hash"], timeout=5)
        except Exception:  # noqa: S112 - one torrent's tracker call must not stop the scan
            continue
        if clients.is_pirateface(trackers):
            found.append((t, old_v1))
    return found


def _targets_for_repo(client, repo, client_rows=None):
    """Find every Packing 1.0 torrent of repo currently in the client (handles pre- and post-cutover and quants)."""
    candidates = _client_v10_torrents(client, client_rows=client_rows)
    leaf = repo.split("/", 1)[1]
    folder_name = repo_folder(repo)
    ordered = [
        *(item for item in candidates if item[0].get("name") in (leaf, folder_name)),
        *(item for item in candidates if item[0].get("name") not in (leaf, folder_name)),
    ]
    matched, seen = [], set()
    for t, old_v1 in ordered:
        if old_v1 in seen:
            continue
        seen.add(old_v1)
        status = api.torrent_status(old_v1, timeout=15)
        if _repo_from_status(status) != repo:
            continue
        if _is_already_v11(old_v1, status):
            continue  # renamed v1.1 torrent already in the client
        matched.append((repo, repo, old_v1, status, _entry_size(t)))
    if not matched:
        raise SeedError(f"{client.name} has no Packing 1.0 torrent for {repo}")
    return matched


def _targets(client, key, repo, mine, client_rows=None, client_index=None):
    """(label, repo, old_v1, status, payload_size) tuples to dual-seed, sorted smallest payload first."""
    if mine:
        rows = api.my_torrents(key)
        if rows is None:
            raise SeedError(f"could not list your torrents from {API} (key rejected or site down)")
        items = []
        for row in rows:
            if isinstance(row, dict) and row.get("repo") and isinstance(row.get("infohash"), str):
                old_v1 = row["infohash"].lower()
                entry = client_index.get(old_v1) if client_index is not None else None
                items.append((row["repo"], row["repo"], old_v1, None, _entry_size(entry, row)))
    elif repo:
        items = _targets_for_repo(client, repo, client_rows=client_rows)
    else:
        items = [
            (t.get("name") or old_v1, None, old_v1, None, _entry_size(t))
            for t, old_v1 in _client_v10_torrents(client, client_rows=client_rows)
        ]
    items.sort(key=lambda item: (item[4] is None, item[4] or 0))
    return items


def _find_torrent(client, *infohashes, client_index=None):
    ids = [h for h in infohashes if isinstance(h, str) and h and h.strip("0")]
    if not ids:
        return None
    if client_index is not None:
        for h in ids:
            if (row := client_index.get(h.casefold())) is not None:
                return row
        return None
    return client.find(*ids)


def _has_torrent(client, v1, v2=None, client_index=None):
    ids = [h for h in (v1, v2, v2[:40] if v2 else None) if h and h.strip("0")]
    return _find_torrent(client, *ids, client_index=client_index) is not None

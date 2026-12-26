"""The site's Packing v1.1 torrent for a 1.0 torrent: its infohash, name checks, download and pad files."""

import os
import re
from typing import NamedTuple

import libtorrent as lt

from pirateface._internal.folders import packing_name, repo_folder
from pirateface.client import api, torrent
from pirateface.client.files import PAD_DIR
from pirateface.config import API
from pirateface.listing import collisions, unsafe_path
from pirateface.seed import package
from pirateface.seed.user import SeedError

_V11_SUFFIX = re.compile(r"@[0-9a-f]{12}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)


class V11Torrent(NamedTuple):
    """A validated v1.1 .torrent, carrying this account's trackers."""

    data: bytes
    name: str
    v1: str
    v2: str | None


def _is_v11_name(name):
    """True when a torrent root name already ends in the Model Packing Standard v1.1 @<commit_12> suffix."""
    return isinstance(name, str) and bool(_V11_SUFFIX.search(name))


def _explicit_v11_infohash(status):
    """The explicit v1.1 twin infohash from GET /api/torrents/<old_v1> (v11Infohash / v11_infohash), or None."""
    if not isinstance(status, dict):
        return None
    for field in ("v11Infohash", "v11_infohash"):
        value = status.get(field)
        if isinstance(value, str) and _HEX40.fullmatch(value):
            return value.lower()
    return None


def _v11_infohash(status):
    """Extract the 40-char v1 infohash of the 1.1 twin from GET /api/torrents/<old_v1>, or None.

    Checks v11Infohash / v11_infohash first, then supersededBy (post-cutover). Callers always verify
    that the downloaded .torrent's info.name is <org>--<repo>@<commit_12>, so a 1.0 supersededBy is
    never mistaken for a 1.1 twin."""
    explicit = _explicit_v11_infohash(status)
    if explicit:
        return explicit
    if not isinstance(status, dict):
        return None
    value = status.get("supersededBy")
    if isinstance(value, str) and _HEX40.fullmatch(value):
        return value.lower()
    return None


def _expected_v11_name_ok(repo, new_name, status):
    """True when new_name matches Model Packing Standard v1.1 (<org>--<repo>@<commit_12>) for repo."""
    revision = status.get("revision") if isinstance(status, dict) else None
    if isinstance(revision, str) and _HEX40.fullmatch(revision):
        return new_name == packing_name(repo, revision)
    prefix = f"{repo_folder(repo)}@" if "/" in repo else f"{repo}@"
    return new_name.startswith(prefix) and len(new_name) == len(prefix) + 12 and _is_v11_name(new_name)


def _is_already_v11(old_v1, status):
    """True when old_v1 itself is already a Model Packing Standard v1.1 torrent according to status."""
    old_v1 = old_v1.lower()
    explicit = _explicit_v11_infohash(status)
    if explicit:
        return explicit == old_v1
    if isinstance(status, dict) and status.get("servedSpec") == "v1.1" and not status.get("supersededBy"):
        infohash = status.get("infohash")
        if isinstance(infohash, str) and infohash.lower() == old_v1:
            return True
    return False


def _v11_torrent_bytes(repo, old_v1, status, trackers, key=None):
    """Fetch the authoritative v1.1 .torrent from Pirate Face for old_v1, with this account's trackers.

    Resolves the twin infohash from GET /api/torrents/<old_v1>, downloads /api/torrents/<new_v1>.torrent,
    and validates its multi-file layout, info.name, and infohash."""
    twin_v1 = _v11_infohash(status)
    if not twin_v1 or twin_v1 == old_v1.lower():
        raise SeedError(f"{repo}: the site has not published a v1.1 twin for {old_v1} yet")
    raw = api.download(f"/api/torrents/{twin_v1}.torrent", key=key)
    if not raw:
        raise SeedError(f"{repo}: could not download the v1.1 .torrent ({twin_v1}) from {API}")
    try:
        new_name, new_v1, new_v2, _single = package.info(raw)
        decoded = lt.bdecode(raw)
    except RuntimeError as e:
        raise SeedError(f"{repo}: downloaded v1.1 .torrent ({twin_v1}) could not be read: {e}") from e
    info = decoded.get(b"info") if isinstance(decoded, dict) else None
    if not isinstance(info, dict) or b"files" not in info:
        raise SeedError(
            f"{repo}: the site's v1.1 .torrent ({twin_v1}) uses single-file layout; expected multi-file Packing v1.1"
        )
    if new_v1.lower() == old_v1.lower():
        raise SeedError(f"{repo}: the site's v1.1 .torrent has the same infohash as 1.0 ({old_v1})")
    if new_v1.lower() != twin_v1:
        raise SeedError(f"{repo}: downloaded v1.1 .torrent has infohash {new_v1}, expected {twin_v1}")
    if not _expected_v11_name_ok(repo, new_name, status):
        raise SeedError(f"{repo}: the site's mapped .torrent ({new_name!r}) is not a v1.1 twin yet")
    return V11Torrent(package.with_trackers(raw, trackers), new_name, new_v1, new_v2)


def _pad_files(data):
    """(bep47_pad_count, materialized_pads) from a .torrent's info.files.

    BEP 47 pad files (attr=p) are virtual zero-padding handled by BitTorrent clients and do not need
    to exist on disk. Any .pad/ entry without attr=p is deduplicated, checked for path safety and
    collisions, and returned as (rel_path, size)."""
    info = lt.bdecode(data)[b"info"]
    entries = info.get(b"files")
    if not isinstance(entries, list):
        return 0, []
    bep47_count = 0
    materialized = []
    seen_sizes = {}
    windows = os.name == "nt"
    for entry in entries:
        if b"p" in entry.get(b"attr", b""):
            bep47_count += 1
            continue
        raw_path = entry.get(b"path")
        if not isinstance(raw_path, list) or not raw_path:
            continue
        try:
            parts = [part.decode() for part in raw_path]
        except UnicodeDecodeError as e:
            raise torrent.Unsafe(f"pad path is not UTF-8: {raw_path!r}") from e
        if parts[0] != PAD_DIR:
            continue
        rel = "/".join(parts)
        if why := unsafe_path(rel, windows=windows):
            raise torrent.Unsafe(why)
        size = int(entry[b"length"])
        if size < 0:
            raise torrent.Unsafe(f"{rel}: negative pad file length")
        if rel in seen_sizes:
            if seen_sizes[rel] != size:
                raise torrent.Unsafe(f"{rel}: conflicting pad file sizes")
            continue
        seen_sizes[rel] = size
        materialized.append((rel, size))
    if problem := next(collisions([rel for rel, _ in materialized]), None):
        raise torrent.Unsafe(problem)
    return bep47_count, materialized

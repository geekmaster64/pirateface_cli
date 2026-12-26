"""The stored value: compact JSON with up to 4 torrent entries, at most 1000 bytes bencoded."""

import json
import re
import time
import urllib.parse

import libtorrent as lt

from pirateface.client.files import real_files

_MAX_VALUE = 1000  # BEP 44's limit on the bencoded value
_MAX_ENTRIES = 4
MAX_NOTE = 80
MAX_NAME = 255
_MAX_INT = (1 << 63) - 1  # signed 64-bit ceiling: safe for float conversion in ui._mb
_MAX_AT = 32_503_680_000  # 3000-01-01 UTC: safe for time.localtime across Linux, macOS, and Windows
_FUTURE_SKEW = 300
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _encode(repo, entries):
    return json.dumps({"v": 1, "repo": repo, "t": entries}, separators=(",", ":"), ensure_ascii=False).encode()


def _utf8_str(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _entry(raw):
    """A stored entry with only the known fields, or None if it is malformed."""
    if not isinstance(raw, dict):
        return None
    e = {k: raw[k] for k in ("ih", "ih2", "n", "sz", "f", "at", "note") if k in raw}
    # libtorrent uses an all-zero hash to mean absent. The other hash can still be usable.
    for k, width in (("ih", 40), ("ih2", 64)):
        if e.get(k) == "0" * width:
            del e[k]
    if not (e.get("ih") or e.get("ih2")):
        return None
    ok = (
        all(_utf8_str(e.get(k, "")) for k in ("ih", "ih2", "n", "note"))
        and all(
            type(e.get(k, 0)) is int and 0 <= e.get(k, 0) <= limit
            for k, limit in (("sz", _MAX_INT), ("f", _MAX_INT), ("at", _MAX_AT))
        )
        and ("ih" not in e or bool(_HEX40.fullmatch(e["ih"])))
        and ("ih2" not in e or bool(_HEX64.fullmatch(e["ih2"])))
        and len(e.get("n", "")) <= MAX_NAME
        and len(e.get("note", "")) <= MAX_NOTE
    )
    return e if ok else None


def entries(item, repo):
    """The valid entries of a stored value for repo; a malformed value has none."""
    if not isinstance(item, (bytes, bytearray, str)):
        return []
    try:
        value = json.loads(item)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return []
    if not (isinstance(value, dict) and value.get("v") == 1 and value.get("repo") == repo):
        return []
    found = value.get("t")
    return [e for e in map(_entry, found) if e] if isinstance(found, list) else []


def _same(a, b):
    return any(a.get(k) and a.get(k) == b.get(k) for k in ("ih", "ih2"))


def merge(item, repo, entry):
    """The value to put: entry first, then the newest other entries that still fit in 1000 bytes, 4 at most."""
    entry = _entry(entry)
    if not entry:
        raise ValueError("this torrent has no valid entry for the DHT pointer")
    kept = [entry]
    if len(lt.bencode(_encode(repo, kept))) > _MAX_VALUE:
        raise ValueError("this torrent's entry alone is over the 1000 bytes a DHT item can hold")
    horizon = max(int(time.time()), entry.get("at", 0)) + _FUTURE_SKEW

    def _recency(e):
        ts = e.get("at", 0)
        return 0 if ts > horizon else ts

    for e in sorted(entries(item, repo), key=_recency, reverse=True):
        if len(kept) == _MAX_ENTRIES:
            break
        if not any(_same(e, other) for other in kept) and len(lt.bencode(_encode(repo, [*kept, e]))) <= _MAX_VALUE:
            kept.append(e)
    return _encode(repo, kept)


def from_torrent_info(ti):
    hashes, fs = ti.info_hashes(), ti.files()
    real = real_files(fs)
    return {
        "ih": str(hashes.v1) if hashes.has_v1() else None,
        "ih2": str(hashes.v2) if hashes.has_v2() else None,
        "n": ti.name(),
        "sz": sum(fs.file_size(i) for i in real),
        "f": len(real),
    }


def magnet_of(e):
    params = []
    if e.get("ih"):
        params.append(f"xt=urn:btih:{e['ih']}")
    if e.get("ih2"):
        params.append(f"xt=urn:btmh:1220{e['ih2']}")
    if e.get("n"):
        params.append(f"dn={urllib.parse.quote(e['n'])}")
    return "magnet:?" + "&".join(params)

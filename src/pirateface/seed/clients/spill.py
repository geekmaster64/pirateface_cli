"""spill (Unix control socket) torrent client."""

import base64
import contextlib
import json
import os
import re
import socket
import sys
import time
from pathlib import Path

from pirateface.seed import package
from pirateface.seed.clients.common import (
    KEYED,
    AlreadyPresent,
    LoginRefused,
    RecheckStatus,
    is_pirateface,
    tracker_update_loop,
)

_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_MIN_VERSION = (0, 8, 4)
_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


class _RpcError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _parse_version(text):
    """Parse a leading major.minor.patch tuple from a spill version string, or None."""
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _default_socket():
    """Platform default control socket path matching spill's config defaults."""
    if explicit := os.environ.get("SPILL_SOCKET"):
        return Path(explicit).expanduser()
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "spill" / "spill.sock"
    if runtime := os.environ.get("XDG_RUNTIME_DIR"):
        return Path(runtime) / "spill.sock"
    return home / ".local" / "state" / "spill" / "spill.sock"


def _abs_output_dir(save_dir):
    """Absolute output_dir path as required by spill's control API (preserving root symlinks)."""
    return str(Path(save_dir).expanduser().absolute())


def _normalize(row):
    """Map a spill torrent status object onto the client entry fields callers expect."""
    completed = bool(row.get("completed"))
    total = row.get("total_bytes") or 0
    verified = row.get("verified_bytes") or 0
    wanted = row.get("wanted_bytes") or 0
    wanted_verified = row.get("wanted_verified_bytes") or 0
    progress = 1 if completed else (min(0.9999, verified / total) if total > 0 else 0)
    return {
        "hash": row["id"],
        "infohash_v1": row.get("v1") or "",
        "infohash_v2": row.get("v2") or "",
        "name": row.get("name") or "",
        "save_path": row.get("output_dir") or "",
        "state": row.get("state") or "",
        "progress": progress,
        "size": total,
        "total_size": total,
        "amount_left": 0 if completed else max(0, wanted - wanted_verified),
        "last_error": row.get("last_error"),
    }


def _flatten_tiers(tiers):
    return [url for tier in (tiers or []) for url in tier]


def _already(torrent):
    """The error for a torrent spill already holds, naming where it is."""
    where = torrent.get("save_path") or "an unknown folder"
    return AlreadyPresent(f"spill already has this torrent (saving to {where}); pf will not add or remove it")


class Spill:
    name = "spill"

    def __init__(self):
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("spill is only available on Linux and macOS")
        self.socket_path = _default_socket()
        health = self.rpc({"op": "health"}, timeout=5)
        if not isinstance(health, dict) or "version" not in health:
            raise OSError("unexpected response from spill control socket")
        version = health["version"]
        parsed = _parse_version(version)
        if parsed is None or parsed < _MIN_VERSION:
            min_str = ".".join(str(n) for n in _MIN_VERSION)
            raise LoginRefused(f"spill {version} is too old; upgrade to spill >= {min_str}")

    def rpc(self, payload, timeout=30):
        raw = json.dumps(payload).encode() + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(max(timeout, 0.001) if timeout is not None else None)
            sock.connect(str(self.socket_path))
            sock.sendall(raw)
            buf = bytearray()
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > _MAX_RESPONSE_BYTES:
                    raise RuntimeError("spill response exceeded size limit")
                if b"\n" in chunk:
                    break
        if not buf:
            raise OSError("empty response from spill control socket")
        line = buf.split(b"\n", 1)[0]
        reply = json.loads(line.decode())
        code = reply.get("code")
        if code != 0:
            raise _RpcError(code, reply.get("error") or "spill command failed")
        return reply["data"]

    def _raw_torrents(self, timeout=30):
        data = self.rpc({"op": "list", "summary": False}, timeout=timeout)
        return data.get("torrents", [])

    def torrents(self, timeout=30):
        return [_normalize(row) for row in self._raw_torrents(timeout=timeout)]

    def trackers(self, h, timeout=30):
        row = self.rpc({"op": "get", "id": h}, timeout=timeout)
        return _flatten_tiers(row.get("tracker_tiers"))

    def torrents_named(self, name):
        """(save folder, tracker URLs, file paths inside the torrent) of each torrent called name."""
        found = []
        for row in self._raw_torrents():
            if (row.get("name") or "") != name:
                continue
            files = self.rpc({"op": "files", "id": row["id"]}).get("files", [])
            # spill's layout paths are already relative to the torrent root name.
            paths = [f["path"] for f in files if not f.get("padding")]
            found.append((row.get("output_dir") or "", _flatten_tiers(row.get("tracker_tiers")), paths))
        return found

    def export(self, h):
        """The stored .torrent bytes of a torrent in spill (requires spill >= 0.8.4)."""
        data = self.rpc({"op": "export", "id": h})
        return base64.b64decode(data["metainfo"])

    def find(self, *infohashes):
        """The client's entry matching any infohash or torrent ID, or None."""
        ids = ("hash", "infohash_v1", "infohash_v2")
        wanted = {h.casefold() for h in infohashes if isinstance(h, str) and h and h.strip("0")}
        if not wanted:
            return None
        return next(
            (
                t
                for t in self.torrents()
                if wanted.intersection(
                    v.casefold() for k in ids if isinstance(v := t.get(k), str) and v and v.strip("0")
                )
            ),
            None,
        )

    def has(self, infohash):
        return self.find(infohash) is not None

    def revive(self, v1):
        """Recheck and resume a torrent left paused or retrying with an error, e.g. after its files were
        relinked under the same save path. True when it was stuck and is now recovering; False otherwise."""
        torrent = self.find(v1)
        if not torrent or not torrent.get("last_error"):
            return False
        self.rpc({"op": "resume", "id": torrent["hash"]})
        return True

    def all_infohashes(self):
        """Every infohash spill holds, casefolded (v1, v2, and stable ID)."""
        found = set()
        for t in self.torrents():
            for key in ("hash", "infohash_v1", "infohash_v2"):
                if value := str(t.get(key, "")):
                    found.add(value.casefold())
        return found

    def add_magnet(self, magnet, save_dir):
        """Add one magnet with the given save path and announce_all_tiers enabled."""
        self.rpc(
            {
                "op": "add",
                "magnet": magnet,
                "output_dir": _abs_output_dir(save_dir),
                "paused": False,
                "settings": {"announce_all_tiers": True},
            }
        )

    def add_magnets(self, urls):
        """Add magnet links using spill's default download_dir, skipping already-present duplicates."""
        for url in urls:
            try:
                self.rpc(
                    {
                        "op": "add",
                        "magnet": url,
                        "paused": False,
                        "settings": {"announce_all_tiers": True},
                    }
                )
            except _RpcError as exc:
                if exc.code == 2 and "already exists" in str(exc).casefold():
                    continue
                raise

    def add(self, data, save_dir, skip_checking=False, paused=None, stopped=None):
        del skip_checking  # spill always verifies existing files before seeding
        is_paused = bool(paused or stopped)
        reply = self.rpc(
            {
                "op": "add",
                "metainfo": base64.b64encode(data).decode(),
                "output_dir": _abs_output_dir(save_dir),
                "paused": is_paused,
                "settings": {"announce_all_tiers": True},
            }
        )
        return [reply["id"]] if isinstance(reply, dict) and reply.get("id") else []

    def add_paused_and_recheck(self, data, save_dir, v1, timeout=1800):
        """Add the torrent paused for offline rechecking; resume only a complete verified match.

        An incomplete or timed out add is removed without deleting staged links or source files. A torrent
        spill already holds is left alone and reported via AlreadyPresent: nothing is added or removed.
        """
        v2 = None
        with contextlib.suppress(RuntimeError):
            _, _, v2, _ = package.info(data)
        ids = [h for h in (v1, v2) if h and h.strip("0")]
        if existing := self.find(*ids):
            raise _already(existing)
        try:
            added_ids = self.add(data, save_dir, paused=True)
        except _RpcError as exc:
            if exc.code == 2 and "already exists" in str(exc).casefold():
                if current := self.find(*ids):
                    raise _already(current) from None
                raise AlreadyPresent("spill already has this torrent; pf will not add or remove it") from None
            raise
        ids.extend(added_ids)
        torrent_id = added_ids[0] if added_ids else None
        try:
            if not torrent_id:
                added = self.find(*ids)
                if not added:
                    raise RuntimeError("spill did not report the added torrent")
                torrent_id = added["hash"]
            self.rpc({"op": "recheck", "id": torrent_id})
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                row = self.rpc({"op": "get", "id": torrent_id})
                # A failed recheck can stay in state="queued" with retry_at set; check last_error first.
                if row.get("last_error"):
                    self.remove(torrent_id)
                    return RecheckStatus.INCOMPLETE
                state = row.get("state", "")
                if state not in ("checking", "queued", "starting", "recovering", "stopping"):
                    if row.get("completed"):
                        self.rpc({"op": "resume", "id": torrent_id})
                        return RecheckStatus.SEEDING
                    self.remove(torrent_id)
                    return RecheckStatus.INCOMPLETE
                time.sleep(0.5)
            self.remove(torrent_id)
            return RecheckStatus.INCOMPLETE
        except BaseException:
            with contextlib.suppress(Exception):
                if torrent_id:
                    self.remove(torrent_id)
                elif current := self.find(*ids):
                    self.remove(current["hash"])
            raise

    def remove(self, torrent_hash):
        """Remove a torrent while keeping its files on disk."""
        self.rpc({"op": "remove", "id": torrent_hash, "delete_payload": False})

    def force_start(self, v2):
        """No-op: spill does not queue seeds behind qBittorrent's 3-upload cap."""
        del v2

    def add_tracker(self, infohash, url):
        """Append a seeding tracker tier and enable per-tier announcing on a public torrent."""
        row = self.rpc({"op": "get", "id": infohash})
        tiers = row.get("tracker_tiers") or []
        settings = row.get("settings") or {}
        is_private = bool(row.get("private"))
        urls = _flatten_tiers(tiers)
        needs_all_tiers = not is_private and not settings.get("announce_all_tiers")
        needs_url = url not in urls
        if not needs_url and not needs_all_tiers:
            return
        values = {}
        if needs_all_tiers:
            values["announce_all_tiers"] = True
        if needs_url:
            values["tracker_tiers"] = [*tiers, [url]]
        self.rpc({"op": "set", "id": row["id"], "values": values})

    def update_trackers(self, mine):
        rows = self._raw_torrents()
        enabled_all_tiers = 0

        def mutate(row, _urls):
            tiers = row.get("tracker_tiers") or []
            kept = []
            for tier in tiers:
                cleaned = [u for u in tier if not KEYED.match(u)]
                if cleaned:
                    kept.append(cleaned)
            kept.append([mine])
            values = {"tracker_tiers": kept}
            if not row.get("private"):
                values["announce_all_tiers"] = True
            self.rpc({"op": "set", "id": row["id"], "values": values})

        added, current, skipped, _changed = tracker_update_loop(
            rows,
            mine,
            lambda row: _flatten_tiers(row.get("tracker_tiers")),
            mutate,
        )
        # Torrents that already carried `mine` (e.g. added directly via `spill add`) still need
        # announce_all_tiers enabled so spill announces beyond the first working tier.
        for row in rows:
            urls = _flatten_tiers(row.get("tracker_tiers"))
            if (
                is_pirateface(urls)
                and mine in urls
                and not row.get("private")
                and not (row.get("settings") or {}).get("announce_all_tiers")
            ):
                self.rpc({"op": "set", "id": row["id"], "values": {"announce_all_tiers": True}})
                enabled_all_tiers += 1
        extra = f" Enabled announce_all_tiers on {enabled_all_tiers} existing torrent(s)." if enabled_all_tiers else ""
        return added, current, skipped, extra

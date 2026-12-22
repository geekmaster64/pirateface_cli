"""Transmission (RPC) torrent client."""

import base64
import json
import os
import urllib.error

from pirateface._internal.http import NO_REDIRECTS
from pirateface._internal.http import open_request as _http_open_request
from pirateface.seed.clients.common import KEYED, LoginRefused, tracker_update_loop, warn_plain_http


class Transmission:
    name = "Transmission"

    def __init__(self):
        host = os.environ.get("TR_HOST") or "localhost:9091"
        url = host if host.startswith("http") else f"http://{host}"
        self.url = url.rstrip("/") + ("" if url.endswith("/rpc") else "/transmission/rpc")
        self.headers = {"Content-Type": "application/json"}
        if os.environ.get("TR_AUTH"):
            warn_plain_http(self.url, "TR_AUTH")
            self.headers["Authorization"] = "Basic " + base64.b64encode(os.environ["TR_AUTH"].encode()).decode()
        self.version = self.rpc("session-get", {"fields": ["rpc-version"]}).get("rpc-version", 0)

    def rpc(self, method, args):
        body = json.dumps({"method": method, "arguments": args}).encode()
        for _ in range(2):
            try:
                # No redirect is followed: the Authorization header is this account's password in base64, and
                # urllib's default opener carries it to whatever host a 3xx names. A redirect is then a wrong
                # TR_HOST the user has to fix, not a credential handed to another server.
                with _http_open_request(
                    self.url, 30, headers=self.headers, data=body, method="POST", policy=NO_REDIRECTS
                ) as r:
                    out = json.load(r)
                if out.get("result") != "success":
                    raise RuntimeError(out.get("result"))
                return out["arguments"]
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise LoginRefused("Transmission refused the login: check TR_AUTH (user:pass)") from e
                if 300 <= e.code < 400:
                    where = e.headers.get("Location") or "another host"
                    raise LoginRefused(
                        f"Transmission redirected to {where}; point TR_HOST at the server itself, not at a "
                        "URL that redirects to it"
                    ) from e
                if e.code != 409:
                    raise
                session_id = e.headers.get("X-Transmission-Session-Id")
                if not session_id:  # without one, the retry asks the same thing and gets the same 409
                    raise RuntimeError("Transmission's 409 answer carried no X-Transmission-Session-Id") from e
                self.headers["X-Transmission-Session-Id"] = session_id
        raise RuntimeError("no Transmission session id")

    def has(self, v1):
        return bool(self.rpc("torrent-get", {"ids": [v1], "fields": ["id"]})["torrents"])

    def add(self, data, save_dir):
        self.rpc("torrent-add", {"metainfo": base64.b64encode(data).decode(), "download-dir": str(save_dir)})

    def update_trackers(self, mine):
        def mutate(t, _urls):
            trackers = t["trackers"]
            keep = [x for x in trackers if not KEYED.match(x["announce"])]  # a key replaced at /account
            if self.version >= 17:  # Transmission 4: trackerList, one tier per blank-line block
                tiers = {}
                for x in keep:
                    tiers.setdefault(x["tier"], []).append(x["announce"])
                lines = "\n\n".join("\n".join(v) for _, v in sorted(tiers.items()))
                self.rpc("torrent-set", {"ids": [t["id"]], "trackerList": lines + "\n\n" + mine})
            else:
                old = [x["id"] for x in trackers if KEYED.match(x["announce"])]
                if old:
                    self.rpc("torrent-set", {"ids": [t["id"]], "trackerRemove": old})
                self.rpc("torrent-set", {"ids": [t["id"]], "trackerAdd": [mine]})

        added, current, skipped, changed = tracker_update_loop(
            self.rpc("torrent-get", {"fields": ["id", "trackers"]})["torrents"],
            mine,
            lambda t: [x["announce"] for x in t["trackers"]],
            mutate,
        )
        if changed:
            self.rpc("torrent-reannounce", {"ids": [t["id"] for t in changed]})
        return added, current, skipped, ""

    def torrents_named(self, name):
        """(save folder, tracker URLs, file paths inside the torrent) of each torrent called name."""
        fields = ["name", "downloadDir", "trackers", "files"]
        return [
            (
                t["downloadDir"],
                [x["announce"] for x in t["trackers"]],
                [f["name"].removeprefix(name + "/") for f in t["files"]],
            )
            for t in self.rpc("torrent-get", {"fields": fields})["torrents"]
            if t["name"] == name
        ]

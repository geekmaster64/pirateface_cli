"""pf keep resolve: Pirate Face's witness record for the repo id, then its DHT pointer and the next step."""

import json
import sys
import time
import urllib.parse

from pirateface.client import alerts
from pirateface.client.api.models import Unreachable
from pirateface.client.api.transport import _get
from pirateface.config import API
from pirateface.keep import ed25519, key, record

WARNING = "pointer from the DHT; anyone can write it; your download is checked against this infohash"
_RESOLVE_TIMEOUT = 60
_WITNESS_TIMEOUT = 10
_WITHHELD = "Pirate Face withholds this model."


def witness(repo):
    """Pirate Face's answer for repo: {"entry": its newest witness entry or None, "files", "filesTruncated",
    "withheld"}, or a short reason it could not be had: no answer, an error status (400 for a bad id), or a body
    that is not an answer about this repo."""
    url = f"{API}/api/provenance?" + urllib.parse.urlencode({"repo": repo, "limit": 1})
    try:
        status, body = _get(url, _WITNESS_TIMEOUT)
    except Unreachable:
        return f"no answer from {API}"
    if status >= 400:
        return f"HTTP {status}"
    try:
        answer = json.loads(body)
    except ValueError:  # JSONDecodeError, UnicodeDecodeError
        return "the answer is not JSON"
    if not isinstance(answer, dict) or str(answer.get("repo", "")).lower() != repo:
        return "the answer is not about this repo"
    entries = answer.get("entries") if isinstance(answer.get("entries"), list) else []
    files = answer.get("files") if isinstance(answer.get("files"), list) else []
    return {
        "entry": next((e for e in entries if isinstance(e, dict) and str(e.get("repoId", "")).lower() == repo), None),
        "files": [f for f in files if isinstance(f, dict)],
        "filesTruncated": answer.get("filesTruncated") is True,
        "withheld": answer.get("withheld") is True,
    }


def _print_witness(repo, w, files):
    from pirateface import ui

    if isinstance(w, str):
        print(f"warning: could not get provenance from Pirate Face ({w}); continuing without it", file=sys.stderr)
        return
    e = w["entry"]
    if not e:
        print(f"warning: Pirate Face has no provenance record for {repo}", file=sys.stderr)
        return
    sizes = [f.get("size") for f in w["files"]]
    known = sum(n for n in sizes if isinstance(n, int))
    some = "at least " if w["filesTruncated"] else ""
    count = f"{some}{len(sizes)} file" + ("" if len(sizes) == 1 else "s")
    total = ("at least " if some or None in sizes else "") + ui._mb(known)
    facts = (f"revision {str(e.get('revision', ''))[:7]}", *((count, total) if sizes else ()))
    print(f"Published by {str(e.get('repoId') or repo).split('/')[0]} on Hugging Face")
    print(f"Witnessed by Pirate Face on {str(e.get('witnessedAt', ''))[:10]} ({', '.join(facts)})")
    for f in w["files"] if files else []:
        n = "?" if f.get("size") is None else f["size"]
        print(f"    {f.get('sha256', '-')}  {n:>12}  {f.get('path', '')}")
    if files and w["filesTruncated"]:
        print("    (list truncated)")


def resolve(args):
    from pirateface.client.torrent.session import _get_session

    repo = key.normalize(args.repo)
    w = witness(repo)
    shown = w if isinstance(w, dict) else None
    provenance = "unreachable" if shown is None else "ok" if shown["entry"] else "none"
    # a model Pirate Face withholds: the witness lines and the withheld line, no DHT lookup and no magnet
    if shown and shown["withheld"]:
        if args.json:
            print(json.dumps({"repo": repo, "provenance": provenance, "witness": shown, "withheld": True}, indent=2))
            return 1
        _print_witness(repo, w, args.files)
        print(_WITHHELD)
        return 1
    public_key = ed25519.keypair(key.repo_seed(repo))[1]
    found = alerts.dht_get(_get_session(), public_key, key.SALT, _RESOLVE_TIMEOUT)
    listed = record.entries(found[1], repo) if found else []
    for e in listed:
        e["magnet"] = record.magnet_of(e)
    if args.json:
        out = {"repo": repo, "provenance": provenance, "witness": shown, "withheld": False, "seq": found and found[0]}
        print(json.dumps({**out, "warning": WARNING, "t": listed}, indent=2))
        return 0 if listed else 1
    _print_witness(repo, w, args.files)
    if not listed:
        sys.stdout.flush()  # the witness block first, even when stdout is a pipe
        print(f"no pointer for {repo} on the DHT", file=sys.stderr)
        return 1
    from pirateface import ui

    if provenance == "ok":
        print()
    print(f"{repo}: {WARNING}")
    for e in listed:
        print()
        published = None
        if "at" in e:
            try:
                published = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["at"]))
            except (OverflowError, OSError, ValueError):
                published = None
        ui.aligned(
            [
                ("name", ui.printable(e["n"]) if e.get("n") else None),
                ("size", ui._mb(e["sz"]) if "sz" in e else None),
                ("files", e.get("f")),
                ("published", published),
                ("note", ui.printable(e["note"]) if e.get("note") else None),
                ("magnet", e["magnet"]),
            ]
        )
    magnet = listed[0]["magnet"]
    print("\nto fetch it and keep it findable:")
    print(f'    pf download "{magnet}"')
    print(f'    pf seed "{magnet}" FOLDER')
    print(f'    pf keep publish "{magnet}" --repo {repo}')
    return 0

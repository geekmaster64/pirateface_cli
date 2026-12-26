"""pf keep: a pointer to a model's torrent on the DHT, found by its repo id alone (BEP 44 mutable item).

The key is derived from the repo id, so anyone who knows the id can read the pointer, and anyone can write it.
The pointer only says where to look: the torrent client checks every piece against the infohash it names.
The pointer is DHT-only: nothing is added to qBittorrent or downloaded. `resolve` asks Pirate Face first for the
witness record it holds for the id; `publish` does not.

Modules: key (repo id to BEP 44 key), ed25519 (public key), record (the stored value and its merge),
publish, resolve.
"""

import sys

from pirateface.keep import publish, record, resolve


def register(subparsers):
    from pirateface.cli.arguments import _nonempty

    p = subparsers.add_parser(
        "keep",
        help="publish or find a model's magnet on the DHT by its repo id",
        description="A pointer from a repo id to a torrent, stored on the BitTorrent DHT (BEP 44) under a key "
        "anyone can derive from the id. It keeps a model findable after it leaves Hugging Face. Anyone can write "
        "it; your torrent client checks every piece against the infohash it names.",
    )
    sub = p.add_subparsers(dest="keep_cmd", required=True)
    pub = sub.add_parser(
        "publish",
        help="add a torrent to the repo id's pointer and keep it fresh",
        description="Adds the torrent to the pointer for --repo, keeping the entries others published (4 newest "
        "that fit). Without --once it republishes every 30 minutes until Ctrl-C, since DHT nodes drop items after "
        "about 2 hours. Nothing is added to qBittorrent and nothing is downloaded. Keep the files seeded "
        "(e.g. `pf seed <magnet> FOLDER`), or the pointer leads nowhere.",
    )
    pub.add_argument(
        "target", type=_nonempty, help="a .torrent file, magnet:? URI or bare infohash (40-hex v1, 64-hex v2)"
    )
    pub.add_argument("--repo", required=True, help="Hugging Face id, author/model")
    pub.add_argument("--note", help=f"a short public note, {record.MAX_NOTE} characters at most")
    pub.add_argument("--once", action="store_true", help="publish once and exit")
    res = sub.add_parser(
        "resolve",
        help="print Pirate Face's witness record and the magnets the DHT holds for a repo id",
        description="Prints Pirate Face's newest witness record for the repo id, if it has one, then each entry "
        f"of the repo id's DHT pointer with its magnet and how to fetch it ({resolve.WARNING}).",
    )
    res.add_argument("repo", help="Hugging Face id, author/model")
    res.add_argument("--json", action="store_true", help="print JSON")
    res.add_argument("--files", action="store_true", help="also print each witnessed file's sha256")
    return p


def run(args):
    try:
        return publish.publish(args) if args.keep_cmd == "publish" else resolve.resolve(args)
    except (ValueError, RuntimeError) as e:  # bad repo id, note or target; a torrent error while fetching metadata
        print(f"error: {e}", file=sys.stderr)
        return 1

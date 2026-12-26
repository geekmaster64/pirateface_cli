"""pf origin: hash local files (file or directory, recursive) and report where they came from.

Two modes: live against POST {base}/api/trust/by-sha256 (the Pirate Face trust API; base configurable via
PF_API_BASE, falling back to the site's own PF_API config), or --index with a trust-index.jsonl.gz (fully
offline, zero network calls). Output is Level-1 origin reporting: where the file came from (HF, ModelScope,
Ollama, lab), never a safety claim. Site down is reported, never crashed on.
"""

import http.client
import json
import sys
import zlib

from pirateface import ui
from pirateface.origin import collect, labels, lookup


def register(subparsers):
    from pirateface.cli.arguments import _nonempty

    p = subparsers.add_parser(
        "origin",
        help="report where local files came from (sha256, Level-1 origin)",
        description="Hashes each file (file or directory, recursive) to sha256 and reports where each file came from: "
        "HF, ModelScope, Ollama or lab. Default: the site's trust API. --index: fully offline, no network.",
    )
    p.add_argument("paths", type=_nonempty, nargs="+", help="file(s) and folder(s) (folders searched recursively)")
    p.add_argument("--index", type=_nonempty, metavar="PATH", help="offline: a trust-index.jsonl.gz (no network calls)")
    p.add_argument("--json", action="store_true", help="print JSON instead of one line per file")
    p.add_argument("--all", action="store_true", help="include files under 1 MiB (default: skipped)")
    return p


def run(args):
    hashed, errors = collect.collect(args.paths, args.all)
    if not hashed:
        return 1
    hashes = sorted({d for _, d, _ in hashed})

    origins = {}  # sha256 -> [rows]
    if args.index:
        try:
            loaded = lookup.load_index(args.index, wanted=set(hashes))
        except (OSError, EOFError, zlib.error, ValueError) as e:
            print(f"error: could not read {args.index} ({e})", file=sys.stderr)
            return 1
        for digest in hashes:
            origins[digest] = loaded.get(digest, [])
    else:
        try:
            origins = lookup.lookup_live(lookup.base(), hashes)
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            TypeError,
        ) as e:  # site down, refused, unreadable: report, never crash
            print(
                f"error: could not reach the trust API ({e}). Use --index with a trust-index.jsonl.gz for offline.",
                file=sys.stderr,
            )
            return 1

    findings = []
    for path, digest, size in hashed:
        rows = origins.get(digest, [])
        findings.append(
            {
                "path": str(path),
                "sha256": digest,
                "size_bytes": size,
                "origins": rows,
                "origin_label": labels.origin_label(rows),
            }
        )

    if args.json:
        print(json.dumps(findings, indent=2))
    else:
        for f in findings:
            print(f"{ui.printable(f['path'])}  {ui.printable(f['origin_label'])}")
    if any(not f["origins"] for f in findings) or errors:
        return 1
    return 0

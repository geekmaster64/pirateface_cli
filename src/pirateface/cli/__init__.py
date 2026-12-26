import argparse
import sys

import pirateface._internal.boot  # noqa: F401  # uv tools skip .pth files

_VC_REDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    try:
        return _main()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        sys.exit(130)  # Ctrl-C is how pf work is meant to stop: a message, not a traceback
    except ImportError as error:
        if not _is_windows_libtorrent_import_error(error):
            raise
        print(
            "error: libtorrent failed to load on Windows. Install the Microsoft Visual C++ "
            f"Redistributable (x64), then run pf again: {_VC_REDIST_URL}",
            file=sys.stderr,
        )
        sys.exit(1)


def _is_windows_libtorrent_import_error(error):
    if sys.platform != "win32":
        return False
    return error.name == "libtorrent" or ("libtorrent" in str(error) and "DLL load failed" in str(error))


def _main():
    p = argparse.ArgumentParser(
        prog="pf",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Get a model, seed it, then add the layers the swarm can use.\n"
            "\n"
            "  pf download <repo|magnet>    swarm, then Hugging Face -- or the DHT from a magnet\n"
            "  pf seed <repo|magnet>        seed the listing, or submit it -- a magnet or infohash, no site\n"
            "  pf seed --update-per-file    per-file swarms for what you already seed\n"
            "  pf seed --upgrade org/model  v1 only becomes hybrid v1+v2\n"
            "  pf seed --dual-seed          1.1 twin alongside 1.0, same bytes (qBittorrent/spill)\n"
            "  pf work --once               one queued model, from Hugging Face\n"
            "  pf seed --budget SIZE          pledge disk space; auto-rotate the most-needed model files (pf smart-seed)\n"
            "  pf seed --build                only build queued models and submit them; keeps nothing on disk\n"
            "  pf restore PATH              put a .torrent back on a listing\n"
            "  pf index [--sync|--add]      show the cached index, mirror it, or add it to qBittorrent\n"
            "  pf keep publish|resolve      a magnet pointer on the DHT, found by repo id\n"
            "  pf find-model FILE           what listed models hold this file (sha256)\n"
            "  pf origin <path...>          where local model files came from (--index for offline)\n"
            "  pf dedupe                    find duplicate Hugging Face cache blobs (--apply to hardlink)"
        ),
    )
    from pirateface.client.api import VERSION

    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True, title="commands")
    from pirateface import dedupe, keep, origin, status
    from pirateface.cli import download, find_model, index, restore, seed, smart_seed, submit, work

    commands = (
        ("download", download),
        ("seed", seed),
        ("submit", submit),
        ("work", work),
        ("smart-seed", smart_seed),
        ("restore", restore),
        ("index", index),
        ("find-model", find_model),
        ("dedupe", dedupe),
        ("origin", origin),
        ("status", status),
        ("keep", keep),
    )
    for _name, module in commands:
        module.register(sub)
    args = p.parse_args()

    # Reported once, on every command: config.py cannot raise at import (pirateface.pth imports it at
    # every Python start), so a value it refused is said here instead of passing silently.
    from pirateface import config as _config

    if _config.TIMEOUT_ERROR:
        print(f"[pirateface] {_config.TIMEOUT_ERROR}; using the default", file=sys.stderr)

    return dict(commands)[args.cmd].run(args)

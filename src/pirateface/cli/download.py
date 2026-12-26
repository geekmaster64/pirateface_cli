import os
import sys

from pirateface.cli.arguments import _file_path, _nonempty, _swarm_rate


def _swarm_settings(config, args):
    """Apply the download's swarm settings before the libtorrent session exists. Explicit CLI flags win;
    otherwise the environment-provided defaults from config.py stand."""
    config.SWARM_NO_UPLOAD = args.no_upload or config.SWARM_NO_UPLOAD
    config.SWARM_NO_DHT = args.no_dht or config.SWARM_NO_DHT
    if args.upload_rate is not None:
        config.SWARM_UPLOAD_RATE = args.upload_rate
        config.SWARM_UPLOAD_RATE_ERROR = None
    if args.download_rate is not None:
        config.SWARM_DOWNLOAD_RATE = args.download_rate


def _missing_from_repo(error):
    """True only when the file's metadata request said it is not in the repo: an offline or swarm-only GET also
    reports EntryNotFound, and its own message is the one the user needs."""
    request = getattr(error.response, "request", None)
    return request is not None and request.method == "HEAD"


def _save_torrent(torrent, target, repo_id, accept_terms=None):
    """Write the .torrent the download used, when the caller asked for it; nothing else changes."""
    if not target:
        return
    try:
        torrent.save_torrent(target, repo_id, accept_terms=accept_terms)
    except torrent.Unavailable:
        print("[pirateface] no .torrent saved: this repo has no swarm", file=sys.stderr)


def register(sub):
    d = sub.add_parser(
        "download",
        help="get a model into the Hugging Face cache",
        description="A magnet or infohash is fetched with no Pirate Face tracker or index: no fallback, and the files are "
        "not checked against any listing. A magnet also uses its own trackers and web seeds; a bare infohash is over "
        "the DHT only.",
    )
    d.add_argument("repo_id", help="a repo id, or a magnet:? URI or bare infohash (40-hex v1, 64-hex v2)")
    d.add_argument("--revision", type=_nonempty)
    d.add_argument(
        "--local-dir",
        type=_nonempty,
        help="download destination (default: Hugging Face cache for repo IDs; "
        "current directory for magnets and infohashes)",
    )
    d.add_argument("--hf-first", action="store_true", help="Hugging Face first, the swarm only when it fails")
    d.add_argument(
        "--accept-terms",
        metavar="TERMS_ID",
        help="accept the listing's license terms before the swarm (from the site's 403 error message)",
    )
    d.add_argument(
        "--file",
        dest="files",
        action="append",
        type=_file_path,
        metavar="PATH",
        help="download only this file, repeatable (a repo id only: a magnet or infohash carries every file)",
    )
    d.add_argument(
        "--max-upload-rate",
        dest="upload_rate",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap the swarm's upload at this many decimal MB/s (default: unlimited)",
    )
    d.add_argument(
        "--no-upload",
        action="store_true",
        help="cap swarm uploads at 1 byte/s while downloading (not zero)",
    )
    d.add_argument(
        "--no-dht",
        action="store_true",
        help="disable DHT and peer exchange (PEX); trackers and web seeds remain available",
    )
    d.add_argument(
        "--save-torrent",
        type=_nonempty,
        metavar="PATH",
        help="also write the torrent's .torrent here (metainfo only, no trackers)",
    )
    d.add_argument(
        "--max-download-rate",
        dest="download_rate",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap the swarm's download at this many decimal MB/s (default: unlimited)",
    )


def _download_magnet(args, magnet, ui, target, unavailable):
    if args.revision:
        sys.exit("error: --revision can't be used with a magnet or infohash")
    if args.hf_first:
        sys.exit("error: --hf-first can't be used with a magnet or infohash")
    if args.files:
        sys.exit("error: --file can't be used with a magnet or infohash: they carry every file")
    try:
        magnet.download(target, args.local_dir, args.save_torrent)
    except (TimeoutError, RuntimeError, unavailable) as e:
        # timeout, unsafe path, torrent error: a message, not a stack trace
        sys.exit(f"error: {e}")
    ui.star_hint()


def _download_files(args, hf_hub_download, not_found, torrent, ui):
    # One file at a time: allow_patterns is a glob, so "model[1].bin" would also match other names, and a
    # pattern that matches nothing is not an error there. This names the file it cannot find instead.
    paths = []
    for name in dict.fromkeys(args.files):  # a repeated --file is one download
        try:
            paths.append(hf_hub_download(args.repo_id, name, revision=args.revision, local_dir=args.local_dir))
        except not_found as e:
            if not _missing_from_repo(e):
                sys.exit(f"error: {e}")  # the swarm-only GET fallback: its own message is the useful one
            sys.exit(f"error: {args.repo_id} has no file {name}")
        except Exception as e:  # not an OSError-only path: huggingface_hub raises httpx2 errors
            sys.exit(f"error: {e}")
    _save_torrent(torrent, args.save_torrent, args.repo_id, args.accept_terms)
    ui.download_summary()
    print("\n".join(paths))
    ui.star_hint()


def _download_repo(args, snapshot_download, torrent, ui):
    try:
        path = snapshot_download(args.repo_id, revision=args.revision, local_dir=args.local_dir)
    except Exception as e:  # not an OSError-only path: huggingface_hub raises httpx2 errors
        sys.exit(f"error: {e}")
    _save_torrent(torrent, args.save_torrent, args.repo_id, args.accept_terms)
    ui.download_summary()
    print(path)
    ui.star_hint()


def _download_from_hub(args, torrent, ui):
    from huggingface_hub import hf_hub_download, snapshot_download
    from huggingface_hub.errors import RemoteEntryNotFoundError

    if args.hf_first:
        os.environ["PF_HF_FIRST"] = "1"
    if args.accept_terms:
        os.environ["PF_ACCEPT_TERMS"] = args.accept_terms
    if args.files:
        return _download_files(args, hf_hub_download, RemoteEntryNotFoundError, torrent, ui)
    return _download_repo(args, snapshot_download, torrent, ui)


def run(args):
    from pirateface import config, magnet, ui
    from pirateface._internal.regex import REPO_STRICT
    from pirateface.client import torrent
    from pirateface.client.files import Unavailable

    _swarm_settings(config, args)  # before either branch: the session is created on first use, either way
    if args.upload_rate is None and config.SWARM_UPLOAD_RATE_ERROR:
        sys.exit(f"error: {config.SWARM_UPLOAD_RATE_ERROR}")
    if config.SWARM_NO_UPLOAD and config.SWARM_UPLOAD_RATE:
        sys.exit(
            "error: no-upload can't be combined with a max upload rate "
            "(drop --no-upload/PF_NO_UPLOAD or --max-upload-rate/PF_MAX_UPLOAD_RATE)"
        )
    target = magnet.target_magnet(args.repo_id)
    if not target:
        if not REPO_STRICT.fullmatch(args.repo_id or ""):
            sys.exit(f"error: {magnet.NOT_A_TARGET.format(target=args.repo_id)}")
        return _download_from_hub(args, torrent, ui)
    return _download_magnet(args, magnet, ui, target, Unavailable)

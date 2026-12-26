from pirateface.cli.arguments import _hashing_threads, _nonempty


def register(sub):
    u = sub.add_parser(
        "submit",
        help="package a folder and submit the listing",
        description="Builds the hybrid torrent, hashes the files, checks them against Hugging Face, adds the torrent "
        "to your torrent client, then submits it. Files are only read, never changed or uploaded.",
    )
    u.add_argument("folder", nargs="?", type=_nonempty, help="the model's files")
    u.add_argument("--repo", help="Hugging Face id, author/model")
    u.add_argument("--revision", type=_nonempty, help="commit the files came from (default: looked up on Hugging Face)")
    u.add_argument(
        "--hashing-threads",
        type=_hashing_threads,
        default=None,
        metavar="N",
        help="hash up to N files at once while building the torrent (1 to 256; default: 1, or PF_HASHING_THREADS; "
        "1 reads a disk in order)",
    )
    u.add_argument(
        "--include-key-files",
        action="store_true",
        help="also pack files whose names suggest private keys or passwords, such as id_ed25519 or .p12",
    )
    u.add_argument("--name", type=_nonempty, help="direct listings: torrent name (default: the folder's name)")
    u.add_argument("--out", type=_nonempty, help="where the .torrent and file links go (default: ./pirateface-NAME)")
    u.add_argument("--direct", action="store_true", help="your own model, not on Hugging Face: no Hugging Face check")
    u.add_argument("--license", help="license id from pirateface.co/api/licenses (direct listings, or none on HF)")
    u.add_argument("--web-seed", help="direct listings: https base URL serving BASE/NAME/PATH (BEP 19)")
    u.add_argument(
        "--dry-run",
        action="store_true",
        help="build and print everything; writes the output folder, but adds nothing to your torrent client or submits nothing",
    )
    u.add_argument("-y", "--yes", action="store_true", help="skip every prompt; only on the user's explicit OK")


def run(args):
    from pirateface.seed import command

    return command.run(args)

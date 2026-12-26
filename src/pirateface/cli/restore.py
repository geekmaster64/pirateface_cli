from pirateface.cli.arguments import _nonempty


def register(sub):
    r = sub.add_parser(
        "restore",
        help="put a missing .torrent back on a listing",
        description="Uploads one or more .torrent files (or a torrent client folder) to restore missing metadata on Pirate Face. Before anything is sent, the count and names are shown and a prompt asks for confirmation; -y skips it.",
    )
    r.add_argument(
        "paths",
        nargs="+",
        type=_nonempty,
        help=".torrent file(s) or folder(s) (e.g. qBittorrent BT_backup or Transmission torrents/)",
    )
    r.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")


def run(args):
    from pirateface import restore

    return restore.run(args)

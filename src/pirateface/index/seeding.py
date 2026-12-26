"""Keep magnet index seeders on the newest weekly build. Each build is a new torrent (new infohash), but it holds
every earlier shard byte for byte, so the newest build added over an older build's folder only downloads the new
shards. The older builds stay in the client and keep seeding."""

from pirateface.client import api
from pirateface.client.files import Unsafe, files_in
from pirateface.config import API
from pirateface.index import FILE, INDEX_REPO, NAME, is_build
from pirateface.seed import clients, package


def add_newest(mine):
    """Add the newest build, announcing to mine too, next to the builds in each client that seeds one.
    Safe to re-run: a client that already has it is left alone."""
    data = _download_newest()
    if not data:
        print(f"    Magnet index: could not get the newest build from {API}; trying again next run.")
        return
    checked = _checked_build(data, mine)
    if checked is None:
        return
    for client in clients.running():
        _add_to_client(client, *checked)


def _download_newest():
    """The newest build's .torrent, or None when the site has none to give this time."""
    try:
        return api.torrent_file(INDEX_REPO)
    except api.Unreachable:  # the site is down: nothing to add this time
        return None
    except api.LicenseRequired:  # a gate, not an outage: nothing to add this time
        return None


def _checked_build(data, mine):
    """(.torrent announcing to mine too, v1 infohash, v2 infohash), or None after saying which check failed."""
    try:
        entries = files_in(data)
        orig_name, orig_v1, orig_v2, _ = package.info(data)
        tracked = package.with_trackers(data, [*api.TRACKERS, mine])
        name, v1, v2, _ = package.info(tracked)
    except (Unsafe, RuntimeError, KeyError, TypeError, ValueError, AttributeError):
        print("    Magnet index: newest build failed safety checks; skipping.")
        return None
    if (name, v1, v2) != (orig_name, orig_v1, orig_v2):
        print("    Magnet index: newest build failed safety checks; skipping.")
        return None
    if name != NAME or not entries or not all(FILE.fullmatch(p) for p, _, _ in entries):
        print("    Magnet index: newest build has unexpected files; skipping.")
        return None
    return tracked, v1, v2


def _add_to_client(client, data, v1, v2):
    """Add the build over the first older build's folder; a client that seeds no build is left alone."""
    folders = [folder for folder, urls, paths in client.torrents_named(NAME) if is_build(urls, paths)]
    if not folders:
        return
    if client.has(v1):
        print(f"    {client.name}: already seeds the newest magnet index build.")
        return
    client.add(data, folders[0])
    if isinstance(client, clients.V2_CLIENTS) and v2:
        client.force_start(v2)  # a full queue would leave it waiting and never fetch the new shards
    print(f"    {client.name}: added the newest magnet index build in {folders[0]}. It finds the shards you have.")

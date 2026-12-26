"""Torrent-file and metainfo handling: add-torrent params, .torrent caching and listing check.

Split from torrent.py.
"""

import libtorrent as lt

from pirateface._internal.atomic import write_bytes
from pirateface.client import api
from pirateface.client.files import Unsafe, files_in
from pirateface.client.torrent import staging
from pirateface.client.torrent.session import _get_session
from pirateface.client.torrent.state import CACHE_DIR, _remember


def _torrent_params(repo_id, magnet, resume, cache_list=True, accept_terms=None):
    """(params, saved): add_torrent params with the cached file list and any resume data folded in, and
    the .torrent path the file list is cached to (a magnet alone needs a live peer to get it).

    cache_list is False when the caller supplied the magnet: the site it would ask is exactly what may be
    unreachable on that path, and the magnet is authoritative. accept_terms is sent on the .torrent
    fetch when the site gates it on terms acceptance.
    """
    atp = lt.parse_magnet_uri(magnet)
    infohash = str(atp.info_hashes.v1) if atp.info_hashes.has_v1() else str(atp.info_hashes.v2)
    atp.save_path = str(staging.stage_dir(CACHE_DIR) / infohash)
    atp.flags |= lt.torrent_flags.default_dont_download
    saved = CACHE_DIR / "torrents" / f"{atp.info_hashes.v1}.torrent"
    if not saved.exists() and cache_list:
        _save_torrent_file(repo_id, saved, str(atp.info_hashes.v1), accept_terms=accept_terms)
    if saved.exists():
        try:
            atp.ti = lt.torrent_info(str(saved))
        except RuntimeError:
            # A cache file a crash or a failed write left behind is never the copy this build names:
            # drop it and let the file list come from a peer, as if there were no cache.
            saved.unlink(missing_ok=True)
    if resume:
        ra = lt.read_resume_data(resume)
        atp.have_pieces = ra.have_pieces
        atp.verified_pieces = ra.verified_pieces
        atp.unfinished_pieces = ra.unfinished_pieces
    return atp, saved


def _check_listing(repo_id, h, saved):
    """Refuse a listing this client won't write, before the handle is remembered or its .torrent cached.

    libtorrent writes the torrent's own paths under save_path, so this is the one place the download can be
    stopped: every file is still skipped (default_dont_download), so nothing has been prioritised or created."""
    info = lt.bdecode(h.torrent_file().info_section())
    try:
        files_in(info)  # the decoded info dict: no re-encode, and the result is only used to refuse
    except Unsafe as e:
        _get_session().remove_torrent(h)
        saved.unlink(missing_ok=True)  # the .torrent we cached from the site, kept for nothing
        _remember(repo_id, e)  # the reason, not None: every later file of this repo says the same
        raise


def _cache_file_list(saved, h):
    """Save the file list a peer sent, so a magnet alone needs a live peer only the first time."""
    if not saved.exists():
        write_bytes(saved, lt.bencode({"info": lt.bdecode(h.torrent_file().info_section())}))


def _save_torrent_file(repo_id, saved, infohash, accept_terms=None):
    try:
        data = api.torrent_file(repo_id, accept_terms=accept_terms)
    except api.Unreachable:
        return  # the magnet still works; file list can come from peers
    except api.LicenseRequired:
        return  # a gated .torrent is the magnet's answer again: the file list can come from peers
    if not data:
        return
    try:
        ti = lt.torrent_info(data)
    except RuntimeError:
        # A .torrent the site sent that libtorrent can't parse shouldn't take the repo off the
        # swarm: the magnet still works and the file list can come from peers.
        return
    if str(ti.info_hashes().v1) == infohash:
        write_bytes(saved, data)

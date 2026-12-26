"""Handle lifecycle: magnet lookup, metadata wait, handle reuse/setup and finished-handle revive.

Split from torrent.py.
"""

import threading

import libtorrent as lt

from pirateface import config, ui
from pirateface.client import alerts, api, freshness, rescue
from pirateface.client.files import Unavailable, Unsafe, _relative, real_files
from pirateface.client.torrent.helpers import _wait_until
from pirateface.client.torrent.meta import _cache_file_list, _check_listing, _torrent_params
from pirateface.client.torrent.session import _forget, _get_session, apply_torrent_flags
from pirateface.client.torrent.state import RepoState, _active, _handles, _idle_cv, _lock, _remember
from pirateface.client.torrent.stats import _show_status


def _lookup_magnet(repo_id, accept_terms=None):
    """The repo's magnet, or None to fall back on Hugging Face. NO_SWARM is remembered so the site is
    asked once per process; an unreachable site raises instead, so it is retried next time."""
    try:
        answer = api.lookup(repo_id, accept_terms=accept_terms)
    except api.Unreachable as e:
        raise Unavailable("Pirate Face unreachable") from e
    if answer.license_required:
        raise Unavailable(
            api.license_message(
                answer.license_status, answer.error, repo_id, accept_terms, answer.terms_url, api_base=config.API
            )
        )
    magnet = answer.entry.get("magnet") if answer.found else None
    if not magnet:
        ui.not_on_pirateface(repo_id, answer.not_listed and rescue.request_rescue(repo_id))
        _remember(repo_id, RepoState.NO_SWARM)
    return magnet


def _wait_for_metadata(repo_id, h):
    """Block until the torrent has its file list, or forget the repo and time out."""

    def _timeout():
        _get_session().remove_torrent(h)
        _remember(repo_id, RepoState.NO_SWARM)
        raise TimeoutError("no peer sent the file list in time")

    _wait_until(lambda: h.status().has_metadata, config.METADATA_TIMEOUT, _timeout, sleep=0.2)


def _handle(repo_id, resume=None, magnet=None, where=None, accept_terms=None):
    """The repo's handle, adding the torrent the first time. Callers hold the repo's _setup_lock, so only the
    shared dicts need _lock: the site lookup and the metadata wait run without it, so one repo waiting for its
    file list doesn't hold up every other repo's downloads and status lines.

    `magnet` joins that swarm instead of asking the site which one belongs to the repo: that is the
    cached-index path, where the site is what cannot be reached. One repo id is not one swarm -- revisions
    and quants are separate torrents -- so a handle already open is reused only if it is that swarm.
    `where` is the provenance appended to the swarm line -- "the cached index" when the file list came
    from the cache instead of the site.
    """
    from_index = magnet is not None
    with _lock:
        state = _handles.get(repo_id)
    match state:
        case Unsafe() as refused:
            raise Unavailable(str(refused))  # a listing this client refused: same answer for every file
        case RepoState.NO_SWARM if magnet is None:
            raise Unavailable()  # an answer about the API, not the index: a magnet still joins its swarm
        case lt.torrent_handle() as h:
            if magnet is None or str(h.info_hashes().v1) == str(lt.parse_magnet_uri(magnet).info_hashes.v1):
                return h
            raise Unavailable("a different torrent for this repo is already open")
    if magnet is None:
        magnet = _lookup_magnet(repo_id, accept_terms)
        if magnet is None:
            raise Unavailable()
    atp, saved = _torrent_params(repo_id, magnet, resume, cache_list=not from_index, accept_terms=accept_terms)
    h = _get_session().add_torrent(apply_torrent_flags(atp))
    _wait_for_metadata(repo_id, h)
    _check_listing(repo_id, h, saved)
    _cache_file_list(saved, h)
    _choose_by_piece(h)
    _remember(repo_id, h)
    threading.Thread(target=_show_status, args=(repo_id, h), daemon=True).start()
    fs = h.torrent_file().files()
    real = real_files(fs)
    if where is None:
        where = "the cached index" if from_index else "Pirate Face"
    ui.banner(repo_id, len(real), sum(fs.file_size(i) for i in real), where)
    if not from_index:  # on the cached-index path the site is what cannot be reached
        _warn_if_stale(repo_id, h, accept_terms)
    return h


def _warn_if_stale(repo_id, h, accept_terms):
    """Start the stale-torrent check and return without waiting for the site: a warning must not hold up the
    download, or the _setup_lock the caller holds. What it needs from the handle is read here, first: by the time
    the site answers, the handle may have been re-added or removed."""
    answer = api.lookup_soft(repo_id, accept_terms=accept_terms)  # already asked for the magnet: no new request
    if not (answer and answer.found):
        return
    ti = h.torrent_file()
    fs = ti.files()
    files = {_relative(ti, i): fs.file_size(i) for i in real_files(fs)}
    freshness.warn_in_background(repo_id, files, str(h.info_hashes().v1), answer.entry)


def _choose_by_piece(h):
    """Turn every file on, then choose what to download per piece. A file at priority 0 has its share of a
    piece parked in libtorrent's part file, and switching that file on while the piece is half-downloaded
    fails with "file too short" and stops the torrent. Nothing is downloaded yet, so this switch is safe."""
    h.prioritize_files([4] * h.torrent_file().num_files())

    # Applied all at once by a disk job, which then resets piece priorities; pad files stay at 0.
    def _timeout():
        raise TimeoutError("libtorrent didn't apply the file priorities")

    _wait_until(lambda: 4 in h.get_file_priorities(), config.METADATA_TIMEOUT, _timeout, sleep=0.05)
    h.prioritize_pieces([0] * h.torrent_file().num_pieces())


def _revive_if_finished(repo_id, h, magnet, accept_terms=None):
    """Re-add a finished handle (with resume data, so nothing is re-hashed), only while no other fetch
    is using it; otherwise return h as-is. A "finished" torrent drops its web seed, so the next file
    never gets bytes."""
    # Wait for other fetches to drain their last file -- each fetch decrements _active in a finally, so
    # this drains; the wait can take as long as its flush plus any wait behind the global flush lock.
    with _idle_cv:
        while _active.get(repo_id) and h.status().state == lt.torrent_status.finished:
            _idle_cv.wait(5)
    if h.status().state != lt.torrent_status.finished:  # still: no other fetch revived it meanwhile
        return h
    resume = alerts.resume_data(h)
    _forget(repo_id, h)
    return _handle(repo_id, resume, magnet=magnet, accept_terms=accept_terms)

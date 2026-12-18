"""Downloading a plan's files: the download path's selective-file machinery, aimed at the Smart Seeding
directory. Each model's torrent is added to the shared libtorrent session with the session's save path
pointed at the Smart Seeding directory, only the plan's selected files are prioritised, and the handle stays
open so the session seeds what was downloaded."""

import contextlib
import re

import libtorrent as lt

from pirateface import config, ui
from pirateface._internal.key import KEY_FILE, read_key
from pirateface.client import alerts, api
from pirateface.client.files import Unsafe, _file_index, files_in
from pirateface.client.torrent.helpers import _pieces_for, _wait_until
from pirateface.client.torrent.session import _get_session
from pirateface.fleet import store
from pirateface.magnet import _CHECKING, _wait_download
from pirateface.seed.user import SEEDING_TRACKER

_V1 = re.compile(r"[0-9a-f]{40}")
_V2 = re.compile(r"[0-9a-f]{64}")

# A trickle (a few KB/s on a multi-GB file) must not block the sequential plan loop for days.
# Once a fetch has run for MIN_RATE_WINDOW, an average sustained rate below MIN_RATE_BPS counts as a stall;
# the deadline is generous and exists so a stuck swarm cannot hold the loop indefinitely.
MIN_RATE_WINDOW = 5 * 60
MIN_RATE_BPS = 20 * 1024
DEADLINE_SECONDS = 12 * 3600


class FetchError(Exception):
    """One model's files could not be fetched this cycle: a bad infohash, no peer sent the file list in
    time, a torrent errored, or the swarm stalled. Nothing held is deleted; the plan is asked again."""


def _magnet(infohash):
    if _V1.fullmatch(infohash):
        return f"magnet:?xt=urn:btih:{infohash}"
    if _V2.fullmatch(infohash):
        return f"magnet:?xt=urn:btmh:1220{infohash}"
    raise FetchError(f"{infohash} is not a v1 (40-hex) or v2 (64-hex) infohash")


# Resolved once per process. None means there is no account tracker to add (no key, or the site and the
# saved copy both came up empty). The URL is a credential: it is never printed.
_account_tracker_checked = False
_account_tracker_url = None


def _saved_tracker_path():
    return KEY_FILE.parent / "seeding-tracker"


def _read_saved_tracker():
    """The account tracker saved from the last answer, or None. A site outage at startup must not drop it."""
    try:
        url = _saved_tracker_path().read_text().strip()
    except OSError:
        return None
    return url if SEEDING_TRACKER.fullmatch(url) else None


def _save_tracker(url):
    """Remember the account tracker beside the key, owner-only. The next start can announce it if the site is down."""
    path = _saved_tracker_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            path.parent.chmod(0o700)
        path.touch(mode=0o600)
        path.write_text(url + "\n")
        with contextlib.suppress(OSError):
            path.chmod(0o600)
    except OSError:
        pass


def _fetch_account_tracker():
    """The :6970 URL /api/trackers returns for this key, or None when the site gave only the public pair."""
    key = read_key()
    if not key:
        return None
    try:
        urls = api.trackers(key) or []
    except Exception:
        return None
    for url in reversed(list(urls)):
        if SEEDING_TRACKER.fullmatch(url):
            return url
    return None


def _account_tracker():
    """This process's account seeding tracker, looked up once. No key means None and nothing is said:
    seeding without an account is allowed. A key whose tracker cannot be found is said once, because
    announces on the public trackers alone earn no seeding points."""
    global _account_tracker_checked, _account_tracker_url
    if _account_tracker_checked:
        return _account_tracker_url
    _account_tracker_checked = True
    if not read_key():
        return None
    fresh = _fetch_account_tracker()
    if fresh:
        _save_tracker(fresh)
        _account_tracker_url = fresh
        print("[pirateface] smart-seed: account seeding tracker will be announced", flush=True)
        return fresh
    saved = _read_saved_tracker()
    if saved:
        _account_tracker_url = saved
        print(
            "[pirateface] smart-seed: Pirate Face did not return an account seeding tracker; announcing the saved one",
            flush=True,
        )
        return saved
    print(
        "[pirateface] smart-seed: Pirate Face did not return an account seeding tracker; "
        "announces stay on the public trackers and this run earns no seeding points",
        flush=True,
    )
    return None


def _attach_account_tracker(atp):
    """Add this account's :6970 tracker on its own tier.

    Seeding points are counted from announces on that tracker. libtorrent merges atp.trackers with the
    trackers already in the .torrent and, when they share a tier, announces only the first that answers.
    The account URL then never hears from the node. Its own tier, with the session announcing every tier,
    is what makes the announce happen. Trackers sit outside the info dict, so the infohash does not change.
    """
    extra = _account_tracker()
    trackers = [str(url) for url in atp.trackers]
    if extra and extra not in trackers:
        trackers.append(extra)
    atp.trackers = trackers
    # Only when the account tracker is there. Splitting the public pair into tiers without it would make
    # libtorrent skip the second public tracker on a session that does not announce every tier.
    if extra:
        atp.tracker_tiers = list(range(len(trackers)))


def _torrent_params(model):
    """Add-torrent params for one plan model: the site's public trackers, the account seeding tracker when
    a key is saved, plus the site's .torrent when it is listed there so the commit-pinned web seed and file
    list are known without waiting on a peer."""
    atp = lt.parse_magnet_uri(_magnet(model.infohash))
    atp.trackers = list(api.TRACKERS)
    # The plan names the exact torrent by infohash, while the repo's current .torrent may be a newer revision.
    # Ask for the planned torrent first, so its web seeds stay attached; only if the site has no copy of it,
    # fall back to the repo's listed .torrent.
    data = api.download(f"/api/torrents/{model.infohash}.torrent")
    if not data:
        try:
            data = api.torrent_file(model.repo_id)
        except api.Unreachable:
            data = None
        except api.LicenseRequired:
            data = None  # a gate the site may lift later; the magnet still works without the pinned file list
    if data:
        with contextlib.suppress(RuntimeError):
            ti = lt.torrent_info(data)
            hashes = ti.info_hashes()
            if str(hashes.v1) == model.infohash or (hashes.has_v2() and str(hashes.v2) == model.infohash):
                atp.ti = ti
    _attach_account_tracker(atp)
    return atp


def _partial_size(path, verified_bytes):
    """The size to record for a file a stalled fetch left behind, deleting it when it holds nothing.

    libtorrent creates a file at its full length, sparse, as soon as its priority is raised. A fetch that
    stalls before any data arrives leaves such a file: kept, it would hold its full length of the budget, be
    reported to no one, and get a full merkle tree whenever its torrent is checked. It is deleted only when
    libtorrent verified none of it and it has no blocks on disk."""
    try:
        size = store.allocated_bytes(path)
    except OSError:
        return 0
    if size == 0 and verified_bytes == 0:
        with contextlib.suppress(OSError):
            path.unlink()
    return size


def fetch_model(model, files, fleet_dir, handles):
    """Download the model's selected files into the Smart Seeding directory; the shared session seeds them from
    there. `handles` maps infohash to the open handle, so several models on one swarm share it. Returns
    (the torrent's folder name under the Smart Seeding directory, the files placed). Raises FetchError when this
    cycle cannot get every byte; files already on disk from an earlier attempt are re-checked by
    libtorrent, not rewritten, and a mid-download failure carries the files that did arrive."""
    h = handles.get(model.infohash)
    created = h is None
    if created:
        atp = _torrent_params(model)
        atp.save_path = str(store.torrent_dir(fleet_dir, model.infohash))
        atp.flags |= lt.torrent_flags.default_dont_download
        h = _get_session().add_torrent(atp)
        handles[model.infohash] = h
    if created or not h.status().has_metadata:

        def _no_metadata():
            if created:
                _get_session().remove_torrent(h)
                handles.pop(model.infohash, None)
            raise FetchError(f"{model.repo_id}: no peer sent the file list in time")

        _wait_until(lambda: h.status().has_metadata, config.METADATA_TIMEOUT, _no_metadata, sleep=0.2)
    ti = h.torrent_file()
    try:
        files_in(lt.bdecode(ti.info_section()))  # the refusal every download path shares
    except Unsafe as e:
        _get_session().remove_torrent(h)
        handles.pop(model.infohash, None)
        raise FetchError(f"{model.repo_id}: {e}") from e
    pairs = []
    for file in files:
        i = _file_index(ti, file.path)
        if i is None:
            print(f"[pirateface] smart-seed: {model.repo_id} has no file {file.path} in its torrent; skipped")
            continue
        pairs.append((file, i))
    if not pairs:
        raise FetchError(f"{model.repo_id}: none of the plan's files are in its torrent")
    indices = [i for _, i in pairs]
    wanted = [0] * ti.num_files()
    for i in indices:
        wanted[i] = 4
    h.prioritize_files(wanted)
    h.prioritize_pieces(_pieces_for(ti, indices))
    total = sum(ti.files().file_size(i) for i in indices)
    ui.banner(model.repo_id, len(indices), total, "the Smart Seeding plan")
    try:
        _wait_download(
            h,
            ti,
            indices,
            total,
            min_rate_bps=MIN_RATE_BPS,
            min_rate_window=MIN_RATE_WINDOW,
            deadline_seconds=DEADLINE_SECONDS,
        )
    except (RuntimeError, TimeoutError) as e:
        # A stall or an error mid-download: whatever is already whole stays on disk and is recorded, so
        # the next attempt re-checks it instead of starting over. Unprioritize the rest first: a stalled
        # handle left at priority 4 keeps requesting and buffering partial pieces in anonymous RAM across
        # plan rotations.
        with contextlib.suppress(Exception):
            h.prioritize_files([0] * ti.num_files())
            h.prioritize_pieces([0] * ti.num_pieces())
        progress = h.file_progress(lt.torrent_handle.piece_granularity)
        fs = ti.files()
        placed = tuple(file for file, i in pairs if progress[i] >= fs.file_size(i))
        placed_paths = {file.path for file in placed}
        partials = []
        # A file still being checked has unknown bytes, not partial ones: record nothing for it this cycle.
        checking = h.status().state in _CHECKING
        for file, i in [] if checking else pairs:
            if file.path in placed_paths:
                continue
            partial_file = store.torrent_dir(fleet_dir, model.infohash) / ti.name() / file.path
            size = _partial_size(partial_file, progress[i])
            if size > 0:
                partials.append((file, size))
        error = FetchError(f"{model.repo_id}: {e}; {len(placed)} of {len(pairs)} files are on disk")
        error.torrent_name = ti.name()
        error.placed = placed
        error.partials = tuple(partials)
        raise error from e
    alerts.flush_to_disk(h)
    return ti.name(), tuple(file for file, _ in pairs)

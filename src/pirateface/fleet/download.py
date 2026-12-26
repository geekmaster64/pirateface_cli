"""Downloading a plan's files: the download path's selective-file machinery, aimed at the Smart Seeding
directory. Each model's torrent is added to the shared libtorrent session with the session's save path
pointed at the Smart Seeding directory, only the plan's selected files are prioritised, and the handle stays
open so the session seeds what was downloaded."""

import contextlib
import re
import threading
import time
from concurrent.futures import Future

import libtorrent as lt

from pirateface import config, ui
from pirateface.client import alerts, api
from pirateface.client.files import Unsafe, _file_index, files_in
from pirateface.client.torrent.helpers import _pieces_for
from pirateface.config import MIN_RATE_BPS
from pirateface.fleet import hash_trees, resume, store
from pirateface.magnet import _CHECKING, watch_download

_V1 = re.compile(r"[0-9a-f]{40}")
_V2 = re.compile(r"[0-9a-f]{64}")

# A trickle (a few KB/s on a multi-GB file) must not hold one of the plan's few downloads for days.
# Once a fetch has run for MIN_RATE_WINDOW, an average sustained rate below MIN_RATE_BPS counts as a stall;
# models that download at the same time share that rate, so a slow connection does not fail them all. The deadline
# is generous and exists so a stuck swarm cannot hold its place indefinitely.
MIN_RATE_WINDOW = 5 * 60
DEADLINE_SECONDS = 12 * 3600
WAITS = "waits"  # what a fetch yields while another torrent learns its hashes: it does nothing and needs no place


class FetchError(Exception):
    """One model's files could not be fetched this cycle: a bad infohash, no peer sent the file list in
    time, a torrent errored, or the swarm stalled. Nothing held is deleted; the plan is asked again.
    `rejected` is set when libtorrent refused the torrent: the same bytes fail again, so this run skips it."""


class Unusable(Exception):
    """The torrent client cannot run Smart Seeding: not reachable, refused the login, too old, or not sharing the
    Smart Seeding directory. pf stops with this message: asking again would not help."""


def _magnet(infohash):
    if _V1.fullmatch(infohash):
        return f"magnet:?xt=urn:btih:{infohash}"
    if _V2.fullmatch(infohash):
        return f"magnet:?xt=urn:btmh:1220{infohash}"
    raise FetchError(f"{infohash} is not a v1 (40-hex) or v2 (64-hex) infohash")


def torrent_bytes(model, saved=None):
    """The .torrent for one plan model, or None. It can be another revision's: the caller checks the infohash.
    saved: the .torrent kept for a model built here, used first: the site may have no copy of it, and the repo's
    listed .torrent may be another revision."""
    # The plan names the exact torrent by infohash, while the repo's current .torrent may be a newer revision.
    # Ask for the planned torrent first, so its web seeds stay attached; only if the site has no copy of it,
    # fall back to the repo's listed .torrent.
    if saved is not None:
        with contextlib.suppress(OSError, RuntimeError):
            local = saved.read_bytes()
            lt.torrent_info(local)  # a damaged file raises here, and the site is asked instead
            return local
    if data := api.download(f"/api/torrents/{model.infohash}.torrent"):
        return data
    try:
        return api.torrent_file(model.repo_id)
    except api.Unreachable:
        return None
    except api.LicenseRequired:
        return None  # a gate the site may lift later; the magnet still works without the pinned file list


def _torrent_params(model, saved=None):
    """Add-torrent params for one plan model: the site's public trackers, plus the site's .torrent when
    it is listed there so the commit-pinned web seed and file list are known without waiting on a peer."""
    atp = lt.parse_magnet_uri(_magnet(model.infohash))
    atp.trackers = list(api.TRACKERS)
    data = torrent_bytes(model, saved)
    if data:
        with contextlib.suppress(RuntimeError):
            ti = lt.torrent_info(hash_trees.with_layers(data, model.infohash))
            hashes = ti.info_hashes()
            if str(hashes.v1) == model.infohash or (hashes.has_v2() and str(hashes.v2) == model.infohash):
                atp.ti = ti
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


def _in_background(call, *args):
    """What call(*args) returns, from a thread of its own: a slow answer must not hold up the other downloads."""
    answer = Future()

    def run():
        try:
            answer.set_result(call(*args))
        except Exception as e:
            answer.set_exception(e)

    thread = threading.Thread(target=run, daemon=True)  # daemon: a stop does not wait for it
    thread.start()
    thread.join(0.05)  # most answers are there at once
    while not answer.done():
        yield False
    return answer.result()


def _open_handle(model, fleet_dir, handles):
    """The open handle for this model, adding its torrent when none is held, and whether this call added it. Torrents
    whose hashes must come from peers take turns: learning those of several at once takes several times the memory."""
    held = handles.get(model.infohash)
    if held is None:
        atp = yield from _in_background(_torrent_params, model)
        learns = hash_trees.must_learn(atp)
    else:
        learns = not held.complete
    waited = False
    while learns and any(other is not held and other.learning() for other in handles.copy().values()):
        waited = True
        yield WAITS
    if held is None:
        atp.save_path = str(store.torrent_dir(fleet_dir, model.infohash))
        atp.flags |= lt.torrent_flags.default_dont_download
        if atp.ti is not None:
            resume.expect(fleet_dir, model.infohash, atp.ti)
        else:  # its files are checked once a peer sends the file list, without a record of them from before
            resume.forget(fleet_dir, model.infohash)
        handles[model.infohash] = hash_trees.add(atp)
    h = handles[model.infohash]
    if learns:
        h.take_turn()
    if held is not None and waited:
        yield from _in_background(hash_trees.look_for_peers, h)
    return h, held is None


def _wait_for_metadata(model, h, created, handles):
    """Wait for the file list, one look per step; a timeout removes the torrent only when this call added it."""
    deadline = time.monotonic() + config.METADATA_TIMEOUT
    while not h.status().has_metadata:
        if time.monotonic() > deadline:
            if created:
                hash_trees.remove(h)
                handles.pop(model.infohash, None)
            raise FetchError(f"{model.repo_id}: no peer sent the file list in time")
        yield False


def _refuse_unsafe(model, h, ti, handles):
    """Refuse a torrent with unsafe files; the refusal always removes the torrent and its handle."""
    try:
        files_in(lt.bdecode(ti.info_section()))  # the refusal every download path shares
    except Unsafe as e:
        hash_trees.remove(h)
        handles.pop(model.infohash, None)
        raise FetchError(f"{model.repo_id}: {e}") from e


def _match_plan_files(model, files, find):
    """Pair each plan file with find(its path), its place in the torrent, skipping files the torrent does not name."""
    pairs = []
    for file in files:
        found = find(file.path)
        if found is None:
            missing = ui.printable(f"{model.repo_id} has no file {file.path}")
            ui.say(f"[pirateface] smart-seed: {missing} in its torrent; skipped")
            continue
        pairs.append((file, found))
    if not pairs:
        raise FetchError(f"{model.repo_id}: none of the plan's files are in its torrent")
    return pairs


def _prioritise(model, h, ti, pairs):
    """Prioritise the plan's files and pieces, and return their indices and total size."""
    indices = [i for _, i in pairs]
    wanted = [0] * ti.num_files()
    for i in indices:
        wanted[i] = 4
    h.prioritize_files(wanted)
    h.prioritize_pieces(_pieces_for(ti, indices))
    total = sum(ti.files().file_size(i) for i in indices)
    ui.smart_seed_banner(model.repo_id, [file.path for file, _ in pairs], total)
    return indices, total


def _stop_wanting(h, ti):
    """A handle left at priority 4 keeps requesting and buffering partial pieces in anonymous RAM across plan
    rotations."""
    with contextlib.suppress(Exception):
        h.prioritize_files([0] * ti.num_files())
        h.prioritize_pieces([0] * ti.num_pieces())


# libtorrent errors that reject the torrent itself: trying the same .torrent again fails the same way.
# Storage, filesystem and network errors are absent: a later pass may get past a full disk, a permission
# problem or a dropped connection.
_RETRIABLE_ERROR_FRAGMENTS = (
    "no space left",
    "disk full",
    "disk quota",
    "quota exceeded",
    "permission denied",
    "operation not permitted",
    "read-only file system",
    "input/output error",
    "i/o error",
    "too many open files",
    "file name too long",
    "stale file handle",
    "remote i/o error",
    "no such file or directory",
    "cannot allocate memory",
    "out of memory",
    "out of resources",
    "timed out",
    "timeout",
    "connection refused",
    "connection reset",
    "network is unreachable",
    "host is down",
    "no route to host",
)
_PERMANENT_REJECTION_FRAGMENTS = (
    "hashes do not describe the same data",
    "file metadata does not match",
    "info-hash",
    "hash",
    "bencode",
    "metadata",
    "torrent file",
    "meta version",
    "file tree",
    "piece layer",
    "root hash",
    "pad attribute",
    "piece hashes",
    "'info' section",
    "'info' entry",
    "'piece length'",
    "'name' of torrent",
    "invalid length of torrent",
    "collides with file",
    "duplicate filenames",
    "invalid file format",
    "corrupt",
    "parse",
)
# libtorrent error categories that describe the host, not the torrent: retrying them can succeed.
_RETRIABLE_ERROR_CATEGORIES = {"system", "generic", "http", "upnp", "i2p error", "socks"}


def _is_permanent_rejection(cause):
    """Whether libtorrent refused the torrent itself, so the same bytes fail again until the .torrent changes.
    Filesystem, storage and network errors stay retriable: the next pass may get past them."""
    errc = getattr(cause, "errc", None)
    if errc is not None:
        try:
            if errc.category().name() in _RETRIABLE_ERROR_CATEGORIES:
                return False
        except (AttributeError, TypeError):
            pass
    text = str(cause).strip()
    if not text.lower().startswith("torrent error:"):
        return False
    detail = text.removeprefix("torrent error:").strip().lower()
    if any(fragment in detail for fragment in _RETRIABLE_ERROR_FRAGMENTS):
        return False
    return any(fragment in detail for fragment in _PERMANENT_REJECTION_FRAGMENTS)


def _stall_error(model, fleet_dir, h, ti, pairs, cause):
    """Build the FetchError for a stalled fetch, recording the files already whole and the partials on disk."""
    _stop_wanting(h, ti)
    progress = h.file_progress(lt.torrent_handle.piece_granularity)
    sizes = ti.files()
    folder = store.torrent_dir(fleet_dir, model.infohash) / ti.name()
    states = [(file, progress[i], progress[i] >= sizes.file_size(i)) for file, i in pairs]
    error = _incomplete(f"{model.repo_id}: {cause}", folder, states, h.status().state in _CHECKING)
    # A stall is a timeout and can clear; a permanent torrent rejection cannot until the .torrent changes.
    error.rejected = _is_permanent_rejection(cause)
    return error


def _arrived(h, indices):
    """Those of these files that libtorrent has bytes of; all of them when it does not say."""
    try:
        progress = h.file_progress(lt.torrent_handle.piece_granularity)
    except Exception:  # a handle mid-removal
        return indices
    return [i for i in indices if progress[i]]


def _incomplete(cause, folder, states, checking):
    """The FetchError for a fetch that ended early, with the files already whole and the partials on disk.
    states: (plan file, bytes verified, whether it is whole). While its files are still being checked their bytes are
    unknown, not partial: no partial is recorded this cycle."""
    placed = tuple(file for file, _, whole in states if whole)
    partials = []
    for file, verified, whole in [] if checking else states:
        if not whole and (size := _partial_size(folder / file.path, verified)) > 0:
            partials.append((file, size))
    error = FetchError(f"{cause}; {len(placed)} of {len(states)} files are on disk")
    error.torrent_name = folder.name
    error.placed = placed
    error.partials = tuple(partials)
    error.rejected = False
    return error


def fetch_model(model, files, fleet_dir, handles, sharing, started=lambda name, files: None):
    """Download the model's selected files into the Smart Seeding directory; the shared session seeds them from
    there. A generator, so the caller can run several at once: whenever it has to wait it yields whether the download is
    slow, or WAITS, and it never blocks for long. sharing() is how many run now. `handles` maps infohash to the open
    handle, so several models on one swarm share it. Returns (the torrent's folder name under the Smart Seeding
    directory, the files placed). Raises FetchError when this cycle cannot get every byte; files already on disk from an
    earlier attempt are re-checked by libtorrent, not rewritten, and a mid-download failure carries the files that did
    arrive. started(folder name, files) is called before any of their bytes are written."""
    h, created = yield from _open_handle(model, fleet_dir, handles)
    try:
        return (yield from _fetch_files(model, files, fleet_dir, handles, h, created, sharing, started))
    finally:
        h.turn = None  # its peers leave now, so few hashes still come: the next torrent need not wait for them


def _fetch_files(model, files, fleet_dir, handles, h, created, sharing, started):
    """fetch_model, once the torrent is open."""
    yield from _wait_for_metadata(model, h, created, handles)
    ti = h.torrent_file()
    _refuse_unsafe(model, h, ti, handles)
    pairs = _match_plan_files(model, files, lambda path: _file_index(ti, path))
    started(ti.name(), [file for file, _ in pairs])
    indices, total = _prioritise(model, h, ti, pairs)
    whole = False
    try:
        try:
            yield from watch_download(
                h,
                ti,
                indices,
                total,
                min_rate_bps=MIN_RATE_BPS,
                min_rate_window=MIN_RATE_WINDOW,
                deadline_seconds=DEADLINE_SECONDS,
                sharing=sharing,
            )
        except GeneratorExit:  # the caller stops it here
            _stop_wanting(h, ti)
            raise
        except (RuntimeError, TimeoutError) as e:
            # A stall or an error mid-download: whatever is already whole stays on disk and is recorded, so
            # the next attempt re-checks it instead of starting over.
            raise _stall_error(model, fleet_dir, h, ti, pairs, e) from e
        yield from _in_background(alerts.flush_to_disk, h)
        whole = True
    finally:
        got = {"fetched": indices} if whole else {"unsure": _arrived(h, indices)}
        resume.expect_fetched(fleet_dir, model.infohash, ti, **got)
    return ti.name(), tuple(file for file, _ in pairs)

"""Live per-file transfer rates and download progress for the Smart Seeding heartbeat."""

import threading
from types import SimpleNamespace

import libtorrent as lt

from pirateface.client.files import _file_index


def _plan_index(current_plan, queued):
    """Index the files this cycle still has to download by infohash, and the paths the plan names for each infohash.
    The plan's other files may never fit the budget, so they are not downloads."""
    plan_by_hash = {}
    plan_paths = {}
    if current_plan is not None:
        for model in current_plan.models:
            for plan_file in model.files:
                plan_paths.setdefault(model.infohash, set()).add(plan_file.path)
    for job in queued:
        plan_by_hash.setdefault(job.model.infohash, []).extend(job.files)
    return plan_by_hash, plan_paths


def _list_files(infohash, torrent, held_by_hash, plan_by_hash):
    """The held and plan files that exist in the torrent, with their torrent file indexes."""
    held = []
    seen_paths = set()
    for entry in held_by_hash.get(infohash, []):
        if entry.path in seen_paths:
            continue
        seen_paths.add(entry.path)
        index = _file_index(torrent, entry.path)
        if index is not None:
            held.append((entry, index))
    held_paths = {entry.path for entry, _i in held}
    plan_files = []
    for plan_file in plan_by_hash.get(infohash, []):
        if plan_file.path in held_paths:
            continue  # held files win the dedup: a held file is already listed
        index = _file_index(torrent, plan_file.path)
        if index is not None:
            plan_files.append((plan_file, index))
    return held, plan_files


def _divide_rates(up_total, down_total, listed, torrent_files, raw_progress):
    """Split a handle's upload and download rates across its listed files, and compute each file's progress."""
    base_up, extra_up = divmod(up_total, len(listed))
    up_by_path = {}
    per_file_progress = {}
    incomplete = []
    for path, i in listed:
        size = torrent_files.file_size(i)
        p = 1.0 if size == 0 else min(1.0, max(0.0, raw_progress[i] / size))
        per_file_progress[path] = p
        if p < 1.0:
            incomplete.append(path)
    base_down, extra_down = divmod(down_total, len(incomplete)) if incomplete else (0, 0)
    down_by_path = {}
    for j, path in enumerate(incomplete):
        down_by_path[path] = base_down + (1 if j < extra_down else 0)
    for k, (path, _i) in enumerate(listed):
        up_by_path[path] = base_up + (1 if k < extra_up else 0)
    return up_by_path, down_by_path, per_file_progress


def _read_handle(infohash, handle, held_by_hash, plan_by_hash, plan_paths):
    """Read one handle's per-file rates, progress and pending plan files."""
    try:
        status = handle.status()
        torrent = handle.torrent_file()
        torrent_files = torrent.files()
        raw_progress = handle.file_progress(lt.torrent_handle.piece_granularity)
        up_total = int(status.upload_rate)
        down_total = int(status.download_rate)
        held, plan_files = _list_files(infohash, torrent, held_by_hash, plan_by_hash)
        if not held and not plan_files:
            return None
        listed = [(entry.path, index) for entry, index in held] + [(pf.path, i) for pf, i in plan_files]
        up_by_path, down_by_path, per_file_progress = _divide_rates(
            up_total, down_total, listed, torrent_files, raw_progress
        )
        handle_rates = {}
        handle_progress = {}
        handle_pending = []
        for entry, _i in held:
            key = (infohash, entry.path)
            handle_rates[key] = (up_by_path[entry.path], down_by_path.get(entry.path, 0))
            # a held file the plan does not name is complete and still reports 1.0
            handle_progress[key] = (
                per_file_progress[entry.path] if entry.path in plan_paths.get(infohash, set()) else 1.0
            )
        for plan_file, _i in plan_files:
            key = (infohash, plan_file.path)
            handle_rates[key] = (up_by_path[plan_file.path], down_by_path.get(plan_file.path, 0))
            handle_progress[key] = per_file_progress[plan_file.path]
            handle_pending.append(
                SimpleNamespace(path=plan_file.path, file_root=plan_file.file_root, infohash=infohash)
            )
        return handle_rates, handle_progress, handle_pending, down_total
    except Exception:  # one unreadable handle is absent; the beat still posts
        return None


class RateSnapshot:
    """Live per-file transfer rates and download progress for the heartbeat: reads h.status() for each open
    handle and maps (infohash, path) to (upload_bps, download_bps) plus a per-file progress in [0.0, 1.0],
    plus the aggregate download rate. A handle that is gone, mid-removal, or unreadable is just absent from
    the snapshot. Held files and the plan's files that this cycle still has to download (held.queued) are listed;
    held files win the dedup over plan files. Upload is split equally across the listed files, download
    equally across the still-incomplete ones (0 when all are complete); the remainder lands on the first
    files, so the per-file sums match the handle totals. The current plan lives in plan_box (a dict with a
    "plan" key), updated by the loop on every rotation."""

    def __init__(self, handles, plan_box=None, held=None):
        self._handles = handles
        self._plan_box = plan_box if plan_box is not None else {}
        self._held = held
        self._lock = threading.Lock()

    def __call__(self, entries):
        with self._lock:
            handles = dict(self._handles)
            current_plan = self._plan_box.get("plan")
        held_by_hash = {}
        for entry in entries:
            held_by_hash.setdefault(entry.infohash, []).append(entry)
        plan_by_hash, plan_paths = _plan_index(current_plan, list(self._held.queued) if self._held else ())
        rates, live_progress, pending, total_download = {}, {}, [], 0
        for infohash, handle in handles.items():
            snapshot = _read_handle(infohash, handle, held_by_hash, plan_by_hash, plan_paths)
            if snapshot is None:
                continue
            handle_rates, handle_progress, handle_pending, down_total = snapshot
            rates.update(handle_rates)
            live_progress.update(handle_progress)
            pending.extend(handle_pending)
            total_download += down_total
        return rates, live_progress, total_download, pending

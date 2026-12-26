"""Opt-in local Smart Seeding snapshots. No peer addresses, paths, trackers or credentials."""

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path

from pirateface._internal.atomic import write_bytes


class Stats:
    def __init__(self, handles):
        self.handles = handles
        self.plan = {"phase": "starting", "next_plan_at": None, "budget_skips": 0, "stalls": 0, "failures": 0}
        self.previous = {}
        self.uploaded = self.downloaded = 0
        self.statuses = {}  # infohash -> what libtorrent said last
        self.lock = threading.Lock()

    def phase(self, name, delay=None):
        self.plan = {**self.plan, "phase": name, "next_plan_at": time.time() + delay if delay is not None else None}

    def begin_plan(self, skipped):
        self.plan = {"phase": "applying", "next_plan_at": None, "budget_skips": skipped, "stalls": 0, "failures": 0}

    def failed(self, error):
        stalled = isinstance(error, TimeoutError) or isinstance(error.__cause__, TimeoutError)
        self.plan = {**self.plan, "failures": self.plan["failures"] + 1, "stalls": self.plan["stalls"] + int(stalled)}

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def snapshot_with_statuses(self):
        with self.lock:
            return self._snapshot(), self.statuses

    def _snapshot(self):
        rows, statuses = [], {}
        handles = self.handles.copy()
        # Keep only live counters. Retiring a handle must not subtract its traffic from this run.
        previous = self.previous
        self.previous = {}
        for infohash, handle in handles.items():
            old_handle, up, down = previous.get(infohash, (None, 0, 0))
            if handle is not old_handle:
                up = down = 0
            try:
                status = handle.status()
            except RuntimeError:  # removed during the snapshot
                self.previous[infohash] = (handle, up, down)
                continue
            statuses[infohash] = status
            sent, received = status.all_time_upload, status.all_time_download
            self.uploaded += max(0, sent - up)
            self.downloaded += max(0, received - down)
            self.previous[infohash] = (handle, sent, received)
            rows.append(
                {
                    "infohash": infohash,
                    "upload_Bps": status.upload_payload_rate,
                    "download_Bps": status.download_payload_rate,
                    "peers": status.num_peers,
                    "uploaded_bytes": sent,
                    "downloaded_bytes": received,
                }
            )
        self.statuses = statuses
        return {
            "schema": 1,
            "pid": os.getpid(),
            "updated_at": time.time(),
            **self.plan,
            **{key: sum(row[key] for row in rows) for key in ("upload_Bps", "download_Bps", "peers")},
            "uploaded_bytes": self.uploaded,
            "downloaded_bytes": self.downloaded,
            "ratio": self.uploaded / self.downloaded if self.downloaded else None,
            "torrents": rows,
        }

    def write(self, path):
        write_bytes(path, (json.dumps(self.snapshot()) + "\n").encode(), mode=0o600)

    def publish(self, path, stop):
        while not stop.wait(2):
            try:
                self.write(path)
            except Exception as e:  # diagnostics must never take down a running seeder
                print(f"[pirateface] stopped writing Smart Seeding stats: {e}", file=sys.stderr)
                return


@contextlib.contextmanager
def reporting(directory, fleet_dir, handles):
    stats = Stats(handles)
    if directory is None:
        yield stats
        return
    path = Path(directory) / f"smart-seed-{os.getpid()}.json"
    try:
        if path.parent.resolve().is_relative_to(fleet_dir.resolve()):
            sys.exit("error: --stats-dir must be outside the Smart Seeding directory")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stats.write(path)
    except OSError as e:
        sys.exit(f"error: could not write Smart Seeding stats: {e}")
    print(f"Smart Seeding stats: {path}", flush=True)
    stop = threading.Event()
    writer = threading.Thread(target=stats.publish, args=(path, stop), daemon=True)
    writer.start()
    try:
        yield stats
    finally:
        stop.set()
        writer.join(timeout=3)
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)

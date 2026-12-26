"""pf dedupe: compare duplicates and apply hardlink replacement."""

import contextlib
import os
import stat
import sys
import uuid

from pirateface.dedupe.candidates import _file_snapshot


def _unpinned_reclaim(files):
    """Bytes a per-repo duplicate group could reclaim: every file after the keep one, unless pinned by other
    hardlinks (whose inodes survive the replacement, so they reclaim nothing)."""
    return sum(size for _, _, size, nlink in files[1:] if nlink <= 1)


def _shared_totals(dups):
    """(reclaimable bytes, pinned files, pinned bytes) of the shared-store duplicates."""
    reclaim = sum(size for _r, _b, size, _dg, nlink in dups if nlink <= 1)
    pinned = [size for _r, _b, size, _dg, nlink in dups if nlink > 1]
    return reclaim, len(pinned), sum(pinned)


def _per_repo_totals(per_repo_dups):
    """(reclaimable bytes, pinned files, pinned bytes) of the per-repo groups, whose keep files do not count."""
    reclaim = sum(_unpinned_reclaim(files) for files in per_repo_dups.values())
    pinned = [size for files in per_repo_dups.values() for _r, _b, size, nlink in files[1:] if nlink > 1]
    return reclaim, len(pinned), sum(pinned)


def _same_file(a, b):
    try:
        sa, sb = a.lstat(), b.lstat()
        return (
            stat.S_ISREG(sa.st_mode) and stat.S_ISREG(sb.st_mode) and sa.st_ino == sb.st_ino and sa.st_dev == sb.st_dev
        )
    except OSError:
        return False


def _find_duplicates(by_digest, shared):
    """Find shared-store duplicates and cross-repo / per-repo duplicate groups.

    Returns (dups, per_repo_dups): dups is a list of (repo, blob, size, sha256, nlink);
    per_repo_dups maps digest -> [(repo, keep_blob, size, nlink), (repo, blob, size, nlink), ...]
    with the keep file first. Blobs already hardlinked to the keep file are excluded.
    """
    # Shared-store duplicates: per-repo blobs whose content is already in the store.
    # Blobs already hardlinked to the shared blob are not reclaimable.
    dups = []
    for digest, files in by_digest.items():
        target = shared.get(digest)
        if target is None:
            continue
        target_path, _target_size, _target_nlink = target
        for repo_name, blob, size, nlink in files:
            if _same_file(target_path, blob):
                continue
            dups.append((repo_name, blob, size, digest, nlink))

    # Cross-repo / per-repo duplicates: same content across per-repo blobs, not
    # already covered by the shared store. Skip blobs already hardlinked to the keep file.
    per_repo_dups = {}
    for digest, files in by_digest.items():
        if digest in shared or len(files) < 2:
            continue
        files = sorted(files, key=lambda f: (f[0], str(f[1])))
        keep_blob = files[0][1]
        dup_files = [(r, b, s, n) for r, b, s, n in files[1:] if not _same_file(keep_blob, b)]
        if dup_files:
            per_repo_dups[digest] = [files[0], *dup_files]
    return dups, per_repo_dups


def _skip(blob, reason):
    print(f"skip {blob}: {reason}", file=sys.stderr)
    return False


def _refusal(target_stat, blob_stat, target_snap, blob_snap):
    """Why blob must not be replaced by a link to the target, or None. A snapshot of None is not compared."""
    # Check full target snapshot (including ctime) before os.link() so an in-place rewrite with a restored
    # mtime is caught.
    target_now, blob_now = _file_snapshot(target_stat), _file_snapshot(blob_stat)
    if target_now is None or blob_now is None:
        return "not a regular file"
    if blob_stat.st_nlink > 1:
        return "file is pinned by another hardlink"
    if (target_snap is not None and target_now != target_snap) or (blob_snap is not None and blob_now != blob_snap):
        return "file changed since hashing"
    return None


def _swap_in(tmp, target_path, blob, target_before, blob_before):
    """Rename tmp, a fresh link to the target, over blob. Returns why it could not, or None once done."""
    try:
        tmp_stat, target_stat, blob_stat = tmp.lstat(), target_path.lstat(), blob.lstat()
        # Either file changed (or target was transiently swapped during os.link): keep the original.
        if (
            _file_snapshot(tmp_stat, include_ctime=False) != target_before
            or _file_snapshot(target_stat, include_ctime=False) != target_before
            or _file_snapshot(blob_stat) != blob_before
            or blob_stat.st_nlink > 1
        ):
            return "file changed during dedupe"
        tmp.replace(blob)
    except OSError as e:
        return str(e)
    return None


def _linked_target_stat(target_path, blob, target_before):
    """The target's lstat result once blob is a link to the unchanged target, or None if it is not."""
    try:
        target_stat, blob_stat = target_path.lstat(), blob.lstat()
    except OSError:
        return None
    if (
        _file_snapshot(target_stat, include_ctime=False) != target_before
        or target_stat.st_ino != blob_stat.st_ino
        or target_stat.st_dev != blob_stat.st_dev
    ):
        return None
    return target_stat


def _link_to(target_path, blob, *, target_snap=None, blob_snap=None, snapshots=None):
    if _same_file(target_path, blob):
        return True
    try:
        target_stat, blob_stat = target_path.lstat(), blob.lstat()
    except OSError as e:
        return _skip(blob, e)
    refusal = _refusal(target_stat, blob_stat, target_snap, blob_snap)
    if refusal is not None:
        return _skip(blob, refusal)

    # Across os.link() and replace(), exclude target ctime because linking and renaming legitimately update
    # the target inode's ctime on POSIX; refresh snapshots[target_path] afterwards.
    target_before = _file_snapshot(target_stat, include_ctime=False)
    tmp = blob.with_name(f".{blob.name}.{os.getpid()}.{uuid.uuid4().hex}.dedupe-tmp")
    try:
        os.link(target_path, tmp)
    except OSError as e:
        return _skip(blob, e)
    failure = _swap_in(tmp, target_path, blob, target_before, _file_snapshot(blob_stat))
    if failure is not None:
        _skip(blob, failure)
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False

    linked_stat = _linked_target_stat(target_path, blob, target_before)
    if linked_stat is None:
        return _skip(blob, "replacement did not take effect")
    if snapshots is not None and target_path in snapshots:
        snapshots[target_path] = _file_snapshot(linked_stat)
    return True


def _apply_dedupe(
    dups,
    per_repo_dups,
    shared,
    reclaim,
    per_repo_reclaim,
    pinned_dup_files,
    pinned_per_repo_files,
    snapshots=None,
):
    applied_dups = 0
    applied_per_repo = 0
    snaps = snapshots or {}

    # Shared-store duplicates first, then cross-repo / per-repo duplicates.
    # Pinning blobs (another hardlink keeps the old inode alive) reclaim 0 bytes: leave them.
    unpinned_dups = [d for d in dups if d[4] <= 1]
    for _repo_name, blob, _size, digest, _nlink in unpinned_dups:
        target_path, _, _ = shared[digest]
        applied_dups += _link_to(
            target_path, blob, target_snap=snaps.get(target_path), blob_snap=snaps.get(blob), snapshots=snaps
        )

    unpinned_groups = []
    for digest, files in per_repo_dups.items():
        keep = files[0][1]
        dup_files = [(r, b, s, n) for r, b, s, n in files[1:] if n <= 1]
        unpinned_groups.append((digest, files[0], dup_files))
        for _repo_name, blob, _size, _nlink in dup_files:
            applied_per_repo += _link_to(
                keep, blob, target_snap=snaps.get(keep), blob_snap=snaps.get(blob), snapshots=snaps
            )

    total_unpinned_per_repo = sum(len(dups_) for _d, _k, dups_ in unpinned_groups)
    print(
        f"hardlinked {applied_dups}/{len(unpinned_dups)} shared-store duplicate(s) and {applied_per_repo}/{total_unpinned_per_repo} cross-repo / per-repo duplicate(s); ~{reclaim + per_repo_reclaim:,} bytes reported reclaimable"
    )
    if pinned_dup_files or pinned_per_repo_files:
        print(
            f"left {pinned_dup_files + pinned_per_repo_files} pinned file(s) as-is (other hardlinks keep their inodes alive)"
        )
    return applied_dups, applied_per_repo

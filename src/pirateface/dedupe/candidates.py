"""pf dedupe: collect and filter cache blob entries."""

import os
from collections import defaultdict
from pathlib import Path

from pirateface._internal.regex import DIGEST

DEFAULT_CACHE = Path.home() / ".cache" / "huggingface" / "hub"


def _cache_root():
    raw = os.environ.get("HF_HUB_CACHE") or os.environ.get("HUGGINGFACE_HUB_CACHE")
    return Path(raw) if raw else DEFAULT_CACHE


def _is_linked(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _is_real_dir(path):
    return not _is_linked(path) and path.is_dir()


def _file_snapshot(st, *, include_ctime=True):
    """Regular-file identity tuple from an lstat result, or None for non-regular files."""
    if st.st_mode & 0o170000 != 0o100000:
        return None
    base = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    return (*base, st.st_ctime_ns) if include_ctime else base


def _is_regular_file(path):
    try:
        return path.lstat().st_mode & 0o170000 == 0o100000
    except OSError:
        return False


def _stat_entry(blob, errors, where, kind, repo_name):
    """(path, size, dev, ino, kind, repo_name, nlink) for blob, or None if it cannot be stat'd."""
    try:
        st = blob.lstat()
    except OSError as e:
        errors.append(f"{where}: {e}")
        return None
    if st.st_mode & 0o170000 != 0o100000:
        return None
    return (blob, st.st_size, st.st_dev, st.st_ino, kind, repo_name, st.st_nlink)


def _can_enter(path, errors, where):
    """Whether path is a real directory; a symlinked one is reported in errors and never followed."""
    if _is_linked(path):
        errors.append(f"{where}: skipped symlinked directory")
        return False
    return _is_real_dir(path)


def _sorted_children(path, errors, where):
    """path's entries in name order, or none (reported in errors) if it cannot be listed."""
    try:
        return sorted(path.iterdir())
    except OSError as e:
        errors.append(f"{where}: {e}")
        return []


def _shared_entries(store, errors):
    """Entries of the cache-wide shared store (blobs/<2-char>/<hash>)."""
    if not _can_enter(store, errors, "shared store"):
        return []
    entries = []
    for sidedir in _sorted_children(store, errors, "shared store"):
        where = f"shared store/{sidedir.name}"
        if not _can_enter(sidedir, errors, where):
            continue
        for blob in _sorted_children(sidedir, errors, where):
            if not DIGEST.fullmatch(blob.name) or not _is_regular_file(blob):
                continue
            entry = _stat_entry(blob, errors, f"{where}/{blob.name}", "shared", None)
            if entry:
                entries.append(entry)
    return entries


def _repo_entries(repo, errors):
    """Entries of one repo's own blobs/ directory."""
    blobs = repo / "blobs"
    if not _can_enter(repo, errors, repo.name) or not _can_enter(blobs, errors, f"{repo.name}/blobs"):
        return []
    entries = []
    for blob in _sorted_children(blobs, errors, f"{repo.name}/blobs"):
        # Symlinks (new-layout shared-store links) and anything with a
        # sidecar suffix (.incomplete/.metadata/.lock/.refs/.tmp) are not
        # cache blobs and are never touched.
        if blob.is_symlink() or "." in blob.name or not _is_regular_file(blob):
            continue
        entry = _stat_entry(blob, errors, repo.name, "per_repo", repo.name)
        if entry:
            entries.append(entry)
    return entries


def _collect_blobs(root, errors):
    """Collect (path, size, dev, ino, kind, repo_name, nlink) for every real blob.

    Sidecars (.lock/.refs/.tmp), symlinks and non-regular files are ignored, as
    are names that do not look like a hash (shared store only).
    """
    entries = _shared_entries(root / "blobs", errors)
    for repo in _sorted_children(root, errors, "cache root"):
        if repo.name not in ("blobs", ".locks"):
            entries += _repo_entries(repo, errors)
    return entries


def _hash_candidates(entries):
    """Hash only entries whose size appears in >= 2 distinct inodes.

    Two blobs can only be duplicates of one another when their sizes match,
    so a size seen in a single inode can never match anything; hashing it
    would read hundreds of GB of unique-sized weights for nothing.
    """
    sizes = defaultdict(set)  # size -> set of (dev, ino)
    for _path, size, dev, ino, _kind, _repo, _nlink in entries:
        sizes[size].add((dev, ino))
    return [(p, s, d, i, k, r, n) for p, s, d, i, k, r, n in entries if len(sizes[s]) >= 2]


def _summarize(entries):
    """Aggregate per-repo/shared totals over collected entries."""
    total_readable = sum(size for _p, size, _d, _i, kind, _r, _n in entries if kind == "per_repo")
    total_store_bytes = sum(size for _p, size, _d, _i, kind, _r, _n in entries if kind == "shared")
    store_file_count = sum(1 for _p, _s, _d, _i, kind, _r, _n in entries if kind == "shared")
    per_repo_count = sum(1 for _p, _s, _d, _i, kind, _r, _n in entries if kind == "per_repo")
    return total_readable, total_store_bytes, store_file_count, per_repo_count

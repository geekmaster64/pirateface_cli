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


def _collect_blobs(root, errors):
    """Collect (path, size, dev, ino, kind, repo_name) for every real blob.

    Sidecars (.lock/.refs/.tmp), symlinks and non-regular files are ignored, as
    are names that do not look like a hash (shared store only).
    """
    entries = []
    store = root / "blobs"
    if _is_linked(store):
        errors.append("shared store: skipped symlinked directory")
    elif _is_real_dir(store):
        try:
            sidedirs = sorted(store.iterdir())
        except OSError as e:
            errors.append(f"shared store: {e}")
            sidedirs = []
        for sidedir in sidedirs:
            if _is_linked(sidedir):
                errors.append(f"shared store/{sidedir.name}: skipped symlinked directory")
                continue
            if not _is_real_dir(sidedir):
                continue
            try:
                side_entries = sorted(sidedir.iterdir())
            except OSError as e:
                errors.append(f"shared store/{sidedir.name}: {e}")
                continue
            for blob in side_entries:
                if not DIGEST.fullmatch(blob.name) or not _is_regular_file(blob):
                    continue
                entry = _stat_entry(blob, errors, f"shared store/{sidedir.name}/{blob.name}", "shared", None)
                if entry:
                    entries.append(entry)
    try:
        repos = sorted(root.iterdir())
    except OSError as e:
        errors.append(f"cache root: {e}")
        repos = []
    for repo in repos:
        if repo.name in ("blobs", ".locks"):
            continue
        if _is_linked(repo):
            errors.append(f"{repo.name}: skipped symlinked directory")
            continue
        if not _is_real_dir(repo):
            continue
        blobs = repo / "blobs"
        if _is_linked(blobs):
            errors.append(f"{repo.name}/blobs: skipped symlinked directory")
            continue
        if not _is_real_dir(blobs):
            continue
        try:
            repo_entries = sorted(blobs.iterdir())
        except OSError as e:
            errors.append(f"{repo.name}/blobs: {e}")
            continue
        for blob in repo_entries:
            # Symlinks (new-layout shared-store links) and anything with a
            # sidecar suffix (.incomplete/.metadata/.lock/.refs/.tmp) are not
            # cache blobs and are never touched.
            if blob.is_symlink() or "." in blob.name:
                continue
            if not _is_regular_file(blob):
                continue
            entry = _stat_entry(blob, errors, repo.name, "per_repo", repo.name)
            if entry:
                entries.append(entry)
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

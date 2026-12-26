"""pf dedupe: content hashing of pre-filtered entries."""

from collections import defaultdict

from pirateface._internal.hash import sha256_file
from pirateface.dedupe.candidates import _file_snapshot, _hash_candidates


def _hash_entries(entries, errors, snapshots=None):
    """Hash pre-filtered entries; return (shared, by_digest).

    shared maps content sha256 -> (store path, size, nlink); by_digest maps content
    sha256 -> [(repo_name, path, size, nlink), ...] for per-repo blobs. When `snapshots` is
    provided, each hashed path's verified lstat snapshot is stored there so --apply can verify
    neither source nor target changed between hashing and hardlinking.
    """
    by_digest = defaultdict(list)
    shared = {}
    for path, size, _dev, _ino, kind, repo_name, nlink in _hash_candidates(entries):
        try:
            before = _file_snapshot(path.lstat())
            if before is None:
                continue
            digest = sha256_file(path)
            after = _file_snapshot(path.lstat())
        except OSError as e:
            errors.append(f"{repo_name or 'shared store'}: {e}")
            continue
        if after != before:
            errors.append(f"{repo_name or 'shared store'}: {path.name} changed during hashing, skipped")
            continue
        if snapshots is not None:
            snapshots[path] = after
        if kind == "shared":
            shared[digest] = (path, size, nlink)
        else:
            by_digest[digest].append((repo_name, path, size, nlink))
    return shared, by_digest

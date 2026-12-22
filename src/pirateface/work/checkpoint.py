"""Local file-boundary and piece checkpoints for a work lane: the shared path/write helpers and the
checkpoint load/save machinery that rebuilds a job from what a previous run already hashed."""

import contextlib
import hashlib
import json

from pirateface._internal.atomic import write_bytes
from pirateface.seed import user
from pirateface.seed.hybrid import BLOCK, ceil_blocks, torrent_order

STATE_FILE = user.KEY_FILE.parent / "work-lease.json"


def _path(name, kind="lease", suffix=".json"):
    return STATE_FILE.with_name(f"work-{kind}{'' if name is None else '-' + name}{suffix}")


def _write(path, data):
    """Write JSON to path atomically (temp file + rename), readable by this user only."""
    write_bytes(path, (json.dumps(data) + "\n").encode("utf-8"), mode=0o600)


def blocks_path(name=None):
    """Path of a lane's file-boundary block hashes."""
    return _path(name, "files", ".blocks")


def files_path(name=None):
    """Path of a lane's file-boundary progress checkpoint."""
    return _path(name, "files")


def clear_files(name=None):
    """Remove the saved piece checkpoint (the progress file and the block-hash sidecar). The lease is left alone."""
    files_path(name).unlink(missing_ok=True)
    blocks_path(name).unlink(missing_ok=True)


def sorted_files(files):
    """A job's files in torrent order, the order the torrent lists them."""
    return sorted(files, key=lambda f: torrent_order(f["path"].split("/")))


def _job_key(job, plen, proofs):
    files = [[f["path"], f["size"], f.get("sha256")] for f in sorted_files(job["files"])]
    return [job["repoId"], job["revision"], plen, proofs, files]


def _partial_checksum(partial):
    values = [partial[k] for k in ("path", "offset", "v1", "roots", "sha256")]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _validate_completed_files(done, entries):
    if len(done) > len(entries) or any(
        f["path"] != entry[0] or f["size"] != entry[1] for f, entry in zip(done, entries, strict=False)
    ):
        raise ValueError("saved files do not match the job")
    for f, entry in zip(done, entries, strict=False):
        saved_sha = f.get("sha256")
        if (
            not isinstance(saved_sha, str)
            or len(saved_sha) != 64
            or any(c not in "0123456789abcdef" for c in saved_sha)
        ):
            raise ValueError(f"saved file SHA-256 is malformed for {f['path']}")
        if entry[2] is not None and saved_sha != entry[2]:
            raise ValueError(f"saved file SHA-256 does not match the job for {f['path']}")


def _validate_partial_file(partial, done, entries, plen):
    if len(done) >= len(entries) or not isinstance(partial, dict):
        raise ValueError("invalid partial-file checkpoint")
    if partial.get("checksum") != _partial_checksum(partial):
        raise ValueError("partial-file checkpoint checksum does not match")
    size = partial["offset"]
    if partial["path"] != entries[len(done)][0] or not isinstance(size, int):
        raise ValueError("partial file does not match the job")
    if size <= 0 or size >= entries[len(done)][1] or size % plen:
        raise ValueError("invalid partial-file offset")
    if len(bytes.fromhex(partial["v1"])) != (size // plen) * 20:
        raise ValueError("invalid partial v1 hashes")
    if len(bytes.fromhex(partial["roots"])) != (size // plen) * 32:
        raise ValueError("invalid partial v2 roots")
    if len(bytes.fromhex(partial["sha256"])) != 40:
        raise ValueError("invalid partial SHA-256 state")


def _validate_block_hash_sidecar(name, done, partial, proofs):
    need = 32 * (sum(ceil_blocks(f["size"]) for f in done) + (partial["offset"] // BLOCK if partial else 0))
    if proofs and need and blocks_path(name).stat().st_size < need:
        raise ValueError("saved block hashes are incomplete")


def load_progress(job, plen, proofs, name=None):
    """Load completed files and the partial file; discard anything that does not check out.

    A checkpoint that cannot be trusted — wrong shape, a different job, a corrupt partial, missing block
    hashes — is thrown away and the job rebuilds from scratch. Nothing here raises."""
    path = files_path(name)
    if not path.exists():
        return [], None
    try:
        saved = json.loads(path.read_text())
        done = saved["files"]
        expected = _job_key(job, plen, proofs)
        saved_key = saved["job"]
        match saved_key if isinstance(saved_key, list) else None:
            case [str(), str(), int(), bool()] if isinstance(done, list):
                clear_files(name)
                print("    Discarded the older file-only checkpoint; progress will be saved in the new format.")
                return [], None
            case [repo_id, revision, _, _, files] if (repo_id, revision, files) != (
                expected[0],
                expected[1],
                expected[4],
            ):
                clear_files(name)
                print("    Discarded progress for a different model, revision or file list.")
                return [], None
            case [_, _, _, _, _]:
                if saved_key != expected or not isinstance(done, list):
                    raise ValueError("checkpoint uses a different piece length or proof configuration")
            case _:
                raise ValueError("checkpoint version cannot be validated")
        entries = expected[-1]
        _validate_completed_files(done, entries)
        partial = saved.get("partial")
        if partial is not None:
            _validate_partial_file(partial, done, entries, plen)
        _validate_block_hash_sidecar(name, done, partial, proofs)
        return done, partial
    except (OSError, KeyError, TypeError, ValueError) as e:
        with contextlib.suppress(OSError):
            clear_files(name)
        print(f"    Discarded unusable file checkpoint ({e}); rebuilding from scratch.")
        return [], None


def save_files(job, plen, proofs, done, name=None, partial=None):
    if partial is not None:
        partial = {**partial, "checksum": _partial_checksum(partial)}
    _write(files_path(name), {"job": _job_key(job, plen, proofs), "files": done, "partial": partial})

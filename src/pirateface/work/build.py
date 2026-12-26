"""Builds one job's hybrid torrent by streaming its files, and checks the result against the job."""

import json
import threading
import time

from pirateface import ui
from pirateface.config import (
    MAX_SUBMIT_BYTES,
    MAX_SUBMIT_FILES,
    SUBMIT_OVERSIZE_MESSAGE,
    TORRENT_OVERSIZE_MESSAGE,
)
from pirateface.seed import hybrid, user
from pirateface.seed.plan import plan
from pirateface.work import checkpoint, source
from pirateface.work.errors import WorkError, WorkUnreachable
from pirateface.work.renewal import Lease
from pirateface.work.resumable_hash import ResumableSHA256

# proofs.answer() uploads sibling hashes to /api/block-proofs in PART_BYTES parts and puts only
# {"blockProofParts": n} or {"blockProofsError": reason} in the submission, never the hashes.
# This bound covers either optional field plus its JSON separators.
_PROOF_FIELDS_ALLOWANCE = 256


def _submission_size(job, files, torrent_size):
    """Estimate the /api/work/complete JSON body from the leased file list, before hashing."""
    manifest = [{"path": f["path"], "sha256": "0" * 64} for f in files]
    manifest_bytes = len(json.dumps(manifest).encode())
    # The fixed JSON around leaseId and the empty torrent, with the same JSON encoding site.request uses.
    fixed = {
        "leaseId": job["leaseId"],
        "torrent": "",
        "manifest": [],
    }
    fields_bytes = len(json.dumps(fixed).encode()) - 2  # [] is replaced by the real manifest JSON
    base64_bytes = 4 * ((torrent_size + 2) // 3)
    return base64_bytes + manifest_bytes + fields_bytes + _PROOF_FIELDS_ALLOWANCE


def _piece_checkpoints():
    try:
        ResumableSHA256()
        piece_checkpoints = True
    except RuntimeError:
        piece_checkpoints = False
        print("    Using file-boundary checkpoints (resumable hashing unavailable).")
    return piece_checkpoints


def _saved_progress(saved, job, name, plen, have_proofs):
    """Load the resume state."""
    done, partial = saved if saved is not None else checkpoint.load_progress(job, plen, have_proofs, name)
    return done, partial


def _keep_blocks(blocks, done, partial, name, plen):
    """Keep kept files and partial block hashes for the proof pass, refusing corrupt saved hashes."""
    decoded = []
    for f in done:
        try:
            path, raw, size = f["path"], f.get("hashes"), f["size"]
        except (AttributeError, KeyError, TypeError) as e:
            raise ValueError(f"saved done entry is malformed: {e}") from e
        if not (isinstance(raw, list) and len(raw) == 3 and all(isinstance(h, str) for h in raw)):
            raise ValueError(f"saved hashes are malformed for {path}")
        try:
            root, layer, v1 = (bytes.fromhex(h) for h in raw)
        except ValueError as e:
            raise ValueError(f"saved hashes are not hex for {path}") from e
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError(f"saved size is invalid for {path}")
        pieces = (size + plen - 1) // plen
        if len(root) != (32 if size else 0):
            raise ValueError(f"saved pieces root has the wrong length for {path}")
        if len(layer) != (0 if size <= plen else 32 * pieces):
            raise ValueError(f"saved piece layer has the wrong length for {path}")
        if len(v1) != 20 * pieces:
            raise ValueError(f"saved v1 piece hashes have the wrong length for {path}")
        decoded.append((path, root, layer))
    if blocks is not None:
        if (
            not done
            and partial is None
            and checkpoint.blocks_path(name).exists()
            and checkpoint.blocks_path(name).stat().st_size
        ):
            print("    Discarding incomplete block hashes; no finished file was checkpointed.")
        kept = [(f["path"], hybrid.ceil_blocks(f["size"])) for f in done]
        if partial:
            kept.append((partial["path"], partial["offset"] // hybrid.BLOCK))
        blocks.keep(kept)
        if partial:
            blocks.verify_partial(partial["path"], bytes.fromhex(partial["roots"]), plen)
        for path, root, layer in decoded:
            blocks.verify_file(path, root, layer, plen)


def _lease(key, job, total, name, lease):
    """Acquire and start the job's lease."""
    if lease is None:
        lease = Lease(key, job["leaseId"], total, name)
    if lease.renew() == 0:
        # One bounded retry: a brief blip should not cost the whole job. Fail fast only if the retry also
        # returns 0, instead of riding out the grace window before streaming.
        time.sleep(2)
        if lease.renew() == 0:
            raise WorkUnreachable(f"could not reach the site to renew the lease for {job['repoId']}", status=0)
    lease.start()
    return lease


def _verify(files, sums, revision):
    """Check the built files against the expected sizes and LFS SHA-256s."""
    for f in files:
        digest, size = sums.get(f["path"], (None, None))
        if size != f["size"]:
            raise WorkError(f"{f['path']} is {size} bytes from Hugging Face, not {f['size']}.")
        if f.get("sha256") and digest != f["sha256"]:
            raise WorkError(
                f"{f['path']} does not match its LFS SHA-256 at {revision[:12]}: expected {f['sha256']}, got {digest}."
            )
    return [{"path": f["path"], "sha256": sums[f["path"]][0]} for f in files]


def build(
    job,
    key,
    trackers,
    name=None,
    blocks=None,
    max_download_rate=None,
    connections=source.CONNECTIONS,
    *,
    saved=None,
    lease=None,
    report=None,
    threads=1,
    keep=None,
):
    """Stream a job with piece checkpoints or file-boundary checkpoints. keep: a keep.Keeper that also writes the
    files to disk (pf work --seed)."""
    repo, revision = job["repoId"], job["revision"]
    torrent_name, files = plan(repo, revision, job["files"])
    job = {**job, "files": files}
    total = sum(f["size"] for f in files)
    # The encoded length is exact when every multi-piece file has a known sha256, otherwise a lower
    # bound. Refuse before any download only when the torrent is certain not to fit; a list at or
    # under the limit is hashed, and the check after the build still runs.
    torrent_size = hybrid.encoded_size(torrent_name, files, trackers) if trackers else None
    if torrent_size is not None and user.torrent_oversize(torrent_size):
        raise WorkError(f"{repo}: {TORRENT_OVERSIZE_MESSAGE}")
    if len(files) > MAX_SUBMIT_FILES:
        raise WorkError(
            f"{repo}: the lease lists {len(files)} files, over the site's {MAX_SUBMIT_FILES}-file submission limit"
        )
    if torrent_size is not None and _submission_size(job, files, torrent_size) > MAX_SUBMIT_BYTES:
        raise WorkError(f"{repo}: {SUBMIT_OVERSIZE_MESSAGE}")
    plen, have_proofs = hybrid.piece_length(total), blocks is not None
    done, partial = _saved_progress(saved, job, name, plen, have_proofs)
    if threads > 1 and partial:
        print("    Resuming a partial file with one thread for this job.")
        threads = 1
    if threads > 1:
        print(f"    Hashing up to {threads} files at once with file-boundary checkpoints.")
    piece_checkpoints = threads == 1 and _piece_checkpoints()
    if partial and not piece_checkpoints:
        print("    Discarding unfinished piece progress; the interrupted file will be read again.")
        partial = None
        checkpoint.save_files(job, plen, have_proofs, done, name)
    _keep_blocks(blocks, done, partial, name, plen)
    lease = _lease(key, job, total, name, lease)
    if keep is not None:
        keep.prepare(torrent_name, files, done, partial)
    progress = ui.work_progress(total)
    rate_limiter = source.RateLimiter(max_download_rate) if max_download_rate is not None else None
    sums = {f["path"]: (f["sha256"], f["size"]) for f in done}
    # All streams contribute to the same lease heartbeat and progress bar.
    progress_lock = threading.Lock()

    def note(n):
        lease.note(n)
        if report is not None:
            report(lease.done, total)

    def on_read(n):
        with progress_lock:
            note(n)
            progress.update(n)

    def on_reuse(n):
        note(n)
        ui.work_reuse(progress, n)

    def on_end(path, digest, size):
        sums[path] = (digest, size)

    def on_file(path, hashes):
        nonlocal partial
        size, *rest = hashes
        done.append({"path": path, "size": size, "sha256": sums[path][0], "hashes": [h.hex() for h in rest]})
        partial = None
        if blocks is not None:
            blocks.flush()
        checkpoint.save_files(job, plen, have_proofs, done, name)

    sizes = {f["path"]: f["size"] for f in files}

    last_piece_save = 0.0  # seconds since monotonic; piece boundaries save at most every few seconds

    def on_piece(path, offset, v1, roots, stream):
        nonlocal partial, last_piece_save
        if offset >= sizes[path]:
            return  # the finished-file checkpoint follows; avoid an EOF Range request
        partial = {
            "path": path,
            "offset": offset,
            "v1": v1.hex(),
            "roots": roots.hex(),
            "sha256": stream.sha.checkpoint().hex(),
        }
        if blocks is not None:
            blocks.flush()
        now = time.monotonic()
        if now - last_piece_save >= 5.0:
            last_piece_save = now
            checkpoint.save_files(job, plen, have_proofs, done, name, partial=partial)

    def opener(path):
        if not piece_checkpoints:
            return source.open_file(
                repo, revision, path, on_read, on_end, rate_limiter, expected_size=sizes[path], connections=connections
            )
        if partial and partial["path"] == path:
            offset = partial["offset"]
            sha = ResumableSHA256.restore(bytes.fromhex(partial["sha256"]), offset)
        else:
            offset, sha = 0, ResumableSHA256()
        return source.open_file(
            repo, revision, path, on_read, on_end, rate_limiter, offset, sha, sizes[path], connections=connections
        )

    def kept(path):
        stream = opener(path)
        if keep is not None:
            stream.sink = keep.writer(path, stream.size, sizes[path])
        return stream

    try:
        if done or partial:
            print(f"    resuming: {len(done)} of {len(files)} files already hashed")
            on_reuse(sum(f["size"] for f in done) + (partial["offset"] if partial else 0))
        finished = {f["path"]: (f["size"], *map(bytes.fromhex, f["hashes"])) for f in done}
        sources = [(f["path"].split("/"), lambda f=f: kept(f["path"])) for f in files]
        data, v1, _v2 = hybrid.build_from(
            torrent_name,
            sources,
            trackers,
            plen,
            blocks=blocks,
            done=finished,
            on_file=on_file,
            partial=partial,
            on_piece=on_piece if piece_checkpoints else None,
            threads=threads,
        )
    finally:
        # The caller keeps the heartbeat alive through proof upload and submission.
        progress.close()
    lease.renew()  # the last renewal before the result is submitted
    manifest = _verify(files, sums, revision)
    return data, manifest, v1

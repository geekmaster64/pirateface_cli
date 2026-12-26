"""Seed listed model torrents from content-addressed Hugging Face and Ollama caches."""

import functools
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from tqdm.auto import tqdm

from pirateface import ui
from pirateface._internal.atomic import write_bytes
from pirateface._internal.files import size_matches, warn_skip
from pirateface._internal.folders import folder_repo
from pirateface._internal.hash import sha256_file
from pirateface._internal.regex import WEIGHT
from pirateface.client import api, torrent
from pirateface.config import API, SEEDS
from pirateface.seed import clients, hub, package, user
from pirateface.seed.per_file.command import seed_model
from pirateface.seed.user import SeedError

SHA256 = re.compile(r"[0-9a-fA-F]{64}")


@dataclass
class Candidate:
    repo: str
    quant: str | None
    name: str
    v1: str
    single: bool
    data: bytes
    files: dict[str, Path]
    seeders: int
    leechers: int
    matched: int
    total: int


def _cached_file(path):
    """Return (sha256, real file path) when the cache names this file by its SHA-256."""
    target = path.parent / path.readlink() if path.is_symlink() else path
    digest = target.name
    if SHA256.fullmatch(digest) and target.is_file():
        return digest.lower(), target.resolve()
    return None


def _blobs_by_digest(blob_dir):
    """Digest-keyed resolved paths for regular blob files named by their sha256.

    The blob name is the key, not its target: a huggingface_hub 1.32 link into a shared Xet-hash store is
    still keyed by its own name."""
    blobs = {}
    for blob in blob_dir.iterdir():
        digest = blob.name
        if not SHA256.fullmatch(digest) or not blob.is_file():
            continue
        blobs[digest.lower()] = blob.resolve()
    return blobs


def _huggingface_cache():
    from huggingface_hub import constants

    root = Path(constants.HF_HUB_CACHE)
    snapshots = {}
    blobs = {}
    if not root.is_dir():
        return snapshots, blobs, root
    for repo_dir in sorted(root.glob("models--*")):
        repo = folder_repo(repo_dir.name)
        blob_dir = repo_dir / "blobs"
        if blob_dir.is_dir():
            # A repo blob is named by its SHA-256. Since huggingface_hub 1.32 it is a link into a shared
            # store named by Xet hash, so the key is the link's own name, not its target's.
            for digest, path in _blobs_by_digest(blob_dir).items():
                blobs.setdefault(digest, path)
        for snapshot in sorted((repo_dir / "snapshots").glob("*")):
            snapshots.setdefault(repo, {})[snapshot.name] = snapshot
    return snapshots, blobs, root


def _ollama_root():
    if os.environ.get("OLLAMA_MODELS"):
        return Path(os.environ["OLLAMA_MODELS"]).expanduser()
    candidates = [Path.home() / ".ollama" / "models"]
    if sys.platform.startswith("linux"):
        candidates.insert(0, Path("/usr/share/ollama/.ollama/models"))
    return next(
        (path for path in candidates if (path / "blobs").is_dir() and (path / "manifests").is_dir()),
        next((path for path in candidates if path.is_dir()), candidates[0]),
    )


def _ollama_cache():
    root = _ollama_root()
    blobs = {}
    referenced = set()
    unreadable = 0
    blob_dir = root / "blobs"
    manifests = root / "manifests"
    if manifests.is_dir():
        for manifest in manifests.rglob("*"):
            try:
                if not manifest.is_file() or manifest.is_symlink():
                    continue
                value = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(value, dict):
                continue
            layers = value.get("layers")
            if isinstance(layers, list):
                for layer in layers:
                    digest = layer.get("digest") if isinstance(layer, dict) else None
                    if isinstance(digest, str):
                        digest = digest.removeprefix("sha256:").lower()
                        if SHA256.fullmatch(digest):
                            referenced.add(digest)
    if not referenced:
        # A blob whose filename is a digest but no manifest references it is not something the user is serving.
        print("No Ollama manifests found; skipping.", file=sys.stderr)
        return root, blobs
    if blob_dir.is_dir():
        try:
            blob_paths = list(blob_dir.iterdir())
        except OSError:
            blob_paths = []
        for blob in blob_paths:
            digest = blob.name.removeprefix("sha256-").lower()
            if not SHA256.fullmatch(digest) or not blob.is_file() or blob.is_symlink():
                continue
            if digest not in referenced:
                continue
            try:
                digest = _sha256(blob.resolve())  # hash the manifest-referenced blob's contents
            except OSError:
                unreadable += 1
                continue
            blobs.setdefault(digest, blob.resolve())
    if unreadable:
        print(f"Skipped {unreadable} unreadable Ollama blob(s).", file=sys.stderr)
    return root, blobs


def _comfyui_blobs(root):
    """Weight files under a ComfyUI models folder, keyed by content hash (symlinks skipped)."""
    blobs = {}
    if not root:
        return blobs
    root = Path(root).expanduser()
    if not root.is_dir():
        print(f"ComfyUI models folder not found: {root}", file=sys.stderr)
        return blobs
    for path in sorted(root.rglob("*")):
        try:
            if not path.is_file() or path.is_symlink():
                continue
            if not WEIGHT.search(path.name):
                continue
            blobs.setdefault(_sha256(path), path.resolve())
        except OSError:
            continue
    return blobs


def _repos_by_hash(digests):
    """Listed repo ids holding files with these content hashes (POST /api/files/by-sha256).

    Only the hashes leave this machine, never file contents. Only weight-like files are indexed, so a hash
    of some other file (a licence, a config) simply matches nothing."""
    try:
        rows = api.rows_by_sha256(sorted(digests))
    except api.Unreachable as error:
        raise SeedError(f"could not reach {API}") from error
    except api.Unreadable as error:
        raise SeedError(str(error)) from error
    return {row["repoId"] for entries in rows.values() for row in entries}


def _source_for(path, digest, size, blobs, snapshots):
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        return None
    digest = digest.lower()
    source = blobs.get(digest)
    if size_matches(source, size):
        return source
    warn_skip(source)
    for snapshot in snapshots:
        source = snapshot / PurePosixPath(path)
        if not size_matches(source, size):
            warn_skip(source)
            continue
        cached = _cached_file(source)
        if cached:
            if cached[0] == digest:
                return cached[1]
            continue
        source = source.resolve()
        if _sha256(source) == digest:
            return source
    return None


@functools.cache
def _sha256(path):
    return sha256_file(path)


def _candidate(repo, quant, entry, data, blobs, snapshots):
    payload = torrent.files_in(data)
    if not payload:
        return None
    name, v1, _, single = package.info(data)
    v1 = v1.lower()
    if v1 == "0" * 40:
        return None
    listed_hash = entry.get("infohash")
    if listed_hash and str(listed_hash).lower() != v1:
        return None
    manifest = {
        item["path"]: item["sha256"].lower()
        for item in entry.get("files") or []
        if isinstance(item, dict)
        and isinstance(item.get("path"), str)
        and isinstance(item.get("sha256"), str)
        and SHA256.fullmatch(item["sha256"])
    }
    revisions = snapshots.get(repo, {})
    revision = entry.get("revision")
    snapshot_paths = ([revisions[revision]] if revision in revisions else []) + [
        path for commit, path in revisions.items() if commit != revision
    ]
    files = {}
    for path, size, _ in payload:
        source = _source_for(path, manifest.get(path), size, blobs, snapshot_paths)
        if not source:
            return None
        files[path] = source
    matched, total = _weight_coverage(entry, blobs)
    return Candidate(
        repo=entry.get("repoId") or repo,
        quant=quant,
        name=name,
        v1=v1,
        single=single,
        data=data,
        files=files,
        seeders=int(entry.get("seeders") or 0),
        leechers=int(entry.get("leechers") or 0),
        matched=matched,
        total=total,
    )


def _weight_coverage(entry, blobs):
    """(matched, total) weight files of a listing whose content hash is one of the local cache files."""
    matched = total = 0
    for item in entry.get("files") or []:
        if not isinstance(item, dict):
            continue
        path, sha = item.get("path"), item.get("sha256")
        if not (isinstance(path, str) and isinstance(sha, str)) or not SHA256.fullmatch(sha):
            continue
        if not WEIGHT.search(PurePosixPath(path).name):
            continue
        total += 1
        if blobs.get(sha.lower()):
            matched += 1
    return matched, total


def _listings(repos, blobs, snapshots):
    found = {}
    partial = []
    try:
        for repo in tqdm(sorted(repos, key=str.casefold), desc="Checking Pirate Face listings", unit="repo"):
            base = api.lookup(repo)
            for listed in (base.entry.get("quants") or [base.entry]) if base.found else []:
                quant = listed.get("quant") if isinstance(listed, dict) else None
                answer = api.lookup(repo, quant) if quant else base
                if not answer.found:
                    continue
                try:
                    data = api.torrent_file(repo, quant)
                except api.LicenseRequired:
                    continue  # a gated listing: the cached match can't be seeded from it
                if not data:
                    continue
                try:
                    candidate = _candidate(repo, quant, answer.entry, data, blobs, snapshots)
                except torrent.Unsafe:
                    continue
                if candidate:
                    found.setdefault(candidate.v1, candidate)
                else:
                    matched, total = _weight_coverage(answer.entry, blobs)
                    if matched and total:
                        suffix = f" (quant {quant})" if quant else ""
                        name = answer.entry.get("repoId") or repo
                        detail = "matched; the rest of the listing is not cached locally, skipped"
                        partial.append(f"    {name}{suffix}: {matched}/{total} weight file(s) {detail}")
    except api.Unreachable as error:
        raise SeedError(f"could not reach {API}") from error
    return sorted(found.values(), key=lambda item: (item.repo.casefold(), item.quant or "")), partial


def _seed(candidate, qbt, trackers, per_file):
    data = package.with_trackers(candidate.data, trackers)
    out = Path(SEEDS, "matches", candidate.v1)
    save_dir = out / "files"
    destination = save_dir if candidate.single else save_dir / candidate.name
    if qbt.has(candidate.v1):
        print(f"    Already in {qbt.name}: {candidate.repo}")
        return
    try:
        package.clear_links(destination)
        for relative, source in candidate.files.items():
            package.link(source, destination / relative)
        status = qbt.add_paused_and_recheck(data, save_dir, candidate.v1)
    except Exception:
        package.clear_links(destination)
        raise
    if status == clients.RecheckStatus.INCOMPLETE:
        package.clear_links(destination)
        print(f"    {qbt.name}'s recheck was below 100%; removed the torrent and kept it off the cache files.")
        return
    out.mkdir(parents=True, exist_ok=True)
    write_bytes(out / f"{candidate.name}.torrent", data, mode=0o600)
    total = sum(path.stat().st_size for path in candidate.files.values())
    print(f"    {qbt.name} verified {ui.gb(total)} and is seeding {candidate.repo}.")
    if per_file:
        seed_model(data, save_dir, candidate.v1, verified=True)


def _collect_caches(comfyui):
    """(Hugging Face snapshots by repo, file by SHA-256) over every local cache; raises when they hold no file."""
    snapshots, hf_blobs, hf_root = _huggingface_cache()
    ollama_root, ollama_blobs = _ollama_cache()
    comfyui_blobs = _comfyui_blobs(comfyui)
    blobs = hf_blobs | ollama_blobs | comfyui_blobs
    if comfyui_blobs:
        print(f"==> Hashed {len(comfyui_blobs)} ComfyUI weight file(s) under {comfyui}")
    if not blobs:
        sources = f"Hugging Face cache ({hf_root}) or Ollama store ({ollama_root})"
        if comfyui:
            sources += f" or ComfyUI folder ({comfyui})"
        raise SeedError(f"no content-addressed model files found in {sources}")
    return snapshots, blobs


def _public_only(candidates):
    """The candidates that are public on Hugging Face. A gated or private repo is never seeded from -y either:
    drop it with a one-line reason."""
    kept = []
    for candidate in candidates:
        try:
            gated, private = hub.visibility(candidate.repo, None)
        except Exception:
            print(f"    Skipped {candidate.repo}: could not read it on Hugging Face")
            continue
        if private or gated:
            print(f"    Skipped {candidate.repo}: {'private' if private else 'gated'} on Hugging Face")
            continue
        kept.append(candidate)
    return kept


def _print_candidates(candidates, client_name):
    print(f"==> Candidate listed torrents; {client_name} will verify each before seeding")
    for candidate in candidates:
        quant = f" (quant {candidate.quant})" if candidate.quant else ""
        print(
            f"    {candidate.repo}{quant}: {candidate.matched}/{candidate.total} weight file(s), "
            f"{candidate.seeders} seeds, {candidate.leechers} leechers"
        )


def _seed_confirmed(candidates, qbt, per_file):
    """Seed each candidate the user says yes to; one that fails does not stop the others."""
    key = trackers = None
    for candidate in candidates:
        if not user.YES and not user.ask(
            f"==> Seed {candidate.repo} ({candidate.seeders} seeds)? [y/N] "
        ).lower().startswith("y"):
            continue
        if trackers in (None, api.TRACKERS):  # share a real answer; after the built-in fallback list, ask again
            key = key or user.load_key()
            trackers = api.trackers(key)
        try:
            _seed(candidate, qbt, trackers, per_file)
        except (OSError, package.LinkError, RuntimeError) as error:
            print(f"    Could not seed {candidate.repo}: {error}", file=sys.stderr)


def seed_from_cache(per_file=True, comfyui=None):
    """Match cached hashes to existing Pirate Face torrents and seed verified matches in qBittorrent."""
    snapshots, blobs = _collect_caches(comfyui)
    print(f"==> Looking up {len(blobs)} file hash(es) on {API} (only hashes are sent, never file contents)")
    repos = _repos_by_hash(blobs)
    if not repos:
        print("No Pirate Face listings hold any of these cache files.")
        return
    candidates, partial = _listings(repos, blobs, snapshots)
    for line in partial:
        print(line)
    candidates = _public_only(candidates)
    if not candidates:
        print("No complete listed torrents matched the local cache files.")
        return
    qbt = clients.v2_client_or_fail()
    _print_candidates(candidates, qbt.name)
    _seed_confirmed(candidates, qbt, per_file)

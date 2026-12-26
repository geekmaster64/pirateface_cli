"""Dual-seed one torrent: check it, hardlink its files, and add the v1.1 twin to the client."""

from pathlib import Path

from pirateface.client import api, torrent
from pirateface.config import API
from pirateface.seed import clients
from pirateface.seed.dual_seed.hardlinks import (
    _apply_hardlinks,
    _CollisionError,
    _plan_hardlinks,
    _source_root,
    _verify_on_disk,
)
from pirateface.seed.dual_seed.ram import estimate_ram_bytes
from pirateface.seed.dual_seed.report import _print_dry_run
from pirateface.seed.dual_seed.targets import _find_torrent, _has_torrent, _register_client_torrent, _repo_from_status
from pirateface.seed.dual_seed.v11 import _explicit_v11_infohash, _is_already_v11, _pad_files, _v11_torrent_bytes
from pirateface.seed.user import SeedError


def _listing(repo, old_v1, status):
    """(repo, status) of a 1.0 torrent on the site, asking for whichever the caller does not know."""
    if status is None:
        status = api.torrent_status(old_v1, timeout=15)
    if not isinstance(status, dict):
        raise SeedError(f"{repo or old_v1}: could not find {old_v1} on {API} (is it listed?)")
    repo = repo or _repo_from_status(status)
    if not repo:
        raise SeedError(f"{old_v1}: could not find its repo on {API} (is it listed?)")
    return repo, status


def _complete_v10_entry(client, repo, old_v1, client_index):
    """The client's entry for the 1.0 torrent, which must be fully downloaded."""
    entry = _find_torrent(client, old_v1, client_index=client_index)
    if not entry or entry.get("progress") != 1:
        raise SeedError(
            f"{client.name} must hold {repo}'s 1.0 torrent complete. Run pf seed {repo}, let it finish, rerun"
        )
    return entry


def _listed_files(repo, data):
    """(payload files, BEP 47 pad count, pad files to create) named by the v1.1 .torrent."""
    try:
        return torrent.files_in(data), *_pad_files(data)
    except torrent.Unsafe as e:
        raise SeedError(f"{repo}'s v1.1 .torrent lists paths pf won't write: {e}") from e


def _save_dir(client, entry, repo, old_v1):
    raw_save = entry.get("save_path")
    if not isinstance(raw_save, str) or not raw_save.strip():
        raise SeedError(f"{client.name} did not report a save folder for {repo} ({old_v1})")
    return Path(raw_save)


def _settle_concurrent_add(client, twin, save_dir, client_index, cleanup):
    """The twin was added elsewhere meanwhile: keep the hardlinks if it uses save_dir, else clean up."""
    existing = client.find(twin.v1, *((twin.v2, twin.v2[:40]) if twin.v2 else ()))
    existing_save = existing.get("save_path") if isinstance(existing, dict) else None
    if not existing_save or Path(existing_save).resolve() != save_dir.resolve():
        cleanup()
    _register_client_torrent(client_index, twin.v1, twin.v2, twin.name, existing_save or save_dir)


def _link_and_add(client, repo, twin, save_dir, links, client_index):
    """Hardlink the files and add the twin, undoing the hardlinks on failure. False if it was added elsewhere first."""
    cleanup = _apply_hardlinks(save_dir, save_dir / twin.name, links.to_link, links.to_zero_pads)
    try:
        recheck = client.add_paused_and_recheck(twin.data, save_dir, twin.v1)
    except clients.AlreadyPresent:
        _settle_concurrent_add(client, twin, save_dir, client_index, cleanup)
        return False
    except BaseException as e:
        cleanup()
        if isinstance(e, RuntimeError):
            raise SeedError(f"{repo}: {e}") from e
        raise
    if recheck.value != "seeding":
        cleanup()
        raise SeedError(
            f"{repo}: the 1.1 torrent failed its recheck against the hardlinked bytes, and was left out; "
            "the 1.0 torrent is untouched"
        )
    _register_client_torrent(client_index, twin.v1, twin.v2, twin.name, save_dir)
    return True


def dual_seed_one(
    client,
    key,
    repo,
    old_v1,
    status=None,
    dry_run=False,
    *,
    client_index=None,
    before_add=None,
    cumulative_ram=0,
):
    """Add the v1.1 twin of one Packing 1.0 torrent, keeping the 1.0 torrent active.

    Returns a dict for the caller's summary. Nothing is created on disk or added to the client when
    dry_run is set, while every validation (completeness, server v1.1 mapping, file sizes, same-filesystem,
    hardlink collisions) still runs."""
    old_v1 = old_v1.lower()
    repo, status = _listing(repo, old_v1, status)

    def plan(what):
        print(f"    {repo}: {what}")

    def already(twin_label):
        plan(f"1.1 already in {client.name}: {twin_label}")
        return {"skipped": "already", "repo": repo}

    # Fast-skip when this entry is already the v1.1 twin, or the server's explicit v1.1 twin is already in the client.
    explicit_v11 = _explicit_v11_infohash(status)
    if _is_already_v11(old_v1, status) or (
        explicit_v11 and _has_torrent(client, explicit_v11, client_index=client_index)
    ):
        return already(explicit_v11 or old_v1)

    entry = _complete_v10_entry(client, repo, old_v1, client_index)
    twin = _v11_torrent_bytes(repo, old_v1, status, api.trackers(key), key=key)
    if _has_torrent(client, twin.v1, twin.v2, client_index=client_index):
        return already(f"{twin.name} ({twin.v1})")

    files, bep47_pads, materialized_pads = _listed_files(repo, twin.data)
    save_dir = _save_dir(client, entry, repo, old_v1)
    source_path = _source_root(entry, save_dir, old_v1, key=key)
    _verify_on_disk(repo, source_path, files)
    try:
        links = _plan_hardlinks(save_dir, save_dir / twin.name, source_path, files, materialized_pads)
    except _CollisionError as e:
        plan(f"skipped ({e})")
        return {"skipped": "collision", "repo": repo}

    payload_bytes = sum(size for _, size, _ in files)
    est_ram = estimate_ram_bytes(payload_bytes)
    sizes = {"payload_bytes": payload_bytes, "est_ram_bytes": est_ram}
    if before_add is not None and (pause_reason := before_add(repo, payload_bytes, est_ram)):
        return {"paused": pause_reason, "repo": repo, **sizes}
    if dry_run:
        _print_dry_run(
            plan,
            source_path,
            old_v1,
            save_dir,
            twin,
            links,
            bep47_pads,
            payload_bytes,
            est_ram,
            cumulative_ram + est_ram,
        )
        return {"dry_run": True, "repo": repo, **sizes}

    if not _link_and_add(client, repo, twin, save_dir, links, client_index):
        return already(f"{twin.name} ({twin.v1})")
    return {"repo": repo, "new_name": twin.name, "new_v1": twin.v1, **sizes}

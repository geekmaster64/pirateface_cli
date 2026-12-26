"""The 1.0 files on disk, and the hardlinks that make them the v1.1 torrent's folder without copying."""

import contextlib
import errno
import os
from pathlib import Path
from typing import NamedTuple

from pirateface._internal.files import size_matches
from pirateface.client import api
from pirateface.listing import unsafe_path
from pirateface.seed import package
from pirateface.seed.user import SeedError


class _CollisionError(Exception):
    """<save_dir>/<new_name> already holds files hardlinked/linked from another torrent/quant in save_dir."""


class HardlinkPlan(NamedTuple):
    """What the v1.1 folder still needs on disk."""

    to_link: list  # (source file, new file)
    reused: list  # (source file, existing file on the same inode)
    to_zero_pads: list  # (new pad file, size)


def _is_junction(path):
    return getattr(os.path, "isjunction", None) is not None and os.path.isjunction(path)


def _is_link(path):
    return path.is_symlink() or _is_junction(path)


def _source_root(entry, save_dir, old_v1, key=None):
    """The on-disk root (folder or single file) of the 1.0 torrent in the client."""
    content_path = entry.get("content_path")
    if content_path:
        path = Path(content_path)
        if path.exists():
            return path
    name = entry.get("name")
    if name:
        path = save_dir / name
        if path.exists():
            return path
    old = api.download(f"/api/torrents/{old_v1}.torrent", key=key)
    if old:
        with contextlib.suppress(RuntimeError):
            old_name = package.info(old)[0]
            if "/" not in old_name and not unsafe_path(old_name, windows=os.name == "nt"):
                path = save_dir / old_name
                if path.exists():
                    return path
    raise SeedError(f"could not locate the 1.0 files on disk under {save_dir}")


def _verify_on_disk(repo, source_path, files):
    """Confirm every payload file named by the 1.1 .torrent exists on disk at source_path with matching size."""
    if source_path.is_file():
        if len(files) != 1:
            raise SeedError(f"{repo}: 1.0 is a single file ({source_path}), but the 1.1 .torrent lists {len(files)}")
        if not size_matches(source_path, files[0][1]):
            raise SeedError(f"{source_path} is missing or has the wrong size")
        return
    if not source_path.is_dir():
        raise SeedError(f"{source_path} does not exist on disk")
    for rel, size, _ in files:
        if not size_matches(source_path / rel, size):
            raise SeedError(f"{source_path / rel} is missing or has the wrong size")


def _check_dest_root(save_dir, dest_root, source_path):
    """Validate that dest_root does not exist as a file or symlink/junction."""
    if _is_link(dest_root):
        try:
            resolved = dest_root.resolve(strict=True)
        except OSError:
            raise SeedError(f"{dest_root} already exists as a broken link; remove it first") from None
        if resolved == source_path.resolve(strict=True):
            raise SeedError(f"{dest_root} already exists as a directory link to {source_path}; remove it first")
        if resolved.is_dir() and resolved.parent == save_dir.resolve(strict=True):
            raise _CollisionError(
                f"{dest_root} is already linked to {resolved.name} (another torrent/quant in {save_dir}); "
                "move one quant to its own folder to dual-seed both"
            )
        raise SeedError(f"{dest_root} already exists as a link to {resolved}; remove it first")
    if dest_root.exists() and not dest_root.is_dir():
        raise SeedError(f"{dest_root} already exists as a file; remove or move it first")


def _nearest_existing_dir(dst_file, dest_root, save_dir):
    """Verify no ancestor between dest_root and dst_file is a link or file, and return the nearest existing dir."""
    ancestors = []
    cur = dst_file.parent
    while cur != save_dir and cur != cur.parent:
        ancestors.append(cur)
        cur = cur.parent
    nearest = save_dir
    for ancestor in reversed(ancestors):
        if _is_link(ancestor):
            raise SeedError(f"{ancestor} is a link under {dest_root}; remove it first")
        if ancestor.exists():
            if not ancestor.is_dir():
                raise SeedError(f"{ancestor} already exists as a file; remove or move it first")
            nearest = ancestor
    return nearest


def _same_inode(stat_a, stat_b):
    return stat_a.st_ino == stat_b.st_ino and stat_a.st_dev == stat_b.st_dev


def _payload_already_linked(save_dir, src_file, src_stat, dst_file):
    """True when dst_file is already a hardlink of src_file, False when its path is free. Anything else there raises."""
    if _is_link(dst_file):
        raise SeedError(f"{dst_file} already exists as a link; remove it first")
    if not dst_file.exists():
        return False
    if dst_file.is_dir():
        raise SeedError(f"{dst_file} already exists as a folder; remove or move it first")
    dst_stat = dst_file.stat()
    if _same_inode(dst_stat, src_stat):
        return True
    if dst_stat.st_nlink > 1:
        raise _CollisionError(
            f"{dst_file} already exists (hardlinked to another torrent/quant in {save_dir}); "
            "move one quant to its own folder to dual-seed both"
        )
    raise SeedError(f"{dst_file} already exists and is not hardlinked to {src_file}; remove or move it first")


def _plan_payload(save_dir, dest_root, source_path, files, single_source):
    """(to_link, reused) for the payload files."""
    to_link = []
    reused = []
    for rel, _size, _ in files:
        src_file = source_path if single_source else source_path / rel
        src_real = src_file.resolve(strict=True)
        src_stat = src_real.stat()
        dst_file = dest_root / rel
        dst_dir = _nearest_existing_dir(dst_file, dest_root, save_dir)
        if _payload_already_linked(save_dir, src_file, src_stat, dst_file):
            reused.append((src_real, dst_file))
            continue
        if src_stat.st_dev != dst_dir.stat().st_dev:
            raise SeedError(
                f"cannot hardlink {src_real} into {dest_root}: source and destination are on different filesystems"
            )
        to_link.append((src_real, dst_file))
    return to_link, reused


def _pad_already_present(dst_pad, pad_size):
    """True when dst_pad is already a file of pad_size bytes, False when its path is free. Anything else raises."""
    if _is_link(dst_pad):
        raise SeedError(f"{dst_pad} already exists as a link; remove it first")
    if not dst_pad.exists():
        return False
    if dst_pad.is_dir() or not size_matches(dst_pad, pad_size):
        raise SeedError(f"{dst_pad} already exists with unexpected type or size; remove it first")
    return True


def _linkable_pad(src_pad, pad_size, dst_dir):
    """The 1.0 folder's own copy of a pad file when it can be hardlinked into dst_dir, or None."""
    if not size_matches(src_pad, pad_size):
        return None
    src_pad_real = src_pad.resolve(strict=True)
    return src_pad_real if src_pad_real.stat().st_dev == dst_dir.stat().st_dev else None


def _plan_pads(save_dir, dest_root, source_path, materialized_pads, single_source):
    """(to_link, to_zero_pads) for the non-BEP-47 .pad/ files."""
    to_link = []
    to_zero_pads = []
    for pad_rel, pad_size in materialized_pads:
        dst_pad = dest_root / pad_rel
        dst_dir = _nearest_existing_dir(dst_pad, dest_root, save_dir)
        if _pad_already_present(dst_pad, pad_size):
            continue
        src_pad = None if single_source else _linkable_pad(source_path / pad_rel, pad_size, dst_dir)
        if src_pad is not None:
            to_link.append((src_pad, dst_pad))
        else:
            to_zero_pads.append((dst_pad, pad_size))
    return to_link, to_zero_pads


def _plan_hardlinks(save_dir, dest_root, source_path, files, materialized_pads):
    """Plan hardlinks and any non-BEP-47 .pad/ files without touching disk.

    Verifies same-filesystem (st_dev) for every hardlink, reuses already-hardlinked files on the same
    inode, detects multi-quant collisions, and refuses foreign files or symlinks."""
    if not save_dir.is_dir():
        raise SeedError(f"save folder {save_dir} does not exist")
    _check_dest_root(save_dir, dest_root, source_path)
    single_source = source_path.is_file()
    payload_links, reused = _plan_payload(save_dir, dest_root, source_path, files, single_source)
    pad_links, to_zero_pads = _plan_pads(save_dir, dest_root, source_path, materialized_pads, single_source)
    return HardlinkPlan(payload_links + pad_links, reused, to_zero_pads)


class _CreatedPaths:
    """The files and folders one _apply_hardlinks call created under save_dir, so that only those are removed."""

    def __init__(self, save_dir):
        self.save_dir = save_dir
        self.files = []
        self.dirs = []

    def ensure_dir(self, path):
        missing = []
        cur = path
        while cur != self.save_dir and cur != cur.parent and not cur.exists():
            missing.append(cur)
            cur = cur.parent
        for folder in reversed(missing):
            folder.mkdir()
            self.dirs.append(folder)

    def remove(self):
        for file_path in reversed(self.files):
            with contextlib.suppress(OSError):
                file_path.unlink(missing_ok=True)
        for folder in reversed(self.dirs):
            with contextlib.suppress(OSError):
                folder.rmdir()


def _create_hardlink(created, dest_root, src_real, dst_file):
    created.ensure_dir(dst_file.parent)
    try:
        dst_file.hardlink_to(src_real)
    except OSError as e:
        if e.errno == errno.EXDEV:
            raise SeedError(
                f"cannot hardlink {src_real} into {dest_root}: source and destination are on different filesystems"
            ) from e
        raise SeedError(f"could not hardlink {dst_file} -> {src_real}: {e}") from e
    created.files.append(dst_file)


def _create_zero_pad(created, dst_pad, pad_size):
    """Create dst_pad as a sparse zero-filled file. Never opens an existing file or follows a link."""
    created.ensure_dir(dst_pad.parent)
    try:
        fd = os.open(dst_pad, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o666)
        created.files.append(dst_pad)
        try:
            os.ftruncate(fd, pad_size)
        finally:
            os.close(fd)
    except OSError as e:
        raise SeedError(f"could not create pad file {dst_pad}: {e}") from e


def _apply_hardlinks(save_dir, dest_root, to_link, to_zero_pads):
    """Create planned hardlinks and any non-BEP-47 pad files. Returns a rollback callable that removes
    only the files and directories created by this call."""
    created = _CreatedPaths(save_dir)
    try:
        for src_real, dst_file in to_link:
            _create_hardlink(created, dest_root, src_real, dst_file)
        for dst_pad, pad_size in to_zero_pads:
            _create_zero_pad(created, dst_pad, pad_size)
    except BaseException:
        created.remove()
        raise
    return created.remove

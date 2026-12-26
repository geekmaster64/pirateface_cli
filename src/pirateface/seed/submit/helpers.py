import os

from pirateface import ui
from pirateface._internal.skip import KEY_FILES
from pirateface.seed import clients, hybrid, package, user
from pirateface.seed.user import SeedError

TERMS_VERSION = "2026-09-18.2"

MAX_HASHING_THREADS = 256  # beyond this the pool is all context switches, not hashing

UPGRADE = "uvx -p 3.13 --from pirateface@latest pf ..., or uv tool upgrade pirateface, or uv pip install -U pirateface"


def start_seeding(repo, data, save_dir, v1, v2, name, trackers, torrent_path, wait, per_file=False):
    print("\n==> Start seeding")
    # Per-file swarms need a BitTorrent v2 client (qBittorrent or spill), which should hold the model too.
    done = clients.add(data, save_dir, v1, prefer=clients.V2_CLIENTS if per_file else None)
    if done:
        print(f"    {done}")
    elif user.YES:
        raise user.NeedsYou(repo, torrent_path, save_dir)
    else:
        link = package.magnet(v1, v2, name, trackers)
        print("    Command-click the magnet (Control-click on Linux). Your torrent client opens.")
        print(f"    Save the files to {save_dir} so it finds them and starts seeding.")
        print(f"\033]8;;{link}\a{link}\033]8;;\a" if ui.ansi() else link)
        print(f"    Or open the file: {torrent_path}")
        if wait:
            user.ask("    Press Enter once it says Seeding. ")
    print("    Keep it running. BitTorrent shows your IP address to other peers.")


class Answers:
    """Prompts during a submission. A dry run never asks: it records what a real run would ask for."""

    def __init__(self, dry_run):
        self.dry_run, self.skipped = dry_run, []

    def ask(self, prompt, what):
        if self.dry_run:
            self.skipped.append(what)
            print(f"    (dry run: a real run asks for the {what} here)")
            return None
        return user.ask(prompt)


def hashing_threads(flag):
    """Resolve the hashing thread count: --hashing-threads, else PF_HASHING_THREADS, else 1. Sequential
    hashing (1) reads a disk in order and stays gentle on HDDs and on rate-limited sources."""
    if flag is None:
        raw = os.environ.get("PF_HASHING_THREADS", "").strip()
        if not raw:
            return 1
        try:
            flag = int(raw)
        except ValueError:
            raise SeedError(
                f"PF_HASHING_THREADS must be a whole number from 1 to {MAX_HASHING_THREADS}, not {raw!r}"
            ) from None
    if not 1 <= flag <= MAX_HASHING_THREADS:
        raise SeedError(f"--hashing-threads (or PF_HASHING_THREADS) must be from 1 to {MAX_HASHING_THREADS}")
    return flag


def leftover_files(src, staged, problems):
    """The error for real files that were already in staged, where the files of src are linked."""
    return SeedError(
        f"{staged} already has files that are not those of {src}:\n    "
        + "\n    ".join(problems[:20])
        + "\nRemove them, or use another --out folder"
    )


def build_torrent(src, save_dir, name, trackers, blocks=None, threads=1, key_files=True, files=None):
    """Stage src's files under save_dir/name, hash them and make the torrent. Returns (paths, sha256s, torrent, v1, v2).
    blocks: a proofs.BlockHashes to keep the block hashes in, or None. threads: as for hybrid.build().
    key_files: False to stop before hashing when a file may hold a private key or passwords.
    files: the files to pack, as seed/plan.py chose them, or None for a direct listing: whatever src holds."""
    print(f"==> Selecting files in {src}")
    skipped = []
    if files is None:
        paths, skipped = package.stage(src, save_dir / name)
    else:
        paths = [f["path"] for f in files]
        package.link_existing(src, save_dir / name, paths)
        # Linking keeps a real file that is already there, such as one the torrent client downloaded.
        if problems := package.differences(save_dir / name, files, staged=True):
            raise leftover_files(src, save_dir / name, problems)
    for p in skipped:
        print(f"    skip  {p}")
    if not paths:
        raise SeedError("no files left to package")
    if not key_files and (found := [p for p in paths if KEY_FILES.search(p)]):
        package.clear_links(save_dir / name)
        more = f"\n    and {len(found) - 20} more" if len(found) > 20 else ""
        raise SeedError(
            "these files may hold private keys or passwords, and a torrent is public:\n    "
            + "\n    ".join(found[:20])
            + f"{more}\nMove them out of {src}, or pass --include-key-files to pack them"
        )
    print(f"    {len(paths)} files included, {len(skipped)} skipped")
    print("==> Hashing and creating the torrent")
    sums = {}  # SHA-256 of each file, filled by the same read that hashes the pieces
    data, v1, v2 = hybrid.build(save_dir / name, trackers, paths, sums=sums, blocks=blocks, threads=threads)
    return paths, sums, data, v1, v2

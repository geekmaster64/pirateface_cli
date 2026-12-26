"""pf seed: share a model on Pirate Face. Listed already -> seed it (here). Not listed -> package, submit and seed it
(submit/). --hf-cache does that for the whole Hugging Face cache (cache.py). Local files are only read, never changed."""

import hashlib
import os
import sys
from pathlib import Path

import libtorrent as lt

from pirateface import magnet, ui
from pirateface._internal.atomic import write_bytes
from pirateface._internal.regex import REPO_STRICT, WEIGHT
from pirateface.client import api, freshness, torrent
from pirateface.config import API, SEEDS
from pirateface.index import seeding as index_seeding
from pirateface.seed import clients, hub, package, upgrade, user
from pirateface.seed.hybrid import BLOCK, ZERO, _merkle, blocks_per_piece, ceil_blocks
from pirateface.seed.per_file.command import seed_model, update_all
from pirateface.seed.submit.command import start_seeding, submit, submit_new
from pirateface.seed.submit.helpers import hashing_threads
from pirateface.seed.submit.validate import check_folder, check_repo, check_revision
from pirateface.seed.user import SeedError


def local_copy(repo, revision, download):
    """The model's folder in the Hugging Face cache; downloads it first if download and it isn't there."""
    from huggingface_hub import snapshot_download

    try:
        return Path(snapshot_download(repo, revision=revision, local_files_only=True))
    except Exception:
        if not download:
            return None
    print(f"==> Downloading {repo}")
    os.environ["PF_NO_RESCUE"] = "1"  # we're about to submit it ourselves
    try:
        return Path(snapshot_download(repo, revision=revision, max_workers=1))
    except Exception as e:  # not an OSError-only path: huggingface_hub raises plain exceptions
        raise SeedError(f"could not download {repo}: {e}") from e


def weights(src, paths):
    """The weight files (each quant's own files) among paths that src has."""
    return {p for p in paths if WEIGHT.search(p) and Path(src, p).is_file()} if src else set()


def _tree_leaf(info, parts):
    """The file tree's entry for path parts: {b"": {b"length": ..., b"pieces root": ...}}, or None."""
    node = info.get(b"file tree")
    for part in parts:
        node = node.get(part.encode()) if isinstance(node, dict) else None
        if node is None:
            return None
    return node.get(b"") if isinstance(node, dict) else None


def _block_hashes(file, start, count):
    """The first `count` 16 KiB block hashes of the file at file, from byte start."""
    hashes = []
    with file.open("rb") as f:
        f.seek(start)
        for _ in range(count):
            block = f.read(BLOCK)
            if not block:
                break
            hashes.append(hashlib.sha256(block).digest())
    return hashes


def _v1_span(info, parts):
    """(first piece, piece count, zero-padded last piece) of the file among the torrent's v1 pieces, or None
    when the torrent has no v1 piece list, lacks the file, or packs files without BEP 47 pads so its pieces
    cross file edges and a file's own bytes cannot reproduce them."""
    if not info.get(b"pieces"):
        return None
    plen = info[b"piece length"]
    entries = info.get(b"files")
    if entries is None:
        return (0, -(-info[b"length"] // plen), False) if b"length" in info else None
    target = [part.encode() for part in parts]
    start = 0
    for index, entry in enumerate(entries):
        if b"p" in entry.get(b"attr", b""):
            continue  # a BEP 47 pad fills the piece before it, so it costs no piece of its own
        after = entries[index + 1] if index + 1 < len(entries) else None
        padded_after = bool(after and b"p" in after.get(b"attr", b""))
        if entry[b"path"] == target:
            if entry[b"length"] % plen and not padded_after and after is not None:
                return None  # the last piece runs into the next file's bytes
            return start, -(-entry[b"length"] // plen), padded_after
        if entry[b"length"] % plen and not padded_after:
            return None  # pieces cross this file's edge, so start is not a piece boundary
        start += -(-entry[b"length"] // plen)
    return None


def _v1_agrees(file, info, size, parts):
    """The v1 piece hashes' verdict on the file: SHA-1 of its first and last piece (a file of one piece
    hashes once), or None when the torrent has no v1 piece list this can use."""
    pieces, span = info.get(b"pieces"), _v1_span(info, parts)
    if not pieces or span is None:
        return None
    plen, (start, count, padded) = info[b"piece length"], span
    if start + count > len(pieces) // 20:
        return None
    for index in {0, count - 1}:
        with file.open("rb") as f:
            f.seek(index * plen)
            region = f.read(min(plen, size - index * plen))
        if padded and len(region) < plen:
            region += bytes(plen - len(region))
        if hashlib.sha1(region).digest() != pieces[(start + index) * 20 :][:20]:
            return False
    return True


def _piece_agrees(data, path, src):
    """True, False or None: the candidate .torrent's own hashes for path agree with the local file, disagree,
    or cannot tell (a file of more than one piece with no piece layers and no v1 piece list either). The v2
    piece layers are checked at the first and last piece and a file of one piece or less against its pieces
    root: a wrong revision differs throughout, and two pieces are a bounded read."""
    torrent = lt.bdecode(data)
    info = torrent[b"info"]
    plen = info[b"piece length"]
    file = src / path
    size = file.stat().st_size
    if not size:
        return None
    leaf = _tree_leaf(info, path.split("/"))
    if leaf is None and b"files" not in info:
        leaf = _tree_leaf(info, [info[b"name"].decode()])  # a single-file torrent names the torrent itself
    root = leaf.get(b"pieces root") if leaf else None
    if root and size <= plen:
        return _merkle(_block_hashes(file, 0, ceil_blocks(size)), ZERO) == root
    if root and size > plen:
        layer = (torrent.get(b"piece layers") or {}).get(root)
        if layer is not None:
            per_piece = blocks_per_piece(plen)
            first = _merkle(_block_hashes(file, 0, per_piece), ZERO)
            last = _block_hashes(file, (ceil_blocks(size) - 1) // per_piece * per_piece * BLOCK, per_piece)
            return layer[:32] == first and layer[-32:] == _merkle(last + [ZERO] * (per_piece - len(last)), ZERO)
    return _v1_agrees(file, info, size, path.split("/"))


def _torrent_entry_sizes(info):
    """Path -> file length for the torrent's file entries, keyed like the listing's paths (a slash-separated
    path for a multi-file torrent; empty for a single-file torrent, whose entry is named after the torrent)."""
    sizes = {}
    for entry in info.get(b"files") or []:
        path = entry.get(b"path")
        length = entry.get(b"length")
        if isinstance(path, list) and length is not None:
            sizes["/".join(part.decode() for part in path)] = length
    return sizes


def _license_message(status, error, repo, accept_terms=None, terms_url=None):
    return api.license_message(status, error, repo, accept_terms, terms_url, api_base=API)


def _quant_holds(repo, src, q, accept_terms=None):
    """True, False or None: whether src holds the contents this quant publishes. False when a shared file's
    size disagrees with the candidate .torrent's file entry or the candidate .torrent's piece hashes disagree;
    None when nothing here can tell the candidates apart (no hashes a file's bytes can reproduce). A match on
    one shared file never settles it: every shared file is checked, because a new revision can match the first
    file and differ in a later one."""
    listed = {f["path"]: f for f in q["files"]}
    shared = [p for p in listed if WEIGHT.search(p) and (src / p).is_file()]
    if not shared:
        return None
    try:
        data = (
            api.torrent_file(repo, q["quant"], accept_terms=accept_terms)
            if accept_terms
            else api.torrent_file(repo, q["quant"])
        )
    except api.LicenseRequired:
        return None  # a gated .torrent cannot settle this tie
    if not data:
        return None
    try:
        sizes = _torrent_entry_sizes(lt.bdecode(data)[b"info"])
        for p in sorted(shared):
            length = sizes.get(p)
            if length is not None and length != (src / p).stat().st_size:
                return False
        verified = False
        for p in sorted(shared):
            verdict = _piece_agrees(data, p, src)
            if verdict is False:
                return False
            if verdict is True:
                verified = True
        return True if verified else None
    except Exception:  # the site's .torrent bytes are data, not a contract: unreadable means cannot tell
        return None


def matching_quant(repo, src, accept_terms=None):
    """The listed quant whose weight files src has most of, or None for the default torrent.
    A revision can have one torrent per quant (say UD-Q8_K_XL and UD-IQ4_XS). Two listed revisions can also
    share a quant's filenames with different contents: a tie in the counts is settled by the candidates'
    own piece hashes, and a tie the hashes cannot settle keeps the list order."""
    answer = api.lookup_soft(repo, accept_terms=accept_terms)  # an outage becomes None; the .torrent fetch reports it
    quants = (answer.entry.get("quants") or []) if answer and answer.found else []
    held = [(q, weights(src, [f["path"] for f in q["files"]])) for q in quants]
    best = max((w for _, w in held), key=len, default=set())
    if len(quants) <= 1 or not best:
        return None
    tied = [q for q, w in held if len(w) == len(best)]
    if len(tied) == 1:
        return tied[0]["quant"]
    verdicts = [(q, _quant_holds(repo, src, q, accept_terms)) for q in tied]
    for q, holds in verdicts:
        if holds:
            return q["quant"]
    kept = [q for q, holds in verdicts if holds is None]
    return kept[0]["quant"] if len(kept) == 1 else tied[0]["quant"]


def _recheck_linked(data, save_dir, v1):
    """Verify the linked files before anything seeds: qBittorrent adds the torrent stopped and rechecks
    it; the links stay only when the recheck comes up at 100%. Raises SeedError when the linked files
    cannot be verified, so nothing is written to the user's files. Raises clients.AlreadyPresent, without
    clearing the links, when the client already holds this torrent."""
    qbt = next((c for c in clients.running() if isinstance(c, clients.QBittorrent)), None)
    if qbt is None:
        raise SeedError(
            "qBittorrent is not reachable; pf cannot verify the linked files without it, "
            "so it will not seed them. Start qBittorrent (Web UI on) and rerun, or seed with an empty source."
        )
    try:
        status = qbt.add_paused_and_recheck(data, save_dir, v1)
    except clients.AlreadyPresent:
        raise
    except Exception:
        raise SeedError("qBittorrent could not verify the linked files; the links were cleared.") from None
    if status != "seeding":
        raise SeedError("qBittorrent's recheck was below 100%; the torrent was removed and the links were cleared.")


def _fetch_listed(repo, src, accept_terms):
    """(.torrent bytes, Pirate Face's entry) of the listed torrent that matches src best."""
    try:
        quant = matching_quant(repo, src, accept_terms)
        data = api.torrent_file(repo, quant, accept_terms=accept_terms)
        entry = api.lookup(repo, quant, accept_terms=accept_terms).entry if data else None  # memoized
    except api.Unreachable as e:
        raise SeedError(f"could not reach {API}") from e
    except api.LicenseRequired as e:
        raise SeedError(_license_message(e.status, e.error, repo, accept_terms, e.terms_url)) from e
    if not data:
        raise SeedError(f"Pirate Face has no .torrent for {repo} you can use yet (license terms?). See {API}/{repo}")
    return data, entry


def _listed_sizes(repo, src, data):
    """[(path, size)] of the torrent's files, once they are safe to write and src's own weights are among them."""
    try:
        listed = [(p, size) for p, size, _ in torrent.files_in(data)]
    except torrent.Unsafe as e:
        raise SeedError(f"Pirate Face's .torrent for {repo} lists paths pf won't write: {e}") from e
    paths = [p for p, _ in listed]
    package.check_listing(data, paths)
    mine = weights(src, [str(p.relative_to(src)) for p in Path(src).rglob("*")]) if src else set()
    if mine and not weights(src, paths):
        # Another quant of this revision: seeding the listed torrent would download it instead.
        raise SeedError(
            f"Pirate Face doesn't list your files for {repo} yet ({', '.join(sorted(mine)[:3])}). "
            f"Submit them as their own torrent: pf submit --repo {repo} {src}"
        )
    return listed


def _link_and_recheck(src, destination, paths, data, save_dir, v1):
    """Link the files src has into destination and verify them. Returns how many there are."""
    have = package.link_existing(src, destination, paths) if src else 0
    if have:
        # The linked files must verify 100% before anything seeds, or a mismatched file would be
        # rewritten through the link. Clear the links and refuse on a failed check. A torrent the client
        # already holds refuses too, and this handler does not clear the links link_existing just staged
        # (that staging step is unchanged). The .torrent stays unwritten either way.
        try:
            _recheck_linked(data, save_dir, v1)
        except clients.AlreadyPresent as error:
            # The client already has it: do not clear the links, and say so.
            raise SeedError(str(error)) from None
        except SeedError:
            package.clear_links(destination)
            raise
    return have


def _report_held(repo, have, total, v1_only):
    """Say how many of the torrent's files are here. v1_only: a multi-file torrent without v2 hashes."""
    rest = "" if have == total else "; the client downloads the rest"
    print(f"==> {repo} is on Pirate Face. You have {have} of its {total} files{rest}.")
    if v1_only and 0 < have < total:
        print(
            f"    This listing is v1 only. Pieces that cross a file edge also hold the next file's bytes, so the client fetches those too and rewrites the edges of your files with the same bytes (your files stay intact). To seed only your files, rebuild it as a hybrid from a complete copy: pf seed --upgrade {repo}"
        )


def seed_listed(repo, src, key, per_file=False, accept_terms=None):
    """Seed the torrent Pirate Face already lists, with whatever files src has."""
    data, entry = _fetch_listed(repo, src, accept_terms)
    sizes = _listed_sizes(repo, src, data)
    paths = [p for p, _ in sizes]
    trackers = api.trackers(key)
    data = package.with_trackers(data, trackers)
    name, v1, v2, single = package.info(data)
    freshness.warn_if_stale(repo, dict(sizes), v1, entry)

    out = Path(SEEDS, package.seeds_folder(repo, v1))
    save_dir = out / "files"
    have = _link_and_recheck(src, save_dir if single else save_dir / name, paths, data, save_dir, v1)

    torrent_path = out / f"{name}.torrent"
    out.mkdir(parents=True, exist_ok=True)  # link_existing makes it only when there is a file to link
    write_bytes(torrent_path, data, mode=0o600 if key else None)
    _report_held(repo, have, len(paths), v1_only=not v2 and not single)
    upgrade.nudge(repo, name)
    start_seeding(repo, data, save_dir, v1, v2, name, trackers, torrent_path, wait=False, per_file=per_file)
    if per_file:
        seed_model(data, save_dir, v1, label=repo)


def seed(repo, folder=None, revision=None, per_file=False, threads=1, accept_terms=None, key_files=False):
    check_repo(repo)
    check_revision(revision)
    if folder:
        check_folder(folder)
    key = user.load_key()
    answer = api.lookup_soft(repo, accept_terms=accept_terms)
    if answer is None:
        raise SeedError(f"could not reach {API}")
    if answer.license_required:
        raise SeedError(_license_message(answer.license_status, answer.error, repo, accept_terms, answer.terms_url))
    if answer.not_listed:
        if not folder:
            # Refuse a gated or private repo before downloading a single byte of it.
            reason = hub.gate_problem(repo, revision)
            if reason:
                raise SeedError(f"{reason}; refusing to seed it")
            src = local_copy(repo, revision, download=True)
        else:
            src = Path(folder)
        # Files from the Hugging Face cache are public already; a folder may hold the user's own keys.
        options = {"per_file": per_file, "threads": threads, "key_files": key_files or not folder}
        submit_new(repo, src, revision or (None if folder else src.name), key, **options)
    else:
        src = Path(folder) if folder else local_copy(repo, answer.entry.get("revision"), download=False)
        seed_listed(repo, src, key, per_file, accept_terms)


def update_trackers():
    """Add this account's seeding tracker to every Pirate Face torrent already in the client. Trackers are
    outside the info dict: the infohash stays the same and nothing is downloaded again. A client seeding a
    magnet index build also gets the newest build (index/seeding.py)."""
    mine = user.seeding_tracker_or_fail()
    print("==> Adding your seeding tracker to Pirate Face torrents")
    try:
        clients.update_trackers(mine)
        index_seeding.add_newest(mine)
    except RuntimeError as e:
        raise SeedError(str(e)) from e
    print("    Done. Pirate Face counts your seeding from the next announce (within 10 minutes).")
    upgrade.nudge()


def _check_comfyui(args):
    if (
        args.repo_id
        or args.update_trackers
        or args.update_per_file
        or args.upgrade
        or args.mine
        or args.hf_cache
        or args.dual_seed
        or args.dry_run
        or args.limit is not None
        or args.max_ram_gb is not None
    ):
        raise SeedError("--comfyui can't be combined with other seed modes")


def _check_dual_seed_only(args):
    """Refuse the flags that only --dual-seed reads when it isn't given."""
    if args.dual_seed:
        return
    if args.dry_run:
        raise SeedError("--dry-run needs --dual-seed")
    if args.limit is not None:
        raise SeedError("--limit needs --dual-seed")
    if args.max_ram_gb is not None:
        raise SeedError("--max-ram-gb needs --dual-seed")


def _run_dual_seed(args):
    if args.repo_id and args.mine:
        raise SeedError("--mine must not be combined with a repo")
    if args.repo_id:
        check_repo(args.repo_id)
    if (
        args.revision
        or args.folder
        or args.update_trackers
        or args.update_per_file
        or args.hf_cache
        or args.from_cache
        or args.upgrade
    ):
        raise SeedError(
            "--dual-seed can't be combined with a repo folder, --revision, --hf-cache, --from-cache, "
            "--update-trackers, --update-per-file or --upgrade"
        )
    from pirateface.seed import dual_seed

    dual_seed.run(args.repo_id, args.mine, args.dry_run, limit=args.limit, max_ram_gb=args.max_ram_gb)


def _run_magnet(args, target):
    """target: the magnet link that args.repo_id holds or stands for."""
    if args.revision:
        raise SeedError("--revision can't be used with a magnet or infohash")
    if args.update_trackers or args.update_per_file or args.hf_cache or args.from_cache or args.upgrade or args.mine:
        raise SeedError("a magnet or infohash can't be combined with other seed modes")
    if not args.folder:
        raise SeedError("a magnet or infohash needs a folder: pf seed <magnet> FOLDER")
    check_folder(args.folder)
    magnet.seed(target, args.folder)
    ui.star_hint()


def _run_from_cache(args):
    from pirateface.seed import from_cache

    from_cache.seed_from_cache(args.per_file, args.comfyui)


def _run_upgrade(args):
    if args.repo_id:
        upgrade.rebuild(args.repo_id)
    elif args.mine:
        upgrade.upgrade_mine()
    else:
        upgrade.switch_all()


def _run_hf_cache(args):
    from pirateface.seed import cache  # imports this module for seed_listed

    cache.seed_cache(args.per_file, hashing_threads(args.hashing_threads))


def _run_repo(args):
    if not REPO_STRICT.fullmatch(args.repo_id):
        raise SeedError(magnet.NOT_A_TARGET.format(target=args.repo_id))
    seed(
        args.repo_id,
        args.folder,
        args.revision,
        args.per_file,
        hashing_threads(args.hashing_threads),
        args.accept_terms,
        args.include_key_files,
    )


def _run_seed(args):
    """pf seed: run the one mode the flags pick. The order decides which mode wins when several are given."""
    if args.comfyui:
        _check_comfyui(args)
        args.from_cache = True  # --comfyui implies --from-cache
    _check_dual_seed_only(args)
    if args.dual_seed:
        _run_dual_seed(args)
    elif args.repo_id and (target := magnet.target_magnet(args.repo_id)):
        _run_magnet(args, target)
    elif args.update_trackers:
        update_trackers()
    elif args.update_per_file:
        update_all()
    elif args.from_cache:
        _run_from_cache(args)
    elif args.upgrade:
        _run_upgrade(args)
    elif args.hf_cache:
        _run_hf_cache(args)
    elif args.repo_id:
        _run_repo(args)
    else:
        raise SeedError(
            "pf seed needs a disk budget or a model\n"
            "  pf seed --budget 100G   pledge disk space: download and seed the files that need it most\n"
            "  pf seed --build         no disk to spare: only build missing torrents (needs your Pirate Face key)\n"
            "  pf seed author/model    seed one model\n"
            "Other modes: pf seed --help"
        )


def run(args):
    user.YES = args.yes
    try:
        if args.cmd == "submit":
            submit(args)
        else:
            _run_seed(args)
    except user.RateLimited as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(75)  # same code as package.sh, so scripts that loop over models can stop
    except (SeedError, package.LinkError) as e:
        sys.exit(f"error: {e}")
    except OSError as e:  # unreadable file, full disk, path too long: a message, not a stack trace
        hint = ""
        if os.name == "nt" and len(str(e.filename or "")) >= 260:
            hint = " (path over 260 characters: use a shorter --out, or turn on Windows long paths)"
        sys.exit(f"error: {e}{hint}")

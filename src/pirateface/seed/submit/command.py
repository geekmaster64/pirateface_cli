"""pf submit, and the half of pf seed that shares a model Pirate Face doesn't list: package, check, seed, submit."""

import sys
import time
from pathlib import Path

from pirateface._internal.atomic import write_bytes
from pirateface._internal.folders import packing_name, repo_folder
from pirateface.client import api
from pirateface.config import SEEDS
from pirateface.seed import hub, package, proofs, user
from pirateface.seed.per_file.command import seed_model
from pirateface.seed.plan import plan_folder
from pirateface.seed.submit.helpers import (
    TERMS_VERSION,
    UPGRADE,
    Answers,
    build_torrent,
    hashing_threads,
    start_seeding,
)
from pirateface.seed.submit.payload import evidence_for, print_dry_run, request_body
from pirateface.seed.submit.request import confirm_and_post, confirm_terms
from pirateface.seed.submit.validate import (
    check_client_version,
    check_hashes,
    check_submit_args,
    check_web_seed,
    choose_license,
)
from pirateface.seed.user import SeedError

__all__ = [
    "TERMS_VERSION",
    "UPGRADE",
    "Answers",
    "build_torrent",
    "check_client_version",
    "check_hashes",
    "check_web_seed",
    "choose_license",
    "confirm_and_post",
    "confirm_terms",
    "evidence_for",
    "print_dry_run",
    "request_body",
    "start_seeding",
    "submit",
    "submit_new",
]


def _submission_trackers(key):
    if not key:
        return api.TRACKERS
    for attempt in range(1, 4):
        trackers = api.trackers(key)
        if any(user.SEEDING_TRACKER.fullmatch(url) for url in trackers):
            return trackers
        if attempt < 3:
            print(
                f"Warning: could not get your Pirate Face account tracker (attempt {attempt}/3). Retrying.",
                file=sys.stderr,
            )
            time.sleep(attempt)
    print(
        "Warning: could not get your Pirate Face account tracker after 3 attempts. "
        "Continuing with public trackers. Seeding may not appear on your profile. "
        "Run pf seed --update-trackers to add your account tracker when it is available.",
        file=sys.stderr,
    )
    return trackers


def submit_new(
    repo,
    src,
    revision,
    key,
    *,
    name=None,
    out=None,
    out_here=False,
    direct=False,
    license=None,
    web_seed=None,
    dry_run=False,
    command="pf seed",
    per_file=False,
    threads=1,
    key_files=True,
):
    """Package src, check it against Hugging Face (unless direct), confirm the terms, start seeding, then submit.
    A dry run stops before the torrent client and the POST, and prints what it would send. key_files: as for
    build_torrent(). out_here: without out, use ./pirateface-NAME instead of the shared seeds folder."""
    check_client_version()
    if not direct:
        # Refuse a gated or private repo before any hashing, client add or POST: the whole flow is a
        # redistribution of Hugging Face's bytes, and a gate on Hugging Face is a gate here.
        reason = hub.gate_problem(repo, revision)
        if reason:
            raise SeedError(f"{reason}; refusing to package or submit it")
    files = None
    if not direct:
        # The name and the files are hashed into the torrent, so the commit has to be known first.
        answer, name, files = plan_folder(repo, src, revision)
        revision = answer["sha"]
    # The shared-seeds default keeps each author in their own author--model folder (seed/package.py:seeds_folder
    # applies the same name; seed_listed reuses an old <model> folder that already holds the torrent). An
    # explicit out is used as given.
    out = out or (Path.cwd() / f"pirateface-{name}" if out_here else Path(SEEDS, repo_folder(repo)))
    save_dir = out / "files"
    answers = Answers(dry_run)
    # The torrent carries this account's seeding tracker. Trackers are outside the info dict,
    # so the infohash is the same with or without a key.
    trackers = _submission_trackers(key)

    with proofs.sidecar() as blocks:
        paths, sums, data, v1, v2 = build_torrent(src, save_dir, name, trackers, blocks, threads, key_files, files)
        torrent_path = out / f"{name}.torrent"
        write_bytes(torrent_path, data, mode=0o600 if key else None)

        licenses = hub.licenses_or_fail()
        lfs = 0
        if direct:
            # Direct listing: not on Hugging Face. The revision is the torrent's v1 infohash.
            print("==> Direct listing: skipping the Hugging Face check")
            revision, hf_license = revision or v1, license or "-"
        else:
            lfs = check_hashes(repo, revision, files, sums, src, save_dir / name)
            hf_license = hub.license_id(answer.get("cardData") or {}, licenses)
            if hf_license == "-" and license:
                hf_license = license
        lic = choose_license(repo, hf_license, sums, licenses, answers)
        evidence = evidence_for(repo, revision, lic, lfs, direct, command)
        body = request_body(repo, revision, lic, evidence, sums, data, v1, v2, save_dir / name / "README.md", web_seed)

        if dry_run:
            print_dry_run(body, data, v1, v2, torrent_path, answers.skipped)
            return

        # Terms first: the swarm must not be seeded before the user accepted them.
        confirm_terms(repo, lic, paths, out)
        # Seed first: a listed magnet is only useful if someone is sharing the files.
        start_seeding(repo, data, save_dir, v1, v2, name, trackers, torrent_path, wait=True, per_file=per_file)
        confirm_and_post(repo, src, key, body, lic, paths, out, torrent_path, lambda: proofs.answer(key, data, blocks))
        if per_file:
            seed_model(data, save_dir, v1, verified=True)  # build_torrent just hashed every file


def _direct_name(args, src):
    """The torrent name of a direct listing: --name, else after the repo and --revision, else the folder's name."""
    name = args.name or (packing_name(args.repo, args.revision) if args.revision else src.name)
    if package.unportable([name]):
        raise SeedError(f"{name!r} can't be a folder name on Windows; pass --name")
    return name


def submit(args):
    """pf submit: package.sh's folder flow. Flags match package.sh."""
    check_submit_args(args)
    src = Path(args.folder).resolve()
    # submit_new() names a Hugging Face model's torrent after its commit
    name = _direct_name(args, src) if args.direct else None
    threads = hashing_threads(args.hashing_threads)
    # A dry run needs no key: without one the torrent gets only the public trackers (same infohash)
    # and the dry-run .torrent written to disk never embeds the user's private seeding tracker.
    key = None if args.dry_run else user.load_key()
    submit_new(
        args.repo,
        src,
        args.revision,
        key,
        name=name,
        out=Path(args.out) if args.out else None,
        out_here=True,
        direct=args.direct,
        license=args.license,
        web_seed=args.web_seed,
        dry_run=args.dry_run,
        command="pf submit",
        threads=threads,
        key_files=args.include_key_files,
    )

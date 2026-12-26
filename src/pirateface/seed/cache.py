"""pf seed --hf-cache: class every model in the Hugging Face cache as seed, submit or skip, then do it, asking per model."""

import enum
import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path

from pirateface._internal.folders import folder_repo
from pirateface._internal.regex import EXTRA, SHARD, WEIGHT
from pirateface._internal.skip import is_skipped_path
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import command, hub, user
from pirateface.seed.submit.command import submit_new

HOURLY_LIMIT = 200  # submissions per account per hour, enforced by the site


class PlanStatus(enum.Enum):
    """The one verdict plan_cache() draws per model: seed, submit, or skip."""

    SKIP = "skip"
    SEED = "seed"
    SUBMIT = "submit"


@dataclass(frozen=True)
class Plan:
    """One model's verdict: its status, and what the run needs to turn it into action."""

    status: PlanStatus
    repo: str
    rev: str
    snap: Path
    size: str
    why: str


def _present_size(snap, remote):
    """The total size of the repo's files that snap has, for display."""
    size = sum((snap / p).stat().st_size for p in remote if (snap / p).exists())
    return f"{size / 1e9:.1f} GB" if size >= 1e8 else f"{size / 1e6:.0f} MB"


def _missing_shards(snap, gguf):
    """How many sibling shards of the GGUF files present in snap are not there."""
    # Each shard once: every present shard of a quant names the same siblings.
    shards = {
        SHARD.sub(f"-{i:05d}-of-{m[1]}.gguf", p)
        for p in gguf
        if (m := SHARD.search(p))
        for i in range(1, int(m[1]) + 1)
    }
    return sum(not (snap / shard).exists() for shard in shards)


def _differs(local, want, is_lfs):
    """Whether a cached file is known not to be the one Hugging Face lists under the hash want."""
    # The snapshot link names the blob by its hash; huggingface_hub 2.x links that blob on to a
    # shared store under another name, so follow one level only. A real file (symlinks off, or a
    # cache that stores small files directly) has no blob name to compare: a non-LFS file is
    # small, so its bytes are checked against the git blob sha1 the way the download hook does
    # (huggingface/hook.py) -- the submit path itself only checks LFS files. A real LFS file is
    # left to that submit-path SHA-256 check, so no gigabytes are hashed here.
    if local.is_symlink():
        return local.readlink().name != want
    if is_lfs:
        return False
    h = hashlib.sha1(b"blob %d\0" % local.stat().st_size)
    with local.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest() != want


def _count_bad_and_missing(snap, remote):
    """(files that differ from Hugging Face, weight files not there) of a snapshot."""
    # A GGUF repo holds many quants: one quant here is complete when every shard of it is.
    gguf = [p for p in remote if p.endswith(".gguf") and (snap / p).exists()]
    bad, missing = 0, _missing_shards(snap, gguf)
    for p, (want, is_lfs) in remote.items():
        local = snap / p
        if local.exists():
            bad += _differs(local, want, is_lfs)
        else:
            # Weights must be here (other GGUF quants need not be); a skipped README is fine.
            missing += is_lfs and not (gguf and p.endswith(".gguf"))
    return bad, missing


def _copy_problem(snap, remote, lic, licenses):
    """Why the local copy can't be shared as it is, or None."""
    bad, missing = _count_bad_and_missing(snap, remote)
    need = hub.required_file(lic, licenses)
    if bad:
        return f"{bad} files differ from Hugging Face"
    if missing:
        return f"partial download: {missing} weight files missing"
    if need and not (snap / need).exists():
        return f"{lic} copies must include {need}; download it too"
    return None


def _has_unlisted_weight(entry, snap, remote):
    """Whether snap has a weight file that no quant of the Pirate Face entry lists."""
    return any(
        remote[p][0] not in {f["sha256"] for q in entry.get("quants") or [entry] for f in q["files"]}
        for p in remote
        if WEIGHT.search(p) and not EXTRA.search(p) and (snap / p).exists()
    )


def _site_verdict(repo, rev, snap, remote):
    """(status, why) of a good local copy, from what Pirate Face lists for the repo."""
    answer = api.lookup_soft(repo)
    if answer is None:
        return PlanStatus.SKIP, "could not reach Pirate Face"
    if answer.license_required:
        return PlanStatus.SKIP, f"on Pirate Face; accept the license terms at {API}/{repo}"
    if answer.not_listed or _has_unlisted_weight(answer.entry, snap, remote):
        absent = sum(not (snap / p).exists() for p in remote if not is_skipped_path(p))
        if absent:
            return PlanStatus.SKIP, f"partial download: {absent} files missing; a submission needs them all"
        why = "complete, not on Pirate Face yet" if answer.not_listed else "a quant Pirate Face doesn't list yet"
        return PlanStatus.SUBMIT, why
    if answer.entry.get("revision") != rev:
        return PlanStatus.SKIP, "on Pirate Face at another revision"
    if not answer.entry.get("torrent"):
        return PlanStatus.SKIP, f"on Pirate Face; accept the license terms at {API}/{repo}"
    return PlanStatus.SEED, "on Pirate Face; seed it"


def _plan_snapshot(snap, licenses, ids):
    """The Plan of one snapshot folder. ids: the license ids of licenses."""
    repo, rev, size = folder_repo(snap.parent.parent.name), snap.name, "-"

    def row(status, why):
        return Plan(status, repo, rev, snap, size, why)

    try:
        _, card, remote, gated, private = hub.model(repo, rev)
    except Exception:
        return row(PlanStatus.SKIP, "not readable on Hugging Face (gated? set HF_TOKEN)")
    size = _present_size(snap, remote)
    if private or gated:
        return row(PlanStatus.SKIP, f"{'private' if private else 'gated'} on Hugging Face")
    lic = hub.license_id(card, licenses)
    if lic not in ids and not hub.approved_license(repo, licenses):
        return row(PlanStatus.SKIP, f"license {lic}")
    if problem := _copy_problem(snap, remote, lic, licenses):
        return row(PlanStatus.SKIP, problem)
    return row(*_site_verdict(repo, rev, snap, remote))


def plan_cache():
    """One Plan per model in the Hugging Face cache: seed it, submit it, or skip it.
    The cache names large files by their SHA-256, so matching them against Hugging Face needs no hashing."""
    from huggingface_hub import constants

    cache = Path(constants.HF_HUB_CACHE)
    if not cache.is_dir():
        raise user.SeedError(f"no Hugging Face cache at {cache} (set HF_HUB_CACHE)")
    print(f"==> Checking models in {cache}")
    licenses = hub.licenses_or_fail()
    ids = hub.license_ids(licenses)
    for snap in sorted(cache.glob("models--*/snapshots/*")):
        yield _plan_snapshot(snap, licenses, ids)


def _confirmed(r):
    verb = "Seed" if r.status is PlanStatus.SEED else "Share"
    return user.YES or user.ask(f"==> {verb} {r.repo} ({r.size})? [y/N] ").lower().startswith("y")


def _share_confirmed(todo, key, per_file, threads):
    """Seed or submit each model the user says yes to; one that fails does not stop the others.
    Returns (NeedsYou errors, repos that failed, repos left for the next hour)."""
    needs, failed, later = [], [], []
    tries = 0
    for r in todo:
        if r.status is PlanStatus.SUBMIT and tries >= HOURLY_LIMIT:
            later.append(r.repo)
            continue
        print()
        if not _confirmed(r):
            continue
        try:
            if r.status is PlanStatus.SEED:
                command.seed_listed(r.repo, r.snap, key, per_file)
            else:
                tries += 1
                submit_new(r.repo, r.snap, r.rev, key, per_file=per_file, threads=threads)
        except user.RateLimited:
            later.append(r.repo)
            tries = HOURLY_LIMIT
        except user.NeedsYou as e:
            needs.append(e)
        except Exception as e:
            print(f"error: {e}\n    {r.repo} skipped; continuing", file=sys.stderr)
            failed.append(r.repo)
    return needs, failed, later


def _print_summary(needs, failed, later):
    if needs:
        print("\n==> Needs you: no torrent client could be reached for these. Nothing was submitted.")
        print("    Open each .torrent in your torrent client and save to the folder shown. Then run")
        print("    this again without -y and press Enter when each one says Seeding.")
        for e in needs:
            print(f"    {e.repo}\n        open:    {e.torrent_path}\n        save to: {e.save_dir}")
    if failed:
        print(f"\n==> Not done (see the error above each one): {' '.join(failed)}")
    if later:
        print(
            f"\n==> Next hour: Pirate Face takes {HOURLY_LIMIT} submissions an hour. Run this again then for: {' '.join(later)}"
        )


def seed_cache(per_file=False, threads=1):
    """Seed or submit every complete model in the Hugging Face cache, asking per model."""
    todo = []
    for r in plan_cache():
        print(f"    {r.status.value:<7} {r.repo:<48} {r.size:>9}  {r.why}")
        if r.status in (PlanStatus.SEED, PlanStatus.SUBMIT):
            todo.append(r)
    if not todo:
        print("\n    Nothing to seed or submit.")
        return
    _print_summary(*_share_confirmed(todo, user.load_key(), per_file, threads))

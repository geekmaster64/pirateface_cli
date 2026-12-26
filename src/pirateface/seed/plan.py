"""What goes into the torrent of a Hugging Face repo at a commit: decided here, for every pf command that packs one."""

from pathlib import Path

from pirateface import ui
from pirateface._internal.folders import packing_name, repo_folder
from pirateface._internal.regex import COMMIT_ANY
from pirateface._internal.skip import is_skipped_path, kept_files
from pirateface.seed import hub, package
from pirateface.seed.hybrid import torrent_order
from pirateface.seed.user import SeedError


def sorted_files(files):
    """Files (dicts with a "path") in torrent order, the order the torrent lists them."""
    return sorted(files, key=lambda f: torrent_order(f["path"].split("/")))


def plan(repo, commit, listed):
    """(name of the torrent, its files in torrent order). listed: a dict with "path" and "size" per file.

    WHOLE REPO OR ONE WEIGHT VERSION: listed alone decides. pf submit and pf seed give Hugging Face's full list. pf work
    and pf seed --build give the list of the lease, which the site may limit to one weight version of the repo.

    A path that can't be stored everywhere refuses the repo: without that file, or with another name for it, the
    torrent would not be the repo's."""
    files = sorted_files(kept_files(listed))
    if not files:
        raise SeedError(f"{repo}: every file is left out of the torrent; nothing to build")
    if problems := package.unportable([f["path"] for f in files]):
        raise SeedError(f"{repo} has paths a torrent can't list: {'; '.join(problems[:3])}")
    return packing_name(repo, commit), files


def _snapshot_revision(repo, src, revision):
    """revision, or without one the commit src is named after when it is a Hugging Face cache snapshot of repo."""
    snapshot = Path(src).resolve()
    if snapshot.parts[-3:-1] == (f"models--{repo_folder(repo)}", "snapshots") and COMMIT_ANY.fullmatch(snapshot.name):
        return revision or snapshot.name
    return revision


def _differences_message(repo, src, commit, found):
    more = f"\n    and {len(found) - 20} more" if len(found) > 20 else ""
    return (
        f"{src} does not hold the files of {repo} at commit {commit}:\n    "
        + "\n    ".join(found[:20])
        + f"{more}\nDownload them again, or pass --revision <commit>, the full 40-character commit ID they came from"
    )


def _fitting_commits(repo, src, revision):
    """(Hugging Face's answer, name, files) of each commit whose files src holds, newest first.
    When there is none, raises the reason why the newest commit does not fit."""
    fits, problem = [], None  # problem: why the newest commit does not fit
    for answer, listed in hub.revisions(repo, revision):
        try:
            name, files = plan(repo, answer["sha"], listed)
        except SeedError as e:
            problem = problem or f"{e}\nThat is at commit {answer['sha']}"
            continue
        if found := package.differences(src, files):
            problem = problem or _differences_message(repo, src, answer["sha"], found)
        else:
            fits.append((answer, name, files))
    if not fits:
        raise SeedError(problem)
    return fits


def _newest_largest_fit(repo, src, fits):
    """The newest of the fits with the most files; raises when those do not all pack the same files."""
    most = max(len(files) for _, _, files in fits)
    fits = [fit for fit in fits if len(fit[2]) == most]
    packs = [{(f["path"], f["size"], f["sha256"], f["blobId"]) for f in files} for _, _, files in fits]
    if differ := sorted({path for path, *_ in set.union(*packs) - set.intersection(*packs)}):
        raise SeedError(
            f"{src} fits several commits of {repo}, so pf cannot tell which one it came from:\n    "
            + "\n    ".join(answer["sha"] for answer, _, _ in fits)
            + f"\nThey differ in {', '.join(differ[:5])}. Rerun with --revision <commit>"
        )
    return fits[0]


def _require_lfs(repo, commit, files):
    if not any(f["sha256"] for f in files):
        raise SeedError(
            f"{repo} has no LFS files at commit {commit}. Pirate Face checks a model by the SHA-256 of its LFS "
            "files, so it does not accept a repo without them"
        )


def _report_extra_files(src, files):
    """Say which files of src stay out of the torrent because the commit does not have them."""
    packed = {f["path"] for f in files}
    local = (p.relative_to(src).as_posix() for p in Path(src).rglob("*") if p.is_file())
    if extra := sorted(p for p in local if p not in packed and not is_skipped_path(p)):
        print(f"    ignoring {ui.many(len(extra), 'file')} that the commit does not have, such as {extra[0]}")


def plan_folder(repo, src, revision):
    """(Hugging Face's answer about the commit, name, files) for a folder that holds the files of repo at revision.
    Without a revision: the commit of a Hugging Face cache snapshot, else the recent commit that src holds every file
    of. When src holds several: the one with the most files, as src also holds an older commit to which files were
    added. Among those the newest, only if all of them pack the same files. Stops before any hashing."""
    revision = _snapshot_revision(repo, src, revision)
    print(f"==> Comparing {src} with the files of huggingface.co/{repo}")
    answer, name, files = _newest_largest_fit(repo, src, _fitting_commits(repo, src, revision))
    _require_lfs(repo, answer["sha"], files)
    _report_extra_files(src, files)
    print(f"    commit {answer['sha']}")
    return answer, name, files

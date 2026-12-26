"""The upgrade run: rebuild, send, seed, switch."""

import base64
import re

from pirateface import ui
from pirateface.client import api
from pirateface.client.files import Unsafe, files_in
from pirateface.config import API
from pirateface.seed import hybrid, package, user
from pirateface.seed.per_file.command import seed_model
from pirateface.seed.user import SeedError

from .models import _qbittorrent
from .plan import complete_copy, listed_v1, replacement
from .report import _report_mine

_INFOHASH = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


def build_hybrid(name, folder, files, trackers):
    """(hybrid .torrent bytes, its v1 infohash, SHA-256 manifest) of files, same name and paths as the v1 torrent."""
    sums = {}  # each file's SHA-256, from the same read; must match the site's manifest
    sources = hybrid.from_folder(folder, [p.split("/") for p, _, _ in files])
    plen = hybrid.piece_length(sum(size for _, size, _ in files))
    data, new_v1, _ = hybrid.build_from(name, sources, trackers, plen, sums)
    return data, new_v1, [{"path": p, "sha256": h} for p, h in sorted(sums.items())]


def send_upgrade(key, v1, data, manifest):
    """Have Pirate Face list the hybrid in place of the v1 torrent."""
    body = {"from": v1, "torrent": base64.b64encode(data).decode(), "manifest": manifest}
    code, answer = api.upgrade(key, body)
    if code != 200:
        raise SeedError(f"Pirate Face did not take the upgrade (HTTP {code}): {answer.get('error') or answer}")


def rebuild(repo):
    key = user.load_key()
    if upgrade_one(_qbittorrent(), key, repo) is None:
        ui.layer_block([("model", "hybrid v1+v2")], "pf seed --upgrade")


def upgrade_one(qbt, key, repo, infohash=None, report=True):
    """Upgrade repo's listed v1 torrent (or the one with that infohash). Returns its per-file counts
    (seed_model's), or None when its .torrent is hybrid already; raises SeedError when it cannot be
    upgraded. report: seed_model prints its layer block; a caller summing several models prints one."""
    listed = listed_v1(repo, infohash)
    if not listed:
        return None
    old, name, v1 = listed
    entry, folder, files = complete_copy(qbt, repo, old, v1, name)
    print(f"==> Rebuilding {repo} as a hybrid torrent from {folder}")
    data, new_v1, manifest = build_hybrid(name, folder, files, api.trackers(key))
    send_upgrade(key, v1, data, manifest)
    print(f"    Listed in place of the v1 torrent: {API}/{repo}")
    if not qbt.has(new_v1):  # a rerun after the site took it
        qbt.add(data, entry["save_path"], skip_checking=True)  # every byte was just hashed
    if not entry.get("infohash_v2"):  # only v1-only entries; never drop a hybrid
        qbt.remove(entry["hash"])
    print(f"    Seeding the hybrid ({new_v1}) from the same files; the v1 torrent is out of {qbt.name}.")
    print("    Seeders of the old torrent get told to switch: pf seed --upgrade")
    return seed_model(data, entry["save_path"], new_v1, verified=True, label=repo, report=report)


def _upgrade_one_safe(qbt, key, row):
    """(result, None) or (None, problem line). One torrent's qBittorrent OSError or client request error
    must not stop the batch, so it is recorded as a problem and the loop moves on."""
    try:
        return upgrade_one(qbt, key, row["repo"], row["infohash"], report=False), None
    except Exception as e:  # one client error must not stop the rest of the batch
        return None, f"{row['repo']}: {e}"


def upgrade_mine():
    """Relist every v1 torrent this account submitted that has a complete copy in qBittorrent, in one
    command. It keeps going on the ones that fail and prints the first MAX_PROBLEMS as a list at the end.
    Safe to rerun: a torrent whose .torrent is hybrid already is skipped."""
    key = user.load_key()
    qbt = _qbittorrent()
    mine = api.my_torrents(key)
    if mine is None:
        raise SeedError(f"could not list your torrents from {API} (key rejected or site down)")
    if not mine:
        print("    You have no listed v1-only torrents to upgrade.")
        return
    print(f"==> Upgrading your {len(mine)} listed v1 torrents")
    results, problems = [], []  # results: one upgrade_one() answer per model it did not fail on
    for row in mine:
        result, problem = _upgrade_one_safe(qbt, key, row)
        if problem:
            problems.append(problem)
        else:
            results.append(result)
    upgraded = [r for r in results if r is not None]
    done, already = len(upgraded), len(results) - len(upgraded)
    _report_mine(done, already, upgraded, problems)


def switch(qbt, t, status, trackers):
    """Add the replacement on t's files (unless there already), then drop t. False if it can't be done safely."""
    new = status.get("supersededBy")
    if not isinstance(new, str) or not _INFOHASH.fullmatch(new):
        print(f"    Skipped {t['name']}: invalid replacement infohash")
        return False
    existing = {
        h.casefold() for h in (t.get("hash"), t.get("infohash_v1"), t.get("infohash_v2")) if isinstance(h, str) and h
    }
    if new.casefold() in existing or (len(new) == 64 and new[:40].casefold() in existing):
        print(f"    Skipped {t['name']}: replacement matches existing torrent")
        return False
    if not qbt.has(new):
        data = api.download(f"/api/torrents/{new}.torrent")
        if not data:
            print(f"    Skipped {t['name']}: get its replacement at {API}/{status.get('repo')}")
            return False
        try:
            files_in(data)
            tracked = package.with_trackers(data, trackers)
            name, v1, v2, _ = package.info(tracked)
        except (Unsafe, RuntimeError, KeyError, TypeError, ValueError, AttributeError):
            print(f"    Skipped {t['name']}: replacement torrent failed safety checks")
            return False
        if name != t["name"] or new.casefold() not in {h.casefold() for h in (v1, v2) if h}:
            print(f"    Skipped {t['name']}: get its replacement at {API}/{status.get('repo')}")
            return False
        qbt.add(tracked, t["save_path"])
    qbt.remove(t["hash"])
    return True


def switch_all():
    """Every v1-only Pirate Face torrent in qBittorrent that Pirate Face replaced: add the replacement on the same
    files, then drop the old one. qBittorrent checks the files against the new torrent; nothing is downloaded."""
    qbt = _qbittorrent()
    print(f"==> Switching replaced Pirate Face torrents in {qbt.name}")
    trackers = api.trackers(user.load_key())
    switched = skipped = 0
    for t in qbt.torrents():
        status = replacement(qbt, t)
        if status and switch(qbt, t, status, trackers):
            switched += 1
        elif status:
            skipped += 1
    nxt = "pf seed --update-per-file" if switched else None
    ui.layer_block([("model", f"{switched} switched, {skipped} skipped")], nxt)

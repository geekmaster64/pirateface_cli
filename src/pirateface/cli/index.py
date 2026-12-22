import sys
import time


def register(sub):
    i = sub.add_parser(
        "index",
        help="the cached magnet index: show the build it holds, mirror one, or add it to qBittorrent",
        description="The index is what lets a download start while Pirate Face is down. Mirroring fetches the "
        "index torrent's shards into the cache, and replaces any cached copy the build names differently "
        "-- by size, or by a different sha256 for the same size where a digest has been recorded. Adding "
        "puts every magnet the index holds into qBittorrent with your seeding tracker on each new one.",
    )
    modes = i.add_mutually_exclusive_group()
    modes.add_argument("--sync", action="store_true", help="mirror the index torrent's shards into the cache now")
    modes.add_argument(
        "--add",
        action="store_true",
        help="add every magnet in the index to qBittorrent, your seeding tracker on each new one (qBittorrent required)",
    )
    i.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="skip the prompt (every model downloads in full, needing a lot of disk)",
    )


def _show(module, do_sync):
    from pirateface import ui

    try:
        date = module.sync() if do_sync else module.build()
        models = module.count() if date else 0
    except Exception as e:  # no peers, no disk: say it once instead of a traceback
        print(f"could not read the index: {e}")
        return 1
    if date is None:
        print("no cached index yet: run `pf index --sync` once, while Pirate Face is reachable")
        return 1
    if module.broken():
        print("a removals list could not be read, so this copy answers nothing: run `pf index --sync`")
        return 1
    rows = [("build", date), ("models", f"{models:,}"), ("in", str(module.SHARDS))]
    if not models:
        rows.append(("next", "run `pf index --sync` if this should not be empty"))
    said = module.state()
    mirrored = module.infohash_of(said.get("magnet") or "")
    found = module.published()
    if found and mirrored and found[1] != mirrored:
        rows.append(("next", "a newer build is available: run `pf index --sync`"))
    if synced := said.get("synced"):
        rows.append(("mirrored", time.strftime("%Y-%m-%d %H:%M", time.localtime(synced))))
    # The report goes through the same writer as every other fact: one line each, labels aligned.
    ui.aligned(rows)
    return 0


def run(args):
    from pirateface.index import mirror

    if args.add:
        from pirateface.index import add
        from pirateface.seed.user import SeedError

        try:
            return add.run(args.yes)
        except SeedError as e:
            sys.exit(f"error: {e}")
    return _show(mirror, args.sync)

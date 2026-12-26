"""pf seed --dual-seed: add the Model Packing Standard v1.1 torrent alongside your 1.0 torrent, keeping both active.

The 1.1 twin (info.name = <org>--<repo>@<commit_12>) is fetched directly from Pirate Face by the 1.0 torrent's
40-char v1 infohash so piece length, pad convention, and dotfile filtering match the site's 1.1 torrent byte
for byte without re-hashing locally. Both hybrid 1.0 and v1-only 1.0 torrents are covered.

No data is copied: payload files from the 1.0 torrent are hardlinked into <save_path>/<new_name>/ on the same
filesystem (verified before writing). BEP 47 pad files (attr=p) listed in the v1.1 torrent are virtual zero
padding and are not materialized; any non-BEP-47 .pad/ entries are hardlinked from the 1.0 folder if present
or created as sparse zero-filled files. The 1.1 twin is added paused, rechecked against the hardlinked bytes,
and started only on 100% verification; the 1.0 torrent is never removed.

batch.py runs the command over many torrents and one.py handles a single one. They use targets.py (which torrents),
v11.py (the site's 1.1 .torrent), hardlinks.py (files on disk), ram.py (memory budget) and report.py (output)."""

from pirateface.seed.dual_seed.batch import run
from pirateface.seed.dual_seed.one import dual_seed_one

__all__ = ["dual_seed_one", "run"]

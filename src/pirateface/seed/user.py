"""What pf seed and pf submit ask of the user: the -y flag, prompts, the account key, and the errors they stop with."""

import contextlib
import getpass
import re
import sys

from pirateface._internal.key import KEY_FILE, read_key
from pirateface.client import api
from pirateface.config import API, MAX_UPLOAD_BYTES, TORRENT_OVERSIZE_MESSAGE
from pirateface.seed import clients

YES = False  # -y: never prompt. Set by command.run and restore.run.


class SeedError(Exception):
    pass


class RateLimited(SeedError):
    pass


class NeedsYou(SeedError):
    """-y and no torrent client: nothing was submitted; the user has to open the .torrent."""

    def __init__(self, repo, torrent_path, save_dir):
        super().__init__(f"no torrent client answered. {clients.HELP}")
        self.repo, self.torrent_path, self.save_dir = repo, torrent_path, save_dir


def ask(prompt, hidden=False):
    if YES:
        raise SeedError(f"needs an answer to {prompt.strip()!r}; rerun without -y")
    if not sys.stdin.isatty():
        raise SeedError("no terminal for prompts (agents: pass -y with the user's OK)")
    return (getpass.getpass if hidden else input)(prompt).strip()


def load_key():
    """Account key from /settings, saved for next time."""
    key = read_key()
    if key:
        return key
    if YES:
        raise SeedError(f"set PIRATEFACE_KEY (from {API}/settings)")
    print(f"\n==> Your Pirate Face key: {API}/settings -> Community torrent key")
    key = ask("    Paste it (hidden): ", hidden=True)
    if not key.startswith("pfct_"):
        raise SeedError("that doesn't look like a Pirate Face key (starts with pfct_)")
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    # The key is a credential: the dir is created owner-only when the CLI creates it, and the file is
    # forced to 0600 on every write (a pre-existing loose-mode file must not keep it). chmod is a no-op
    # on Windows (the umask is not honored there), as the rest of the code relies on.
    with contextlib.suppress(OSError):
        KEY_FILE.parent.chmod(0o700)
    KEY_FILE.touch(mode=0o600)
    KEY_FILE.write_text(key + "\n")
    with contextlib.suppress(OSError):
        KEY_FILE.chmod(0o600)
    print(f"    Saved to {KEY_FILE}")
    return key


SEEDING_TRACKER = re.compile(r"^https?://[^ ]+:6970/[^ ]+/announce$")


def seeding_tracker():
    """This account's keyed seeding tracker (the :6970 URL /api/trackers returns last), or None when
    there is no saved key or the site did not answer. Trackers are outside the info dict, so adding one
    never changes an infohash or re-downloads anything."""
    key = read_key()
    if not key:
        return None
    try:
        mine = api.trackers(key)[-1]
    except Exception:
        return None
    return mine if SEEDING_TRACKER.fullmatch(mine) else None


def seeding_tracker_or_fail():
    """seeding_tracker(), or the one SeedError that names where it comes from. The single place that turns a
    missing tracker into a fatal error, so pf seed --update-trackers and pf index --add cannot drift apart."""
    mine = seeding_tracker()
    if not mine:
        raise SeedError(f"could not get your seeding tracker from {API}/api/trackers (key rejected or site down)")
    return mine


def torrent_oversize(size):
    """Shared upload limit for pf work, pf submit and pf restore."""
    return size > MAX_UPLOAD_BYTES


def torrent_size_or_fail(data):
    """Reject an oversized torrent in pf submit."""
    if torrent_oversize(len(data)):
        raise SeedError(TORRENT_OVERSIZE_MESSAGE)

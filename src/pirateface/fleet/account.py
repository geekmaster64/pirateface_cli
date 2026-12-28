"""The account's own tracker, which counts seeding, on every torrent a Smart Seeding node has open."""

import contextlib
import threading
import time

from pirateface._internal.key import read_key
from pirateface.client.torrent.session import _get_session
from pirateface.seed.user import SEEDING_TRACKER, seeding_tracker

CHECK_SECONDS = 5  # how soon a torrent opened later gets the tracker
RETRY_SECONDS = 5 * 60  # the site answers the same for a bad key and for its own brief failure: always ask again


def announce_everywhere():
    """libtorrent announces only to the first tier that answers, and the account's tracker is on the last one."""
    _get_session().apply_settings({"announce_to_all_tiers": True, "announce_to_all_trackers": True})


def start(*groups):
    """Keep the account's tracker on every open torrent in each group. A torrent put into one of them later is
    picked up on the next pass. Without a key nothing changes. The URL is a credential: it is never printed or saved."""
    if read_key():
        _get_session()  # opened here, so the thread below never opens a second one
        threading.Thread(target=_follow, args=groups, daemon=True).start()


def _follow(*groups):
    warned = False
    while not (url := seeding_tracker()):
        if not warned:
            print(
                "[pirateface] smart-seed: no account tracker from Pirate Face, so no seeding points yet; asking again",
                flush=True,
            )
        warned = True
        time.sleep(RETRY_SECONDS)
    print("[pirateface] smart-seed: seeding counts on your account", flush=True)
    announce_everywhere()  # not before: a model built under another account still has that account's tracker
    while True:
        for group in groups:
            for handle in group.copy().values():
                with contextlib.suppress(Exception):  # removed meanwhile, or its trackers cannot be read
                    _add(handle, url)
        time.sleep(CHECK_SECONDS)


def _add(handle, url):
    trackers = handle.trackers()
    if any(SEEDING_TRACKER.fullmatch(t["url"]) and t["url"] != url for t in trackers):  # built under another account
        trackers = [t for t in trackers if not SEEDING_TRACKER.fullmatch(t["url"])]
        handle.replace_trackers(trackers)
    if all(t["url"] != url for t in trackers):
        handle.add_tracker({"url": url, "tier": max((t["tier"] for t in trackers), default=-1) + 1})

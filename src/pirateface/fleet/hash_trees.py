"""Keeps libtorrent's memory small on torrents whose .torrent has no `piece layers`.

libtorrent asks its peers for the piece hashes of every file of such a torrent, also of files that are not wanted, and
keeps a whole hash tree for each: gigabytes for a large model, within seconds. No setting stops that. Added again with
the hashes it has by then, the torrent needs 32 bytes for a piece and asks for them no more."""

import contextlib
import ctypes
import os
import sys
import threading
import time
from pathlib import Path

import libtorrent as lt

from pirateface._internal.atomic import write_bytes
from pirateface.client import alerts
from pirateface.client.torrent.session import _get_session, apply_torrent_flags
from pirateface.client.torrent.state import CACHE_DIR
from pirateface.magnet import _CHECKING

LIMIT = 384 << 20  # bytes the process may grow by before the torrents that got hashes are added again
WORTH = 32 << 20  # a torrent with less to give back is left alone
CHECK_SECONDS = 0.1  # peers on a fast line fill a gigabyte in a second
STEP = 16 << 20  # bytes the process grows by within a second when trees are built
TREE_RATE = 1 << 30  # bytes of trees a second: what a torrent receives is held to that while hashes come in
FULL_RATE = 256 << 20  # bytes a second: from here on a torrent is not held back at all
ANSWER_SECONDS = 5  # a peer that was asked for hashes answers by then
QUIET_SECONDS = 10  # no trees built for this long: what is below LIMIT goes too
TURN_SECONDS = 600  # the longest a torrent that learns its hashes keeps the next one waiting
M_MMAP_THRESHOLD = -3


def _memory():
    """Bytes of memory this process has for itself, files not counted; 0 when the system does not say."""
    with contextlib.suppress(Exception):
        if sys.platform == "win32":
            sizes = (ctypes.c_size_t * 10)()  # PROCESS_MEMORY_COUNTERS_EX; PrivateUsage is its last field
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            process = ctypes.c_void_p(kernel32.GetCurrentProcess())
            return sizes[9] if kernel32.K32GetProcessMemoryInfo(process, sizes, ctypes.sizeof(sizes)) else 0
        if sys.platform == "darwin":
            sizes = (ctypes.c_size_t * 4)()  # malloc_statistics_t; size_in_use, since macOS keeps what is freed
            ctypes.CDLL(None).malloc_zone_statistics(None, sizes)
            return sizes[1]
        resident, shared = Path("/proc/self/statm").read_text().split()[1:3]
        return (int(resident) - int(shared)) * os.sysconf("SC_PAGE_SIZE")
    return 0


class Handle:
    """A torrent handle that stays valid while its torrent is removed and added again."""

    reopen_failed = False

    def __init__(self, atp):
        self.lock, self.factor, self.complete = threading.RLock(), None, False
        self.patience, self.rate = QUIET_SECONDS, 0
        self.unfinished = False  # whether the last look left trees that miss hashes
        self.asked = False  # whether peers were ever asked for hashes
        self.turn = None  # when its download began to learn the hashes; None again once that has ended
        self.infohash = None  # the torrent's own id, for a handle whose dict key is not that id
        ti = getattr(atp, "ti", None)
        if ti is not None:
            self.infohash = str(ti.info_hashes().get_best())
            self.examine(atp)
        self.open(atp)

    def examine(self, atp):
        """Read which trees peers could make libtorrent build. Without many of them there is nothing to watch."""
        trees = _missing_trees(atp)
        self.complete = sum(tree for tree, _ in trees) < WORTH
        self.factor = max((tree // reply for tree, reply in trees), default=1)  # bytes of trees a byte of hashes makes
        self.rate = 0 if self.complete else self.slowest()  # until it is clear that no peer can be asked

    def take_turn(self):
        self.turn = self.changed = time.monotonic()

    def learning(self):
        """Whether the next torrent has to wait: this one is being downloaded, and trees may still be built for it."""
        now = time.monotonic()
        return (
            not self.complete
            and self.turn is not None
            and now - self.changed < QUIET_SECONDS
            and now - self.turn < TURN_SECONDS
        )

    def slowest(self):
        return max(TREE_RATE // self.factor, 16384)

    def open(self, atp):
        atp.download_limit = self.rate or -1
        self.raw = _get_session().add_torrent(apply_torrent_flags(atp))
        self.counted = 0  # bytes received that are not payload
        self.recent = self.received = 0  # the same, since the last step in memory and since the last look
        self.changed = self.raised = time.monotonic()
        self.peered = float("-inf")  # when it last had a peer that can send hashes
        self.built = 0  # bytes of the hash trees it had at the last check

    def may_get_hashes(self):
        """Whether a peer is, or just was, connected. The requests are counted for the whole session, and a web seed
        never answers one: its HTTP headers are not hashes."""
        if _has_peers(self.raw):
            self.peered = time.monotonic()
        return time.monotonic() - self.peered < ANSWER_SECONDS

    def count(self, asked):
        """Add up what came that may be hashes; asked: whether peers were asked for any."""
        with self.lock:
            status = self.raw.status(0)
            if not status.has_metadata or status.state in _CHECKING:
                return
            if self.factor is None:  # added from a magnet
                atp = lt.add_torrent_params()
                atp.ti = self.raw.torrent_file()
                self.examine(atp)
                self.raw.set_download_limit(self.rate or -1)
            counted = status.total_download - status.total_payload_download
            if asked and self.may_get_hashes():
                if not self.asked:  # many peers may answer at once
                    self.asked = True
                    self.limit(self.slowest())
                self.recent += max(counted - self.counted, 0)
                self.received += max(counted - self.counted, 0)
            self.counted = counted

    def slow_down(self):
        with self.lock:
            self.changed = self.raised = time.monotonic()
            self.limit(max(self.rate // 2, self.slowest()))

    def speed_up(self):
        with self.lock:
            self.raised = time.monotonic()
            self.limit(self.rate * 2 if self.asked and self.rate < FULL_RATE else 0)

    def limit(self, rate):
        """Hold what the torrent receives to a rate; 0: not at all."""
        if rate != self.rate:
            self.rate = rate
            self.raw.set_download_limit(rate or -1)

    def __getattr__(self, name):
        def call(*args, **kwargs):
            with self.lock:
                return getattr(self.raw, name)(*args, **kwargs)

        return call


def add(atp):
    return Handle(atp)


def remove(handle, *options):
    with handle.lock:
        handle.complete = True  # nothing to watch any more
        _get_session().remove_torrent(handle.raw, *options)


def add_metadata(handle, atp):
    """Replace a torrent added from its magnet, which has no file list yet, with atp, which has its .torrent. Without
    a file list nothing was downloaded or checked, so there is nothing to carry over. atp keeps its own flags:
    default_dont_download counts only when a torrent is added, and the old torrent's flags() no longer show it.
    Returns whether it was replaced: False when peers sent the file list while atp was in flight, so the handle is
    left as it is."""
    with handle.lock:
        if handle.raw.status().has_metadata:
            return False
        handle.examine(atp)
        _get_session().remove_torrent(handle.raw)
        handle.open(atp)
    return True


class ReopenError(Exception):
    """The previous handle was removed, but no replacement was added."""


def _add_again(handle, atp):
    """Replace the torrent in the session; what it had downloaded is in atp. Call with the handle's lock."""
    atp.flags = handle.raw.flags()
    if atp.ti is None:  # libtorrent consumed this flag on first add, before the file list arrived
        atp.flags |= lt.torrent_flags.default_dont_download
    _get_session().remove_torrent(handle.raw)
    try:
        handle.open(atp)
    except (OSError, RuntimeError) as e:
        handle.reopen_failed = True  # a cancelled fetch never sees the worker's exception
        raise ReopenError(str(e)) from e


def look_for_peers(handle, priorities=None):
    """Add a torrent again that waited for its turn: its peers left, and libtorrent would try them again only a
    minute later. An empty list requests just the metadata. None keeps the previous selection."""
    with handle.lock:
        if data := alerts.resume_data(handle.raw):
            atp = lt.read_resume_data(data)
            atp.ti = handle.raw.torrent_file()
            if priorities is not None and atp.ti is not None:
                priorities = list(priorities)  # a cancelled fetch can clear its queued selection
                if not priorities:
                    return  # the file list arrived while libtorrent saved its resume data
                # File priorities change asynchronously. The snapshot can still hold the previous selection.
                atp.file_priorities = priorities
                atp.piece_priorities = []  # derive these from the new files, too
            # As at first. One that knows its hashes by now is not watched any more: nothing would lift the limit.
            handle.rate = 0 if handle.complete or not handle.factor else handle.slowest()
            _add_again(handle, atp)


def _saved(infohash):
    return CACHE_DIR / "piece-layers" / infohash


def with_layers(data, infohash):
    """The .torrent with the piece layers an earlier run learned from peers, when it has none of its own."""
    with contextlib.suppress(OSError, RuntimeError, AttributeError, TypeError):
        torrent = lt.bdecode(data)
        if b"piece layers" not in torrent:
            known = lt.bencode(torrent | {b"piece layers": lt.bdecode(_saved(infohash).read_bytes())})
            lt.torrent_info(known)  # raises when a hash is wrong
            return known
    return data


def _tree_bytes(size):
    leaves = 1
    while leaves * 16384 < size:
        leaves *= 2
    return 64 * leaves


def _layered(ti):
    """(index, root, size) of the files that have a piece layer."""
    fs = ti.files()
    for i in range(fs.num_files()):
        pad = fs.file_flags(i) & lt.file_storage.flag_pad_file
        if ti.info_hashes().has_v2() and not pad and fs.file_size(i) > ti.piece_length():
            yield i, fs.root(i).to_bytes(), fs.file_size(i)


def _missing_trees(atp):
    """(bytes of its hash tree, bytes of hashes a peer sends at a time) of each file whose piece hashes are missing."""
    layers = {}
    with contextlib.suppress(RuntimeError):  # a v2-only torrent without them, which it cannot write
        # Only create_torrent shows the layers that a loaded .torrent brought.
        layers = lt.create_torrent(atp.ti).generate().get(b"piece layers", {})
    return [
        (_tree_bytes(size), min(32 * -(-size // atp.ti.piece_length()), 16384))  # 512 hashes at a time
        for _, root, size in _layered(atp.ti)
        if root not in layers
    ]


def must_learn(atp):
    """Whether peers will make libtorrent build large trees. A magnet does not tell, so it counts as one that does."""
    return atp.ti is None or sum(tree for tree, _ in _missing_trees(atp)) >= WORTH


def _layer(tree, size, piece_length):
    """The piece hashes of a file in a tree as libtorrent saves it: every node it knows, from the root down, and a bit
    for each node there is. None when one is missing, b"" when it has the hash of every block instead."""
    leaves, pieces = _tree_bytes(size) // 64, -(-size // piece_length)
    first, last = leaves * 16384 // piece_length - 1, leaves - 1  # of the layer's nodes, of all nodes above the blocks
    mask = tree.get(b"mask", b"")
    bits, count = int.from_bytes(mask), len(mask) * 8

    def known(start, end):
        return (bits >> (count - end) & ((1 << (end - start)) - 1)).bit_count()

    blocks = -(-size // 16384)
    if count < last + blocks:
        return None
    if known(first, first + pieces) == pieces:
        start = known(0, first) * 32
        return tree[b"hashes"][start : start + pieces * 32]
    return b"" if known(last, last + blocks) == blocks else None


class Watch:
    """Follows the memory of the process. While it grows because peers send hashes, the torrents that get them may
    receive less, down to TREE_RATE; once it has grown by LIMIT, they are added again."""

    def __init__(self):
        self.asked, self.asked_at = 0, float("-inf")  # requests for hashes so far, and when the last one was seen
        self.base = self.mark = _memory()  # without the trees; at the last step
        self.marked = time.monotonic()

    def look(self, pending):
        """pending: {infohash: handle} of the torrents whose hashes are not all known."""
        now, memory, handles = time.monotonic(), _memory(), pending.values()
        asked = alerts.hash_requests(_get_session())
        if asked != self.asked:
            self.asked, self.asked_at = asked, now
        for handle in handles:
            handle.count(now - self.asked_at < ANSWER_SECONDS)
        self.base, self.mark = min(self.base, memory), min(self.mark, memory)
        step = memory - self.mark
        if step >= STEP or now - self.marked > 1:
            self.mark, self.marked = memory, now
            for handle in handles:
                if step >= STEP and handle.recent * (handle.factor or 0) * 2 >= step and _trees_grew(handle):
                    handle.slow_down()
                handle.recent = 0
        for handle in handles:
            if handle.rate and now - handle.raised > 1:
                handle.speed_up()
        self.shrink_one(pending, memory - self.base >= LIMIT)

    def shrink_one(self, pending, full):
        for infohash, handle in sorted(pending.items(), key=lambda item: -item[1].received * (item[1].factor or 0)):
            quiet = time.monotonic() - handle.changed > handle.patience
            grown = handle.received * (handle.factor or 0) >= WORTH
            if (grown and full) or (quiet and (grown or handle.unfinished)):
                shrink(infohash, handle, quiet)
                self.base = self.mark = _memory()
                return  # one at a time: the others are still filling up
        if full:  # by something else
            self.base = _memory()


def _has_peers(raw):
    with contextlib.suppress(Exception):
        return any(peer.connection_type == lt.peer_info.standard_bittorrent for peer in raw.get_peer_info())
    return True  # not known: count what comes


def _trees_grew(handle):
    """Whether libtorrent built hash trees for this torrent since the last check. Other messages of its peers look the
    same in the byte counts, and downloads make the process grow too. The resume data has only the hashes that are
    known, so it is small even when the trees are not. True when it cannot be read."""
    with contextlib.suppress(Exception), handle.lock:
        raw, before = handle.raw, handle.built
        layered = list(_layered(raw.torrent_file()))
        raw.set_download_limit(handle.slowest())  # in case they are being built right now
        try:
            trees = lt.bdecode(alerts.resume_data(raw, timeout=2))[b"trees"]
        finally:
            raw.set_download_limit(handle.rate or -1)
        handle.built = sum(_tree_bytes(size) for i, _, size in layered if len(trees[i][b"hashes"]) > 32)  # its root
        return handle.built > before
    return True


def shrink(infohash, handle, quiet):
    """Add a torrent again without the trees of files nobody asked for, when that is worth it. quiet: no more hashes
    are coming, so trees that miss some go too, and the hashes they have with them."""
    with handle.lock:
        raw, rate = handle.raw, handle.rate
        raw.set_download_limit(1024)  # next to nothing comes in meanwhile, and the peers stay
        try:
            return _swap(infohash, handle, quiet)
        finally:
            if handle.raw is raw:
                handle.rate = 0 if handle.complete else rate
                raw.set_download_limit(handle.rate or -1)
            _libc("malloc_trim", 0)


def _swap(infohash, handle, quiet):
    """Add the torrent again without its spare trees when they are WORTH it. Returns the bytes given back."""
    handle.received = 0
    raw = handle.raw
    ti, data = raw.torrent_file(), alerts.resume_data(raw)
    if not data:
        return 0
    params, info = lt.bdecode(data), lt.bdecode(ti.info_section())
    trees = params.get(b"trees") or []
    if len(trees) < ti.files().num_files():
        return 0
    layers, complete = _known_layers(ti, trees)
    if complete:
        with contextlib.suppress(OSError):  # not saved: the next start asks the peers again
            write_bytes(_saved(infohash), lt.bencode(layers))
    spare = _drop_spare_trees(handle, ti, trees, layers, quiet)
    if quiet:
        _stop_waiting(handle)
    if spare >= WORTH:
        atp = lt.read_resume_data(lt.bencode(params))
        atp.ti = lt.torrent_info(lt.bencode({b"info": info, b"piece layers": layers}))
        handle.rate = 0 if complete else handle.slowest()
        _add_again(handle, atp)
    handle.complete = complete
    return spare if spare >= WORTH else 0


def _known_layers(ti, trees):
    """({root: piece hashes} of the files whose trees have them all, whether no file misses any)."""
    layers = {root: _layer(trees[i], size, ti.piece_length()) for i, root, size in _layered(ti)}
    return {root: layer for root, layer in layers.items() if layer}, None not in layers.values()


def _drop_spare_trees(handle, ti, trees, layers, quiet):
    """Empty, in trees, those of files nobody asked for; ones that miss hashes only when quiet. Returns the bytes
    they took, and leaves in handle.unfinished whether any missed hashes."""
    wanted = [any(pair) for pair in zip(handle.raw.get_file_priorities(), handle.raw.file_progress(), strict=True)]
    spare, handle.unfinished = 0, False
    for i, root, size in _layered(ti):
        if wanted[i] or len(trees[i][b"hashes"]) <= len(layers.get(root, b"")):
            continue
        if root in layers or quiet:
            trees[i] = {b"hashes": b""}
            spare += _tree_bytes(size)
        if root not in layers:
            handle.unfinished = True
    return spare


def _stop_waiting(handle):
    """Give up on missing hashes for now: a peer may never have the rest, or have sent no hashes at all."""
    handle.unfinished, handle.patience = False, min(handle.patience * 2, 600)
    handle.changed = time.monotonic()


def _libc(name, *args):
    """Tell glibc to give freed memory back to the system; it keeps most of it otherwise. Nothing elsewhere."""
    with contextlib.suppress(AttributeError, OSError, TypeError):
        getattr(ctypes.CDLL(None), name)(*args)


def watch(*groups):
    """Watch every handle dict. A per-file swarm is added after this thread starts, into its own dict."""
    _libc("mallopt", M_MMAP_THRESHOLD, 1 << 20)
    threading.Thread(target=_watch, args=(groups,), daemon=True).start()


def _pending(groups):
    """The torrents still building hash trees. A model's key is its infohash. A per-file swarm's key is
    (model infohash, path), so the id saved with its piece layers is the swarm's own infohash."""
    pending = {}
    for group in groups:
        for key, handle in group.copy().items():
            if handle.complete or not handle.is_valid():
                continue
            identity = key if isinstance(key, str) else getattr(handle, "infohash", None)
            if identity:
                pending[identity] = handle
    return pending


def _watch(groups):
    watch, never = Watch(), threading.Event()
    while not never.wait(CHECK_SECONDS):
        with contextlib.suppress(Exception):  # a torrent removed meanwhile, or the session is closing
            if pending := _pending(groups):
                watch.look(pending)

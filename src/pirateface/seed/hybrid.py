"""Hybrid (BitTorrent v1 + v2, BEP 52) torrents in pure Python, laid out the way libtorrent's create_torrent does.

Layout rules libtorrent follows, and so this does:
- Files sorted by path (bytewise per component). Multi-file torrents get a BEP 47 pad file after every
  file that doesn't end on a piece boundary, including the last, so every file starts on a new piece.
  A pad is named `.pad/<n>-<length>`, n counting from 1. BEP 47 recommends the bare `.pad/<length>`,
  but two files needing the same padding would then share a path, and Transmission rejects a torrent
  with duplicate paths (it logs `duplicate path [.pad/135008]`, the add fails with `unrecognized
  info`); libtorrent 2.1.1 accepts and seeds the same torrent. Pad names are the one difference from
  libtorrent's `info` dictionary, whose create_torrent always writes the bare form; the v1 piece
  hashes are the same either way. A top-level `.pad` folder in the source is not listed, so a rebuild of
  an already-seeded folder produces the same torrent again instead of one that lists pad bytes.
- v2: each file has its own merkle tree of 16 KiB blocks. A file larger than one piece is padded to whole
  pieces (the last piece's leaves padded with zero hashes up to blocks-per-piece) and its piece layer is
  stored in "piece layers". A file of one piece or less hashes only its own blocks. Empty files have no root.
"""

import hashlib
import tempfile
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from threading import Event

BLOCK = 16384
READ = 4 << 20  # bytes per read in parallel hashing
ZERO = bytes(32)
MIN_EXP, MAX_EXP, TARGET_PIECES = 18, 26, 2000
# 57k pieces x (20 B v1 + 32 B v2) is about 3 MB, the site's .torrent upload limit.
MAX_PIECES = 57_000


def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(x[k]) for k in sorted(x, key=_key)) + b"e"


def _key(k):
    return k.encode() if isinstance(k, str) else k


def piece_length(total_size):
    """About 2000 pieces, 256 KiB to 64 MiB; 128 MiB beyond ~3.8 TB and 256 MiB beyond ~7.6 TB, which keeps
    the .torrent under 3 MB up to ~15.3 TB. Above that the count still exceeds MAX_PIECES and the upload guard trips."""
    exp = MIN_EXP
    while exp < MAX_EXP and total_size / (1 << exp) > TARGET_PIECES:
        exp += 1
    while total_size / (1 << exp) > MAX_PIECES and exp < MAX_EXP + 2:
        exp += 1
    return 1 << exp


def blocks_per_piece(plen):
    """How many 16 KiB blocks make up one piece."""
    return plen // BLOCK


def encoded_size(name, files, trackers):
    """The hybrid torrent's length, before any file is read.

    Piece hashes are fixed width. A multi-piece file owns one piece-layer entry, keyed by its pieces
    root. Files with a known SHA-256 get a distinct placeholder root per digest, so same-sized files of
    different content count separately while identical content shares one entry. An unknown SHA-256
    reuses a known root of its size, or one size-based root when none is known, so it never adds an
    entry. The length is exact when every multi-piece file has a known SHA-256, otherwise a lower bound.
    A job is refused only when this bound is already over the upload limit.
    files: mappings with "path", "size" and optionally "sha256" (a string, or null/absent), in any order.
    """
    ordered = sorted(files, key=lambda f: torrent_order(f["path"].split("/")))
    total = sum(f["size"] for f in ordered)
    plen = piece_length(total)
    padded = len(ordered) > 1
    tree, listed, layers = {}, [], {}
    known = {}
    for item in ordered:
        size, sha = item["size"], item.get("sha256")
        if size > plen and isinstance(sha, str) and sha:
            known.setdefault(size, {}).setdefault(sha, _sized_root(size, sha))
    pad_index = pieces = 0
    for item in ordered:
        size, parts = item["size"], item["path"].split("/")
        sha = item.get("sha256")
        if size > plen and not (isinstance(sha, str) and sha) and size in known:
            root = next(iter(known[size].values()))
        else:
            root = _sized_root(size, sha)
        root, layer = _sized_hashes(size, plen, root)
        pad_index = _file_entries(listed, tree, layers, parts, size, root, layer, plen, pad_index, padded)
        if size:
            pieces += -(-size // plen)  # one v1 hash per piece, including a short last piece
    data, _, _ = _encode(name, trackers, plen, tree, listed, layers, b"\x00" * (20 * pieces))
    return len(data)


def _sized_root(size, sha):
    """A 32-byte placeholder pieces root: one per distinct known SHA-256, else one per size."""
    if isinstance(sha, str) and sha:
        return hashlib.sha256(f"{size}:{sha}".encode()).digest()
    return size.to_bytes(32, "big")


def _sized_hashes(size, plen, root):
    """A pieces root and piece layer of the width this file will have. The caller's placeholder root
    keys the piece layer, so identical content shares one entry. Only the length of the layer is encoded."""
    if not size:
        return b"", b""
    if size <= plen:
        return root, b""  # a file of one piece or less stores a root and no piece layer
    return root, b"\x00" * (32 * -(-size // plen))


def ceil_blocks(size):
    """How many 16 KiB blocks hold size bytes (a partial block counts)."""
    return -(-size // BLOCK)


def _merkle_levels(layer, pad, width):
    """The block-hash tree over layer, padded to width (a power of two): leaves first."""
    layer = layer + [pad] * (width - len(layer))
    levels = [layer]
    while len(layer) > 1:
        layer = [hashlib.sha256(layer[i] + layer[i + 1]).digest() for i in range(0, len(layer), 2)]
        levels.append(layer)
    return levels


def _merkle(layer, pad):
    """Pad the layer to a power of two, then hash pairs up to the root."""
    n = 1
    while n < len(layer):
        n *= 2
    return _merkle_levels(layer, pad, n)[-1][0]


class _V1Pieces:
    """SHA-1 of every piece across the concatenated files and pad files."""

    def __init__(self, plen):
        self.plen, self.done, self.hash, self.filled = plen, [], hashlib.sha1(), 0

    def add(self, data):
        view = memoryview(data)
        while view:
            take = min(len(view), self.plen - self.filled)
            self.hash.update(view[:take])
            self.filled += take
            view = view[take:]
            if self.filled == self.plen:
                self.done.append(self.hash.digest())
                self.hash, self.filled = hashlib.sha1(), 0

    def finish(self):
        if self.filled:
            self.done.append(self.hash.digest())
        return b"".join(self.done)


def torrent_order(parts):
    """Sort key putting paths (lists of components) in torrent order: bytewise per component."""
    return [s.encode() for s in parts]


def from_folder(root, paths):
    """build_from() sources for the files paths (lists of components) under root, in torrent order."""
    return [(p, lambda p=p: Path(root).joinpath(*p).open("rb")) for p in sorted(paths, key=torrent_order)]


def build(root, trackers, paths, plen=None, sums=None, blocks=None, *, threads=1):
    """Hybrid torrent of the folder root (its name is the torrent's name). Returns (bytes, v1 hex, v2 hex).
    paths: the files to pack, relative POSIX paths. The folder is never walked for them: it may hold files the
    stage step refused, which must never be hashed or published into the torrent.
    sums: a dict to fill with each file's SHA-256, read in the same pass. blocks, threads: as for build_from()."""
    root = Path(root)
    paths = [p.split("/") for p in paths]
    if not paths:
        raise ValueError("no files to put in the torrent")
    if plen is None:
        plen = piece_length(sum(root.joinpath(*p).stat().st_size for p in paths))
    return build_from(root.absolute().name, from_folder(root, paths), trackers, plen, sums, blocks, threads=threads)


def _hash_file(path, opener, *, partial, per_piece, plen, piece_pad, v1, blocks, sums, on_piece, first):
    """Fresh-hash one file from opener(): stream its BLOCK reads, hash every block, and return (size, root, layer).

    partial: the saved offset, v1 hashes and v2 roots of an interrupted file. When it names this path, the saved
    pieces and roots are restored into v1.done/piece_roots before the stream is opened. ``first`` is the number
    of v1 pieces in v1.done before this file started (captured by the caller), which the on_piece callback slices
    from. blocks: a proofs.BlockHashes that keeps every block hash. sums: a dict to fill with the file's SHA-256.
    on_piece: called at each piece boundary with the stream so far; the caller owns the stream's resumable hash.
    """
    size = 0
    leaves, piece_roots = [], []
    if partial and partial["path"] == path:
        size = partial["offset"]
        pieces = bytes.fromhex(partial["v1"])
        v1.done.extend(pieces[i : i + 20] for i in range(0, len(pieces), 20))
        roots = bytes.fromhex(partial["roots"])
        piece_roots = [roots[i : i + 32] for i in range(0, len(roots), 32)]
    whole = hashlib.sha256() if sums is not None else None
    if blocks is not None:
        blocks.begin(path)
    with opener() as f:
        while block := f.read(BLOCK):
            size += len(block)
            v1.add(block)
            if whole:
                whole.update(block)
            leaves.append(hashlib.sha256(block).digest())
            if blocks is not None:
                blocks.add(leaves[-1])
            if len(leaves) == per_piece:
                piece_roots.append(_merkle(leaves, ZERO))
                leaves = []
                if on_piece:
                    on_piece(path, size, b"".join(v1.done[first:]), b"".join(piece_roots), f)
    if whole:
        sums[path] = whole.hexdigest()
    root, layer = _file_v2(size, leaves, piece_roots, per_piece, plen, piece_pad)
    return size, root, layer


def _file_v2(size, leaves, piece_roots, per_piece, plen, piece_pad):
    """One file's (pieces root, piece layer) from its streamed state: a file longer than one piece pads its
    last piece to whole blocks for the root and stores its piece layer, else it hashes only its own blocks."""
    if size > plen:
        if leaves:
            piece_roots.append(_merkle(leaves + [ZERO] * (per_piece - len(leaves)), ZERO))
        return _merkle(piece_roots, piece_pad), b"".join(piece_roots)
    if size:
        return (piece_roots[0] if piece_roots else _merkle(leaves, ZERO)), b""
    return b"", b""


def _hash_file_parallel(opener, *, per_piece, plen, piece_pad, padded, keep_sums, keep_blocks, stop):
    """Hash one file with no shared state, so files can be hashed concurrently: reads READ bytes at a time
    into per-file v1 piece hashes, 16 KiB leaves, an optional whole-file SHA-256 and an optional
    file of block hashes (a TemporaryFile the caller consumes and closes, or this function on error).

    BEP 47 padding aligns every file to a piece boundary in a multi-file torrent, so this file's v1 pieces
    are complete on their own: its zero pad folds into the last piece, fed in BLOCK-sized chunks so many
    concurrent pads do not each allocate a whole piece of zeros. Returns
    (size, root, layer, v1 piece hashes, whole-file hex or None, block-hash file or None).
    """
    size, leaves, piece_roots, carry = 0, [], [], b""
    v1 = _V1Pieces(plen)
    whole = hashlib.sha256() if keep_sums else None
    block_file = tempfile.TemporaryFile(prefix="pf-blocks-") if keep_blocks else None  # noqa: SIM115  # closed by caller, or the except below

    def add_leaves(digests):
        nonlocal leaves
        if block_file:
            block_file.write(b"".join(digests))
        for digest in digests:
            leaves.append(digest)
            if len(leaves) == per_piece:
                piece_roots.append(_merkle(leaves, ZERO))
                leaves = []

    try:
        with opener() as f:
            while chunk := f.read(READ):
                if stop.is_set():
                    raise CancelledError
                size += len(chunk)
                v1.add(chunk)
                if whole:
                    whole.update(chunk)
                chunk = memoryview(carry + chunk if carry else chunk)  # carry: the last chunk's partial block
                end = len(chunk) - len(chunk) % BLOCK
                add_leaves([hashlib.sha256(chunk[i : i + BLOCK]).digest() for i in range(0, end, BLOCK)])
                carry = bytes(chunk[end:])
                chunk = None  # drop it before the next read waits for more
            if carry:
                add_leaves([hashlib.sha256(carry).digest()])
        if padded and size:
            pad = -size % plen
            while pad:
                take = min(pad, BLOCK)
                v1.add(bytes(take))
                pad -= take
        root, layer = _file_v2(size, leaves, piece_roots, per_piece, plen, piece_pad)
    except BaseException:
        if block_file is not None:
            block_file.close()
        raise
    return size, root, layer, v1.finish(), whole.hexdigest() if whole else None, block_file


def build_from(
    name,
    sources,
    trackers,
    plen,
    sums=None,
    blocks=None,
    done=None,
    on_file=None,
    partial=None,
    on_piece=None,
    *,
    threads=1,
):
    """Hybrid torrent from sources: (path parts, opener) pairs in torrent order (from_folder sorts them).

    opener() is a context manager whose read(n) returns the next n bytes, or b"" at the end. With threads=1,
    every read but the last must be exactly BLOCK bytes (one v2 leaf); with more, any length. Nothing is kept,
    so a source can be a network stream. Returns (bytes, v1 hex, v2 hex). sums: as for build().
    blocks: a proofs.BlockHashes that keeps every block hash, for the block proofs after submitting.
    done: {path: (size, pieces root, piece layer, v1 piece hashes)} of files hashed by an earlier run, used
    instead of opening them (b"" for an absent root or layer). on_file(path, that tuple) is called as each
    file is finished on a piece boundary (every file once pads are added), so a run can be resumed there.
    partial: the saved offset, v1 hashes and v2 roots of an interrupted file. on_piece receives the completed
    piece state and stream at each piece boundary; the caller owns the stream's resumable whole-file hash.
    threads: hash at most this many files at once. hashlib releases the GIL, so threads scale across cores;
    the bencoded torrent and both infohashes are identical either way. The default 1 runs the sequential
    path exactly, with its piece checkpoints. Parallel mode (threads > 1) honours done, fills sums, keeps
    block hashes in torrent order and calls on_file once per newly hashed file in torrent order, but not
    partial or on_piece: piece checkpoints resume one stream's sequential whole-file hash, which files
    hashed concurrently do not share.
    """
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
        raise ValueError("threads must be a whole number of at least 1")
    if partial and sums is not None:
        raise ValueError("partial streams must provide their own resumable whole-file hash")
    if threads > 1:
        if partial or on_piece:
            raise ValueError("piece checkpoints (partial, on_piece) need sequential hashing; use threads=1")
        return _build_parallel(name, sources, trackers, plen, sums, blocks, done, on_file, threads)
    per_piece = blocks_per_piece(plen)
    piece_pad = _merkle([ZERO] * per_piece, ZERO)
    v1 = _V1Pieces(plen)
    files, tree, layers, pad_index, padded = [], {}, {}, 0, len(sources) > 1
    for parts, opener in sources:
        path = "/".join(parts)
        if done and path in done:
            size, root, layer, pieces = done[path]
            v1.done += [pieces[i : i + 20] for i in range(0, len(pieces), 20)]
        else:
            first = len(v1.done)
            size, root, layer = _hash_file(
                path,
                opener,
                partial=partial,
                per_piece=per_piece,
                plen=plen,
                piece_pad=piece_pad,
                v1=v1,
                blocks=blocks,
                sums=sums,
                on_piece=on_piece,
                first=first,
            )
            v1.add(bytes(-size % plen if padded else 0))
            if on_file and (not v1.filled or not padded):
                pieces = b"".join(v1.done[first:])
                if v1.filled:
                    pieces += v1.hash.copy().digest()
                on_file(path, (size, root, layer, pieces))
        pad_index = _file_entries(files, tree, layers, parts, size, root, layer, plen, pad_index, padded)
    return _encode(name, trackers, plen, tree, files, layers, v1.finish())


def _file_entries(files, tree, layers, parts, size, root, layer, plen, pad_index, padded):
    """Add one file to the file list and file tree, plus its BEP 47 pad file when it does not end on a
    piece boundary; returns the pad count afterwards."""
    entry = {"length": size}
    if root:
        entry["pieces root"] = root
    if layer:
        layers[root] = layer
    node = tree
    for p in parts:
        node = node.setdefault(p, {})
    node[""] = entry
    files.append({"length": size, "path": parts})
    pad = -size % plen
    if pad and padded:
        pad_index += 1
        files.append({"attr": "p", "length": pad, "path": [".pad", f"{pad_index}-{pad}"]})
    return pad_index


def _encode(name, trackers, plen, tree, files, layers, pieces):
    """The finished torrent: info dict over the assembled file tree and v1 pieces, then both infohashes."""
    info = {
        "file tree": tree,
        "files": files,
        "meta version": 2,
        "name": name,
        "piece length": plen,
        "pieces": pieces,
    }
    torrent = {"announce": trackers[0], "announce-list": [[t] for t in trackers], "info": info, "piece layers": layers}
    encoded_info = bencode(info)
    return bencode(torrent), hashlib.sha1(encoded_info).hexdigest(), hashlib.sha256(encoded_info).hexdigest()


def _drain_block_file(block_file, path, blocks):
    """Move one file's block hashes from its temporary file into blocks, then close the file."""
    try:
        blocks.begin(path)
        block_file.seek(0)
        while digest := block_file.read(32):
            blocks.add(digest)
    finally:
        block_file.close()


def _close_block_file(future):
    """Close the block hash file of a result nobody drained."""
    try:
        result = future.result()
    except BaseException:
        return  # the failed worker already closed its own block hash file
    if result[-1] is not None:
        result[-1].close()


def _hash_pending(pending, hash_one, stop, threads, sums, blocks, on_file):
    """{source index: (size, root, layer, v1 piece hashes)} of the pending (source index, path, opener) files.
    Runs hash_one(opener) in threads, at most threads*2 files at once, and commits each result in torrent order.
    stop: set on the way out, so that workers still running end early."""
    results = {}
    outstanding = []  # (source index, path, future) not drained yet, in torrent order
    remaining = iter(pending)
    pool = ThreadPoolExecutor(max_workers=threads)

    def submit_next():
        if (following := next(remaining, None)) is not None:
            index, path, opener = following
            outstanding.append((index, path, pool.submit(hash_one, opener)))

    try:
        for _ in range(threads * 2):
            submit_next()
        while outstanding:
            index, path, future = outstanding[0]
            size, root, layer, file_pieces, whole_hex, block_file = future.result()
            outstanding.pop(0)
            if block_file is not None:
                _drain_block_file(block_file, path, blocks)
            # Commit each contiguous prefix as soon as its proof hashes are in order.
            # Waiting until the final encoding pass loses all progress on interruption.
            results[index] = (size, root, layer, file_pieces)
            if sums is not None:
                sums[path] = whole_hex
            if on_file:
                on_file(path, results[index])
            submit_next()
    finally:
        # Cancelling queued futures alone leaves running downloads reading entire shards.
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
        for _, _, future in outstanding:
            _close_block_file(future)
    return results


def _assemble(name, sources, trackers, plen, done, results):
    """The finished torrent from every file's hashes, in torrent order: from done, else from results."""
    files, tree, layers, piece_chunks = [], {}, {}, []
    pad_index, padded = 0, len(sources) > 1
    for index, (parts, _) in enumerate(sources):
        path = "/".join(parts)
        size, root, layer, file_pieces = done[path] if done and path in done else results[index]
        piece_chunks.append(file_pieces)
        pad_index = _file_entries(files, tree, layers, parts, size, root, layer, plen, pad_index, padded)
    return _encode(name, trackers, plen, tree, files, layers, b"".join(piece_chunks))


def _build_parallel(name, sources, trackers, plen, sums, blocks, done, on_file, threads):
    """Hash files concurrently, then assemble in torrent order: the same bytes build_from() builds one file
    at a time. At most threads*2 files are hashed at once and each file's block hashes are drained into
    blocks in torrent order as its result arrives, so a repo with more files than the process's open-file
    limit cannot exhaust it. Results are keyed by source index; on_file(path, tuple) is called once per
    newly hashed file, in torrent order, with that file's complete v1 piece hashes."""
    per_piece = blocks_per_piece(plen)
    piece_pad = _merkle([ZERO] * per_piece, ZERO)
    named = [(index, "/".join(parts), opener) for index, (parts, opener) in enumerate(sources)]
    pending = [source for source in named if not (done and source[1] in done)]
    stop = Event()

    def hash_one(opener):
        if stop.is_set():
            raise CancelledError
        return _hash_file_parallel(
            opener,
            per_piece=per_piece,
            plen=plen,
            piece_pad=piece_pad,
            padded=len(sources) > 1,
            keep_sums=sums is not None,
            keep_blocks=blocks is not None,
            stop=stop,
        )

    results = _hash_pending(pending, hash_one, stop, threads, sums, blocks, on_file)
    return _assemble(name, sources, trackers, plen, done, results)

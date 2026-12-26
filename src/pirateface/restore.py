"""pf restore: upload .torrent files to restore missing metadata on Pirate Face."""

import http.client
import os
import sys
from pathlib import Path

import libtorrent as lt

from pirateface import ui
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import user

_MAX_RAW_BYTES = 16_000_000  # reject huge non-torrent files before reading them into memory


def _skip_bencode(data, at):
    """End offset of the bencoded item starting at `at` (iterative; assumes valid bencode)."""
    depth = 0
    while True:
        tag = data[at : at + 1]
        if tag in (b"l", b"d"):
            depth += 1
            at += 1
            continue
        if tag == b"e":
            depth -= 1
            at += 1
        elif tag == b"i":
            at = data.index(b"e", at + 1) + 1
        else:
            colon = data.index(b":", at)
            at = colon + 1 + int(data[at:colon])
        if depth == 0:
            return at


def _info_slice(data):
    """Raw bytes of the top-level `info` dict in `data`, preserving exact infohashes without re-encoding.
    Returns None if `info` is absent or appears more than once."""
    if not data.startswith(b"d"):
        return None
    at, found = 1, None
    while at < len(data) and data[at : at + 1] != b"e":
        colon = data.index(b":", at)
        key_end = colon + 1 + int(data[at:colon])
        key = data[colon + 1 : key_end]
        val_end = _skip_bencode(data, key_end)
        if key == b"info":
            if found is not None:
                return None  # duplicate info keys are ambiguous between decoders
            found = data[key_end:val_end]
        at = val_end
    return found


def _expected_piece_layers(info):
    """Map of {pieces root: expected piece-layer byte length} from info["file tree"] for files with
    length > piece length, or None when info is not a valid BEP 52 file tree."""
    piece_length = info.get(b"piece length")
    if type(piece_length) is not int or piece_length <= 0:
        return None
    tree = info.get(b"file tree")
    if not isinstance(tree, dict):
        return None
    expected = {}
    stack = [tree]
    while stack:
        node = stack.pop()
        for key, value in node.items():
            if not isinstance(value, dict):
                return None
            if key == b"":
                attr = value.get(b"attr", b"")
                if not isinstance(attr, bytes):
                    return None
                # BEP 47 permits symlinks without a length key; regular files still require a valid length.
                length = 0 if b"l" in attr and b"length" not in value else value.get(b"length")
                if type(length) is not int or length < 0:
                    return None
                if length > piece_length:
                    root = value.get(b"pieces root")
                    if not isinstance(root, bytes) or len(root) != 32:
                        return None
                    want = ((length + piece_length - 1) // piece_length) * 32
                    if root in expected and expected[root] != want:
                        return None
                    expected[root] = want
            else:
                stack.append(value)
    return expected


def _valid_piece_layers(info, layers):
    """True when `layers` is a complete, exact-length BEP 52 piece layers dict for `info` (non-empty,
    no missing roots, no orphan extra roots)."""
    if not isinstance(layers, dict) or not layers:
        return False
    expected = _expected_piece_layers(info)
    if not expected or set(layers.keys()) != set(expected.keys()):
        return False
    return all(isinstance(v, bytes) and len(v) == expected[k] for k, v in layers.items())


def _loadable_v2_torrent(data):
    """True when libtorrent accepts the bencoded v2/hybrid torrent (catches invalid/corrupt piece layers, #98)."""
    try:
        ti = lt.torrent_info(data)
    except (RuntimeError, ValueError, TypeError):
        return False
    return ti.info_hashes().has_v2()


def _scrub(data):
    """A .torrent's raw info dict (plus BEP 52 piece layers when complete and loadable), or None when the bytes
    are not a .torrent this command can scrub. Private trackers, comments, web seeds and any other decoration
    are dropped before the file is uploaded: only the metadata that names and verifies the content goes to
    the site. If piece layers are missing/partial/empty/malformed, rejected by libtorrent, or push the torrent
    over the 3 MB upload limit while info-only fits, falls back to info-only."""
    try:
        decoded = lt.bdecode(data)
    except Exception:
        return None
    if not isinstance(decoded, dict):
        return None
    info = decoded.get(b"info")
    if not isinstance(info, dict):
        return None
    try:
        raw_info = _info_slice(data)
        if raw_info is None:
            return None
        info_only = b"d4:info" + raw_info + b"e"
        piece_layers = decoded.get(b"piece layers")
        if info.get(b"meta version") == 2 and _valid_piece_layers(info, piece_layers):
            with_layers = b"d4:info" + raw_info + b"12:piece layers" + lt.bencode(piece_layers) + b"e"
            if not user.torrent_oversize(len(with_layers)) and _loadable_v2_torrent(with_layers):
                return with_layers
        return info_only
    except Exception:
        return None


def _linked(p):
    """A symlink, or a Windows directory junction. A junction is not a symlink to is_symlink(), and it needs no
    administrator rights to create, so both have to be checked."""
    return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())


def _torrents_in(root):
    """Every .torrent under root without leaving it. The walk is written out instead of using rglob because what
    a linked directory does differs by interpreter: 3.12 walks through a symlinked directory, 3.13 does not, and
    neither treats a junction as a symlink. Anything reached through a link is a file the user did not name."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not _linked(here / d)]
        found += [here / f for f in filenames if f.lower().endswith(".torrent") and not _linked(here / f)]
    return sorted(found)


def _collect(paths):
    seen, files = set(), []
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            # A file named on the command line is taken as named, link or not. Only the walk is strict.
            candidates = _torrents_in(p)
        elif p.is_file():
            candidates = [p]
        else:
            print(f"not found: {raw}", file=sys.stderr)
            continue
        for c in candidates:
            rp = c.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(c)
    return files


def _read_torrent(path):
    """The scrubbed torrent metadata to upload, or None when this file cannot be sent. The reason is printed here,
    so the caller only counts the failure."""
    label = ui.printable(path.name)
    try:
        if path.stat().st_size > _MAX_RAW_BYTES:
            print(f"too large (>16 MB raw): {ui.printable(str(path))}")
            return None
        data = path.read_bytes()
    except OSError as e:
        print(f"could not read {ui.printable(str(path))}: {e.strerror or e}")
        return None
    data = _scrub(data)
    if data is None:
        print(f"skipped (not a valid .torrent): {label}")
        return None
    if user.torrent_oversize(len(data)):
        print(f"too large (>3 MB): {ui.printable(str(path))}")
        return None
    return data


def _send_torrent(key, path, data):
    """Upload one scrubbed .torrent and report the outcome; False when the file counted as a failure.

    An unreachable site stops the batch because nothing more can be sent. A response the client cannot read,
    or a body of the wrong shape, is a per-file failure so the rest of the batch still runs."""
    label = ui.printable(path.name)
    try:
        status, body = api.restore(key, data)
    except (OSError, http.client.HTTPException) as e:
        sys.exit(f"error: could not reach {API} ({getattr(e, 'reason', e)}); nothing more was sent")
    except ValueError as e:
        print(f"error (response unreadable): {label} - {e}")
        return False
    if not isinstance(body, dict):
        print(f"error (unexpected response): {label}")
        return False
    if status == 200:
        print(f"restored: {label} -> {body.get('repoId', '')} ({body.get('infohash', '')})")
    elif status == 404:
        print(f"not listed: {label}")
    elif status == 409:
        print(f"already has metadata: {label}")
    elif status in (401, 403):
        sys.exit(f"error: {body.get('error', 'authentication failed')}")
    else:
        print(f"error ({status}): {label} - {body.get('error', 'request failed')}")
        return False
    return True


def run(args):
    user.YES = args.yes
    files = _collect(args.paths)
    if not files:
        sys.exit("error: no .torrent files found")
    print(f"==> pf restore: {len(files)} .torrent file(s) will be uploaded to Pirate Face:")
    for p in files:
        print(f"    {ui.printable(p.name)}")
    if not user.YES:
        try:
            answer = user.ask("    Type yes to upload: ")
        except user.SeedError as e:
            sys.exit(f"error: {e}")
        if answer.lower() not in ("yes", "y"):
            sys.exit("aborted: nothing was uploaded")
    try:
        key = user.load_key()
    except user.SeedError as e:
        sys.exit(f"error: {e}")

    failures = 0
    for path in files:
        data = _read_torrent(path)
        if data is None:
            failures += 1
            continue
        if not _send_torrent(key, path, data):
            failures += 1
    if failures:
        sys.exit(f"error: {failures} of {len(files)} .torrent file(s) could not be restored")

"""The lock on published packing versions: how pf packs a torrent decides its infohash, so it must not change by accident.

    python3 tests/packing/lock.py check --pf .venv/bin/pf      pf still packs the cases of CURRENT the same way
    python3 tests/packing/lock.py frozen --pull 123            a pull request leaves the published files alone
    python3 tests/packing/lock.py make --pf OLD/bin/pf FILE    fill in the torrents of a new case file

check runs the pf command itself, in its own process, against a site on loopback that stands in for Pirate Face and
Hugging Face. It imports nothing from pf, so code can be moved around freely as long as the torrents stay the same.
A new packing version: add its spec and its case file as new files, which anyone may do. Then one pull request changes
the code and CURRENT. It fails, because this file is frozen too, and only the project owner can merge it.

Standard library only, and run with `python3 -I`: nothing in the checkout it checks can replace a module."""

import argparse
import base64
import concurrent.futures
import functools
import hashlib
import http.server
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path

CURRENT = "v1.2.json"  # the packing version pf must follow
# The site publishes this file from main, so an edit is public at once. SHA-256 of its text without the one part that
# may change, the version of pf in the User-Agent example (see USER_AGENT).
SPEC_TEXT = ("docs/PACKING_SPEC.md", "774f4ee0671175919cbd09792ca51c0a1703d90354705ef981293c94c2213bd1")
THREADS = (1, 4)
CONSENT = ("--include-key-files",)  # options of pf submit and pf seed; passed to a pf that has them
REFUSAL = """\
This change is refused: {what}

A published packing version is frozen; a rule change needs a new version number and the owner's OK. The same files must always give the same infohash, or peers that hold the
same model end up in separate swarms. Do not update the expected values or the text of a published version.
To change how pf packs, publish a new spec version in new files, and ask the project owner to approve the change."""


# --- file contents -----------------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=256)
def _digest_stream(path, size):
    blocks = (hashlib.sha256(f"{path}\n{i}".encode()).digest() for i in itertools.count())
    return b"".join(itertools.islice(blocks, -(-size // 32)))[:size]


def content(file, start=0, end=None):
    """Bytes start..end of a file of a case, made by the rule the case file describes under "content"."""
    end = file["size"] if end is None else min(end, file["size"])
    if file["content"] == "zeros":
        return bytes(end - start)
    return _digest_stream(file["path"], file["size"])[start:end]


def write_files(files, folder):
    for file in files:
        path = folder / file["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        if file["content"] == "zeros":
            with path.open("wb") as f:
                f.truncate(file["size"])  # sparse: takes no disk space
        else:
            path.write_bytes(content(file))


def sha256_of(file):
    digest = hashlib.sha256()
    for start in range(0, file["size"], 1 << 24):
        digest.update(content(file, start, start + (1 << 24)))
    return digest.hexdigest()


# --- the site on loopback ----------------------------------------------------------------------------------------


class Site(http.server.ThreadingHTTPServer):
    """Pirate Face and, under /hf, Hugging Face for one run of pf: they know the files of one case."""

    daemon_threads = True

    def __init__(self, case):
        super().__init__(("127.0.0.1", 0), Handler)
        self.case, self.torrent = case, None  # torrent: what pf work submits
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # pf closed the connection


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, status, body=b"", **headers):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Length": len(body), **headers}.items():
            self.send_header(name.replace("_", "-"), str(value))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        case, route = self.server.case, urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if route == "/api/trackers":
            return self.answer(200, b"http://tracker.test:6970/lock/announce\n")
        if route == "/api/licenses":
            mit = {"id": "mit", "hfNames": ["mit"], "requiredFile": None}
            return self.answer(200, {"licenses": [mit], "repoLicenses": []})
        if route.startswith("/hf/api/models/"):
            listed = [{"rfilename": f["path"], "lfs": {"sha256": f["sha256"]}} for f in case["files"]]
            commit = case["revision"] or "0" * 40
            return self.answer(
                200,
                {"sha": commit, "cardData": {"license": "mit"}, "siblings": listed, "gated": False, "private": False},
            )
        if route.startswith("/hf/") and "/resolve/" in route:
            path = route.split("/resolve/", 1)[1].partition("/")[2]
            file = next(f for f in case["files"] if f["path"] == path)
            wanted = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range") or "")
            if not wanted:
                return self.answer(200, content(file))
            first, last = int(wanted[1]), min(int(wanted[2]), file["size"] - 1)
            return self.answer(
                206, content(file, first, last + 1), Content_Range=f"bytes {first}-{last}/{file['size']}"
            )
        return self.answer(404, {})  # the model is not listed, and there is no oldest accepted version

    def do_POST(self):
        case = self.server.case
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/work/lease":
            job = {
                "leaseId": "00000000-0000-4000-8000-000000000000",
                "repoId": case["repo"],
                "revision": case["revision"],
                "files": [{key: f[key] for key in ("path", "size", "sha256")} for f in case["files"]],
            }
            return self.answer(200, {} if "leaseId" in body else job)
        if self.path == "/api/work/complete":
            self.server.torrent = base64.b64decode(body["torrent"])
            return self.answer(200, {"ok": True, "status": "approved"})
        return self.answer(404, {})


# --- running pf --------------------------------------------------------------------------------------------------


def run_pf(pf, case, flow, threads, consent):
    """(the .torrent this flow of pf makes of the case or None, what pf printed). consent: options that make pf go on
    where it would stop and ask the user."""
    with tempfile.TemporaryDirectory(prefix="packing-lock-") as tmp, Site(case) as site:
        root = Path(tmp)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp,
            "XDG_CONFIG_HOME": f"{tmp}/config",
            "PF_CACHE": f"{tmp}/cache",
            "PIRATEFACE_SEEDS": f"{tmp}/out",
            "PIRATEFACE_KEY": "pfct_lock",
            "PF_API": site.url,
            "HF_ENDPOINT": f"{site.url}/hf",
            # No torrent client: a client that runs on this machine must never get a test torrent.
            "TR_HOST": "127.0.0.1:1",
            "QBT_URL": "http://127.0.0.1:1",
            "SPILL_SOCKET": f"{tmp}/none",
        }
        hashing = ["--hashing-threads", str(threads)]
        if flow == "work":
            command = ["work", "--once", "-y", *hashing]
        else:
            folder = root / "in" / case["repo"].rpartition("/")[2]
            write_files(case["files"], folder)
            revision = ["--revision", case["revision"]] if case["revision"] else ["--direct"]
            if flow == "submit":
                command = [
                    "submit",
                    "--dry-run",
                    "--repo",
                    case["repo"],
                    "--out",
                    f"{tmp}/out/x",
                    *revision,
                    *hashing,
                    *consent,
                ]
                command.append(str(folder))
            else:  # stops for want of a torrent client, once the .torrent is written
                command = ["seed", "-y", case["repo"], str(folder), *revision, *hashing, *consent]
        try:
            done = subprocess.run(
                [pf, *command],
                env=env,
                cwd=tmp,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            printed = (done.stdout + done.stderr).replace(tmp, "")
        except subprocess.TimeoutExpired:
            printed = "pf took longer than 5 minutes"
        written = list((root / "out").glob("*/*.torrent"))
        site.shutdown()
        return site.torrent or (written[0].read_bytes() if len(written) == 1 else None), printed


def run_all(pf, cases):
    """{(case id, flow, threads): run_pf(...)}"""
    pf = str(Path(pf).absolute())
    known = subprocess.run([pf, "submit", "--help"], check=True, capture_output=True, text=True).stdout
    consent = [option for option in CONSENT if option in known]
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count()) as pool:
        runs = {
            (case["id"], flow, threads): pool.submit(run_pf, pf, case, flow, threads, consent)
            for case in sorted(cases, key=lambda c: -sum(f["size"] for f in c["files"]))  # the longest first
            # Without a commit it is a purely local folder, which only pf submit --direct packs.
            for flow in (case["flows"] if case["revision"] else ["submit"])
            for threads in THREADS
        }
        return {key: run.result() for key, run in runs.items()}


# --- torrents ----------------------------------------------------------------------------------------------------


def bdecode(data, at=0):
    """(value, the offset after it) of the bencoded value at an offset."""
    kind = data[at : at + 1]
    if kind == b"i":
        end = data.index(b"e", at)
        return int(data[at + 1 : end]), end + 1
    if kind in (b"l", b"d"):
        items, at = [], at + 1
        while data[at : at + 1] != b"e":
            item, at = bdecode(data, at)
            items.append(item)
        return (items if kind == b"l" else dict(zip(items[::2], items[1::2], strict=True))), at + 1
    colon = data.index(b":", at)
    end = colon + 1 + int(data[at:colon])
    return data[colon + 1 : end], end


def info_bytes(torrent):
    """The info dictionary of a .torrent, exactly as it is in the file: what both infohashes are made of."""
    at = 1
    while torrent[at : at + 1] != b"e":
        key, start = bdecode(torrent, at)
        _, at = bdecode(torrent, start)
        if key == b"info":
            return torrent[start:at]
    raise ValueError("the .torrent has no info dictionary")


def described(info):
    """The fields a case file records about a torrent."""
    fields = bdecode(info)[0]
    paths = ["/".join(p.decode() for p in f[b"path"]) for f in fields[b"files"] if b"p" not in f.get(b"attr", b"")]
    return {
        "name": fields[b"name"].decode(),
        "piece_length": fields[b"piece length"],
        "packed": paths,
        "v1": hashlib.sha1(info).hexdigest(),
        "v2": hashlib.sha256(info).hexdigest(),
        "info_sha256": hashlib.sha256(info).hexdigest(),
        "info": base64.b64encode(info).decode(),
    }


def difference(expected, made):
    """What changed between two described() torrents, in words."""
    gone = [p for p in expected["packed"] if p not in made["packed"]]
    new = [p for p in made["packed"] if p not in expected["packed"]]
    changes = [f"{what} {', '.join(paths)}" for what, paths in (("no longer packs", gone), ("now packs", new)) if paths]
    if not changes and expected["packed"] != made["packed"]:
        changes.append(f"file order is now {', '.join(made['packed'])}")
    for field in ("name", "piece_length"):
        if expected[field] != made[field]:
            changes.append(f"{field} was {expected[field]}, is now {made[field]}")
    return changes or ["the same files, name and piece length, but other padding, hashes or encoding"]


# --- commands ----------------------------------------------------------------------------------------------------


def refuse(what, details):
    print("\n".join(f"  {line}" for line in details))
    print("\n" + REFUSAL.format(what=what))
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::error title=Packing lock::This change is refused: {what} See the log.")
    return 1


def check(args):
    """0 when pf packs every case of every published version as recorded."""
    spec = json.loads(Path(args.cases).read_text())
    version, torrents = spec["spec"], {case["id"]: case["torrent"] for case in spec["cases"]}
    changed, silent = {}, {}  # {case: {what is wrong: the runs it happened in}}
    runs = run_all(args.pf, spec["cases"])
    for (case, flow, threads), (torrent, printed) in runs.items():
        run = f"pf {flow} ({threads} hashing thread{'s' * (threads > 1)})"
        if torrent is None:
            silent.setdefault(f"{version} {case}", {}).setdefault(" / ".join(printed.splitlines()[-5:]), []).append(run)
            continue
        expected, made = torrents[case], described(info_bytes(torrent))
        if made["info_sha256"] != expected["info_sha256"]:
            why = f"infohash {expected['v1']} became {made['v1']}: {'; '.join(difference(expected, made))}"
            changed.setdefault(f"{version} {case}", {}).setdefault(why, []).append(run)
    steps = spec["piece_length_steps"]
    for step, length in zip(steps, piece_lengths(args.pf, steps), strict=True):
        if length != step["piece_length"]:
            why = f"{step['total_size']} bytes: was {step['piece_length']}, is now {length}"
            changed.setdefault(f"{version} piece length", {})[why] = ["piece_length()"]
    if silent:
        print(
            "pf made no torrent of these cases. Either it no longer packs them, or the lock cannot drive it any more:"
        )
        print("\n".join(f"  {line}" for line in outcomes(silent)))
    if changed:
        return refuse(f"it changes the infohash of these cases: {', '.join(changed)}.", outcomes(changed))
    if silent:
        return 1
    print(f"pf packs every {version} case as before ({len(runs)} torrents, {len(steps)} piece lengths).")
    return 0


def outcomes(cases):
    lines = []
    for case, found in cases.items():
        lines.append(case)
        for why, runs in found.items():
            lines += [f"  {why}", f"    in {', '.join(runs)}"]
    return lines


def piece_lengths(pf, steps):
    """What pf makes of the total sizes in piece_length_steps. The standard names this function, and no test can
    hold terabytes, so it is the one thing asked of pf's code instead of its command."""
    code = (
        "import sys; from pirateface.seed.hybrid import piece_length; print(*map(piece_length, map(int, sys.argv[1:])))"
    )
    totals = [str(step["total_size"]) for step in steps]
    python = Path(pf).absolute().with_name("python")
    done = subprocess.run([python, "-c", code, *totals], check=True, capture_output=True)
    return [int(n) for n in done.stdout.split()]


SPEC = re.compile(r"docs/PACKING_SPEC[^/]*\.md")
LOCK = re.compile(r"tests/packing/.+|\.github/workflows/packing-(lock|guard)\.yml")
WORKFLOW = re.compile(r"\.github/workflows/.+")
# The one part of a published spec that may change: the version of pf in the User-Agent example.
USER_AGENT = re.compile(r"User-Agent: pirateface/\d+(\.\d+)*")


def only_user_agent(patch):
    """True when a diff changes nothing but the version in the User-Agent example."""
    lines = [USER_AGENT.sub("User-Agent: pirateface/", line) for line in patch.splitlines()]
    lines = ["@@" if line.startswith("@@") else line for line in lines]
    before = [line[1:] for line in lines if line[:1] != "+"]
    after = [line[1:] for line in lines if line[:1] != "-"]
    return before == after


def locked_text(text):
    """True when this is the locked text of the spec, whatever version its User-Agent example names."""
    return hashlib.sha256(USER_AGENT.sub("User-Agent: pirateface/", text).encode()).hexdigest() == SPEC_TEXT[1]


def frozen_problems(files):
    """Why these changed files (as the GitHub API lists them) touch the lock or a published version, or []."""
    problems = []
    for file in files:
        name, patch = file["filename"], file.get("patch")
        before = file.get("previous_filename", name)  # a renamed file is gone from its old place
        if file["status"] in ("added", "copied"):
            pass  # a new spec version, or a new case file
        elif LOCK.fullmatch(before):
            problems.append(f"{before} ({file['status']}): the published cases and the lock itself are frozen")
        elif SPEC.fullmatch(before) and not (file["status"] == "modified" and patch and only_user_agent(patch)):
            problems.append(f"{before} ({file['status']}): the text of a published spec version is frozen")
        if WORKFLOW.fullmatch(name) and not LOCK.fullmatch(name) and file["status"] != "removed":
            added = [line for line in (patch or "").splitlines() if line.startswith("+")]
            if (not patch and file["changes"]) or any(re.search("packing-(lock|guard)", line) for line in added):
                problems.append(f"{name}: another workflow must not use the names of the lock's checks")
    return problems


def github(path):
    api, repo = os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ["GITHUB_REPOSITORY"]
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "packing-lock"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(f"{api}/repos/{repo}/{path}", headers=headers), timeout=60) as r:
        return json.load(r)


def frozen(args):
    """0 when a pull request, or a push, leaves every published version and the lock itself alone."""
    if args.pull:
        expected, files = github(f"pulls/{args.pull}")["changed_files"], []
        for page in itertools.count(1):
            files += (batch := github(f"pulls/{args.pull}/files?per_page=100&page={page}"))
            if len(batch) < 100:
                break
        complete = len(files) == expected
    else:
        files = github(f"compare/{args.push}")["files"]
        complete = len(files) < 300  # GitHub lists no more than that
    problems = frozen_problems(files)
    if args.checkout:
        spec = Path(args.checkout, SPEC_TEXT[0])
        if not (spec.is_file() and locked_text(spec.read_bytes().decode(errors="replace"))):
            problems.append(f"{SPEC_TEXT[0]}: differs from the locked text of the published version")
    if not complete:
        problems.append("GitHub did not list every changed file, so this change cannot be checked")
    if problems:
        return refuse("it changes files of a published packing version, or the lock that protects them.", problems)
    print(f"No published packing version is touched ({len(files)} changed files).")
    return 0


def make(args):
    """Fill in one field ("torrent", or "v1_0" where a case has it) with what this pf packs. Never for a published file."""
    path = Path(args.file)
    spec = json.loads(path.read_text())
    for case in spec["cases"]:
        for file in case["files"]:
            file["sha256"] = sha256_of(file)
    cases = [case for case in spec["cases"] if args.field in case]
    runs = run_all(args.pf, cases)
    for case in cases:
        made = {
            k[1:]: described(info_bytes(t)) if t else printed for k, (t, printed) in runs.items() if k[0] == case["id"]
        }
        first = next(iter(made.values()))
        if isinstance(first, str) or any(m != first for m in made.values()):
            sys.exit(f"{case['id']}: the flows of pf do not agree, or one made no torrent: {made}")
        case[args.field] = first
    path.write_text(json.dumps(spec, indent=1) + "\n")
    return 0


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(required=True)
    sub = commands.add_parser("check")
    sub.add_argument("--pf", required=True)
    sub.add_argument("--cases", default=Path(__file__).with_name(CURRENT))
    sub.set_defaults(run=check)
    sub = commands.add_parser("frozen")
    which = sub.add_mutually_exclusive_group(required=True)
    which.add_argument("--pull", type=int, help="number of a pull request")
    which.add_argument("--push", help="BEFORE...AFTER")
    sub.add_argument("--checkout", help="folder with the changed code: also compares its spec with the locked text")
    sub.set_defaults(run=frozen)
    sub = commands.add_parser("make")
    sub.add_argument("--pf", required=True)
    sub.add_argument("--field", default="torrent")
    sub.add_argument("file")
    sub.set_defaults(run=make)
    args = parser.parse_args()
    sys.exit(args.run(args))


if __name__ == "__main__":
    main()

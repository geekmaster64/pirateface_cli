"""What Hugging Face says about a repo: commit, license and file fingerprints."""

import http.client
import json
import os
import re
import urllib.parse

from pirateface._internal.http import SAME_HOST_AUTH, open_request
from pirateface._internal.http import user_agent as _user_agent

HF = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
REVISION_ENTRY_LIMIT = 10_000
MAX_TREE_PAGES = 1000
RECENT_COMMITS = 20
_NEXT_PAGE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def headers():
    """Headers for a request to Hugging Face: pf's User-Agent, and HF_TOKEN as a bearer token when set."""
    h = {"User-Agent": _user_agent()}
    if os.environ.get("HF_TOKEN"):
        h["Authorization"] = "Bearer " + os.environ["HF_TOKEN"]
    return h


def _get(url):
    with open_request(url, 30, headers=headers(), policy=SAME_HOST_AUTH) as r:
        return r.headers.get("Link"), json.loads(r.read())


def hidden(path):
    return any(part.startswith(".") for part in path.split("/"))


def _revision_info(repo, revision):
    rev = urllib.parse.quote(revision or "main", safe="")
    return _get(f"{HF}/api/models/{repo}/revision/{rev}?blobs=true")[1]


def visibility(repo, revision):
    """(gated, private) from the revision endpoint, without reading the file list."""
    data = _revision_info(repo, revision)
    return data.get("gated"), data.get("private")


def _list_is_cut(siblings):
    paths = [s["rfilename"] for s in siblings]
    directories = set()
    for path in paths:
        parts = path.split("/")
        for i in range(1, len(parts)):
            directories.add("/".join(parts[:i]))
    return len(paths) + len(directories) >= REVISION_ENTRY_LIMIT


def _next_page(link, current_url):
    if not link:
        return None
    match = _NEXT_PAGE.search(link)
    if match is None:
        return None
    url = urllib.parse.urljoin(current_url, match.group(1))
    target = urllib.parse.urlsplit(url)
    base = urllib.parse.urlsplit(HF)
    if (
        target.scheme != base.scheme
        or target.hostname != base.hostname
        or target.port != base.port
        or target.username
        or target.password
    ):
        raise ValueError("Hugging Face sent a next-page link outside Hugging Face")
    return url


def _file(path, size, blob_id, sha256):
    """One file of a commit, in the form of a file of a pf work lease. blobId: its git hash, for a file not in LFS."""
    return {"path": path, "size": size, "sha256": sha256 or None, "blobId": None if sha256 else blob_id}


def _tree_listing(repo, sha):
    url = f"{HF}/api/models/{repo}/tree/{sha}?recursive=true"
    files = []
    for _ in range(MAX_TREE_PAGES):
        link, items = _get(url)
        if not isinstance(items, list):
            raise TypeError("Hugging Face tree listing is not a list")
        for item in items:
            if item.get("type") != "file":
                continue
            path = item["path"]
            if hidden(path):
                continue
            lfs = item.get("lfs")
            files.append(_file(path, item.get("size"), item["oid"], lfs and lfs["oid"]))
        next_url = _next_page(link, url)
        if next_url is None:
            return files
        url = next_url
    raise RuntimeError(f"Hugging Face tree listing for {repo} took more than {MAX_TREE_PAGES} pages")


def _files(repo, data):
    """The files (_file()) in a revision endpoint answer. When its siblings list reaches Hugging Face's cut-off,
    the full list comes from the paginated tree endpoint at the resolved commit."""
    siblings = data.get("siblings") or []
    if _list_is_cut(siblings):
        return _tree_listing(repo, data["sha"])
    return [
        _file(s["rfilename"], s.get("size"), s.get("blobId"), (s.get("lfs") or {}).get("sha256"))
        for s in siblings
        if not hidden(s["rfilename"])
    ]


def revisions(repo, revision=None):
    """(Hugging Face's answer, the files) of revision, or without one of the current main and then of the commits
    before it. Stops with a SeedError if Hugging Face can't say. Each is one request."""
    from pirateface.seed import user

    try:
        data = _revision_info(repo, revision)
        yield data, _files(repo, data)
        if revision:
            return
        for commit in _get(f"{HF}/api/models/{repo}/commits/main")[1][:RECENT_COMMITS]:
            if commit["id"] != data["sha"]:
                older = _revision_info(repo, commit["id"])
                yield older, _files(repo, older)
    except Exception as e:
        raise user.SeedError(
            f"could not read the files of {repo} from Hugging Face ({e}), so nothing was packed"
        ) from e


def model(repo, revision):
    """(commit, model card data, {path: (fingerprint, is LFS)}, gated, private). Raises if Hugging Face can't say.
    Plain HTTP on purpose: huggingface_hub would answer from Pirate Face for repos only it has.
    blobs=true lists LFS hashes even for gated repos."""
    data = _revision_info(repo, revision)
    files = {f["path"]: (f["sha256"] or f["blobId"], bool(f["sha256"])) for f in _files(repo, data)}
    return data["sha"], data.get("cardData") or {}, files, data.get("gated"), data.get("private")


def gate_problem(repo, revision):
    """A one-line reason the repo must not be packaged, seeded or submitted: None when the repo reads
    as public, or when it cannot be read at all (the caller's tolerance for an unreadable answer then
    applies). gated is false/"auto"/"manual", private is a bool: any truthy value counts. Only the
    revision endpoint is read, never the tree listing."""
    try:
        data = _revision_info(repo, revision)
    except Exception:
        return None
    gated, private = data.get("gated"), data.get("private")
    if (named := data.get("id") or repo) != repo:  # Hugging Face redirects an old name, or one in another case
        return f"{repo} is named {named} on Hugging Face"
    if private:
        return f"{repo} is private on Hugging Face"
    if gated:
        return f"{repo} is gated on Hugging Face"
    return None


def license_problem(licenses):
    """What is wrong with this licence body, or None when it is the shape the functions below index: a dict
    with a licence list of dicts carrying a string id, hfNames as a list of strings and requiredFile present
    (a string or null), and a repoLicenses list of dicts carrying repoId and license. requiredFile has to be
    there: an absent key would otherwise read as "no file required" and pass silently. Naming the first
    fault beats a bare False, because a shape change on the site should say which field moved."""
    if not isinstance(licenses, dict):
        return f"the body is {type(licenses).__name__}, not an object"
    listed = licenses.get("licenses")
    if not isinstance(listed, list):
        return "licenses is not a list"
    for index, item in enumerate(listed):
        where = f"licenses[{index}]"
        if not isinstance(item, dict):
            return f"{where} is {type(item).__name__}, not an object"
        if not isinstance(item.get("id"), str):
            return f"{where} has no string id"
        names = item.get("hfNames")
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            return f"{where} has hfNames that are not a list of strings"
        if "requiredFile" not in item:
            return f"{where} has no requiredFile"
        if not isinstance(item["requiredFile"], (str, type(None))):
            return f"{where} has a requiredFile of {type(item['requiredFile']).__name__}, not a string or null"
    approved = licenses.get("repoLicenses")
    if not isinstance(approved, list):
        return "repoLicenses is not a list"
    for index, row in enumerate(approved):
        where = f"repoLicenses[{index}]"
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("repoId"), str)
            or not isinstance(row.get("license"), str)
        ):
            return f"{where} has no string repoId and license"
    return None


def licenses_or_fail():
    """The site's licence list, or the one SeedError that names it. The single place where fetching it
    and judging its shape happen, so pf seed and pf submit cannot drift apart."""
    from pirateface.client import api
    from pirateface.config import API
    from pirateface.seed import user

    try:
        licenses = api.licenses()
    except (OSError, ValueError, http.client.HTTPException, RecursionError) as e:
        # URLError, HTTPError, JSONDecodeError, a non-UTF-8 body, a bad status line, a truncated body,
        # a body nested deeply enough to exhaust the decoder
        raise user.SeedError(f"could not read the license list from {API}/api/licenses ({e})") from e
    problem = license_problem(licenses)
    if problem:
        raise user.SeedError(f"could not read the license list from {API}/api/licenses ({problem})")
    return licenses


def license_ids(licenses):
    """The list of Pirate Face license ids the site lists."""
    return [lic["id"] for lic in licenses["licenses"]]


def license_id(card, licenses):
    """The card's license as a Pirate Face license id, else the card's first license, else "-"."""
    raw = card.get("license")
    found = [str(x).strip().lower() for x in (raw if isinstance(raw, list) else [raw]) if str(x or "").strip()]
    # Hugging Face tags custom licenses "other" and names them in license_name.
    names = {n: lic["id"] for lic in licenses["licenses"] for n in lic["hfNames"]}
    named = names.get(str(card.get("license_name") or "").strip().lower())
    if "other" in found and named:
        found.append(named)
    ids = license_ids(licenses)
    return next((x for x in ids if x in found), found[0] if found else "-")


def approved_license(repo, licenses):
    """The license of a repo Pirate Face approved one by one, else ""."""
    return next((r["license"] for r in licenses["repoLicenses"] if r["repoId"].lower() == repo.lower()), "")


def required_file(license, licenses):
    return next((lic["requiredFile"] for lic in licenses["licenses"] if lic["id"] == license), None)

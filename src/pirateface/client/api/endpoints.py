"""Per-route endpoint methods: the calls to the site's routes."""

import contextlib
import functools
import json
import re
import ssl
import time
import urllib.error
import urllib.parse

from pirateface._internal.http import NO_REDIRECTS
from pirateface._internal.http import request_json as _http_request_json
from pirateface.client.api import transport as api_transport
from pirateface.client.api.models import LicenseRequired, SiteAnswer, Status, Unreachable, Unreadable
from pirateface.client.api.transport import (
    MAX_TORRENT_BYTES,
    TRACKERS,
    _authorized_get,
    _get_json,
    _key_headers,
    _site_answer,
    _torrent,
    post,
    request,
)
from pirateface.config import API


def _terms_url(entry):
    """A license or terms URL from a site JSON refusal body, if one is present."""
    sources = (
        (entry.get("terms"), ("termsUrl", "terms_url", "licenseUrl", "license_url", "url")),
        (entry, ("termsUrl", "terms_url", "licenseUrl", "license_url")),
    )
    for source, keys in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if isinstance(value, str):
                value = value.strip()
                if value.startswith(("https://", "http://")):
                    return value
    return None


def license_message(status, error, repo, accept_terms=None, terms_url=None, *, api_base=None):
    """The one actionable sentence for a license refusal: the site's own JSON error text when it had one
    (a 401 tells the user to set the key, a 403 points to the license terms before rerunning with
    --accept-terms), and the generic web-URL fallback otherwise. With accept_terms already passed and the
    listing still gated, the flag is not the missing piece -- it was refused -- so no "rerun with
    --accept-terms" loop is printed."""
    base = api_base or API
    if not isinstance(error, str) or not error.strip():
        return f"accept the license terms at {base}/{repo}"
    error = error.strip()
    if status == 401:
        return f"{error} Set PIRATEFACE_KEY from {base}/settings and rerun."
    if accept_terms:
        return f"{error} --accept-terms {accept_terms} was passed and the listing is still gated."
    terms_id = re.search(r"accept_terms=([^&\s\"')<>]+)", error)
    if terms_id:
        terms_id = terms_id.group(1).rstrip(".,;:)!") or None
    hint = f"rerun with --accept-terms {terms_id}" if terms_id else "rerun with --accept-terms <terms_id>"
    url = (
        terms_url.strip()
        if isinstance(terms_url, str) and terms_url.strip().startswith(("https://", "http://"))
        else None
    )
    if not url:
        match = re.search(r"https?://[^\s\"'<>]+", error)
        if match:
            url = match.group(0).rstrip(".,;:)!]") or None
    url = url or f"{base}/{repo}"
    prefix = error if error.endswith((".", "!", "?")) else f"{error}."
    return f"{prefix} Read the license terms at {url} and {hint}."


@_site_answer
def lookup(repo_id, quant=None, accept_terms=None):
    """Pirate Face's answer about the repo, as a typed SiteAnswer: Status.FOUND carries the entry,
    Status.NOT_LISTED / LICENSE_REQUIRED / UNUSABLE carry no entry.
    Raises Unreachable when the site cannot be reached at all, so an outage is never "not on Pirate Face".
    quant: one of entry["quants"][i]["quant"], when the revision has a torrent per quant.
    accept_terms: the terms id to accept with, when the site gates the listing on terms acceptance. The flag
    is sent on the first request (the site answers a gated listing with HTTP 200, not a 403, so retrying
    would never see it)."""
    params = {"repo": repo_id, **({"quant": quant} if quant else {})}
    status, body = _authorized_get(
        "/api/torrents?" + urllib.parse.urlencode(params), 10, headers=_key_headers(), accept_terms=accept_terms
    )
    if status == 404:
        return SiteAnswer(Status.NOT_LISTED)
    if status >= 400 and status not in (401, 403):
        return SiteAnswer(Status.UNUSABLE)
    try:
        entry = json.loads(body)
    except ValueError as e:
        # HTML from a captive portal, proxy or WAF in front of the site is an outage, not an answer.
        raise Unreachable(f"could not read {API}'s answer") from e
    if status in (401, 403):
        # A JSON-answered refusal is the site talking; a body that is not a JSON object is not an answer.
        if not isinstance(entry, dict):
            raise Unreachable(f"could not read {API}'s answer")
        error = entry.get("error")
        error = error if isinstance(error, str) and error.strip() else None
        return SiteAnswer(Status.LICENSE_REQUIRED, error=error, license_status=status, terms_url=_terms_url(entry))
    if not isinstance(entry, dict):
        return SiteAnswer(Status.UNUSABLE)
    if entry.get("terms") and not entry.get("magnet") and not entry.get("torrent"):
        # A terms-gated listing reports as HTTP 200: a terms block and no swarm. When accept_terms was
        # passed the flag went on the first request; still gated means the acceptance did not take. Either
        # way the site's own error text is the only truth, and the flag cannot change it.
        error = entry.get("error")
        error = error if isinstance(error, str) and error.strip() else None
        return SiteAnswer(Status.LICENSE_REQUIRED, error=error, license_status=403, terms_url=_terms_url(entry))
    return SiteAnswer(Status.FOUND, entry)


def lookup_soft(repo_id, accept_terms=None):
    """lookup(), with no usable answer (an unreachable site or UNUSABLE) reported as None. The other answers
    pass through, so callers that print their own message can still tell them apart."""
    try:
        answer = lookup(repo_id, accept_terms=accept_terms)
    except Unreachable:
        return None
    return None if answer.unusable else answer


@_site_answer
def torrent_file(repo_id, quant=None, accept_terms=None):
    """The .torrent's bytes if Pirate Face publishes one for the repo (or that quant), else None.
    accept_terms: the terms id to accept with when the site gates the .torrent on terms acceptance.
    Raises LicenseRequired when the site refuses the answer with 401/403, so the caller can show what to
    do instead of a bare "no .torrent"."""
    answer = lookup(repo_id, quant, accept_terms=accept_terms)
    if answer.license_required:
        # A refused gate is reported as LicenseRequired, not as "no .torrent".
        raise LicenseRequired(answer.license_status or 403, answer.error, answer.terms_url)
    path = answer.entry.get("torrent") if answer.found else None
    if not path:
        return None
    try:
        status, data = _authorized_get(
            path, 30, headers=_key_headers(), limit=MAX_TORRENT_BYTES + 1, accept_terms=accept_terms
        )
    except Unreachable as e:
        if isinstance(getattr(e.__cause__, "reason", None), ssl.SSLError):
            return None  # this request's handshake failed; lookups to the site can still work
        raise
    if status in (401, 403):
        # A refused gate the site answered as JSON keeps its own error text; an error page is an outage.
        try:
            error_entry = json.loads(data)
        except ValueError as e:
            raise Unreachable(f"could not read {API}'s answer") from e
        if not isinstance(error_entry, dict):
            raise Unreachable(f"could not read {API}'s answer")
        error = error_entry.get("error")
        error = error if isinstance(error, str) and error.strip() else None
        raise LicenseRequired(status, error, _terms_url(error_entry))
    return data if status < 400 and len(data) <= MAX_TORRENT_BYTES else None


def pf_only(repo_id):
    """listed(repo_id) if only Pirate Face has the repo, else None. Raises Unreadable if the site's
    listing cannot be read: every caller in huggingface/ catches it."""
    answer = lookup(repo_id)
    return listed(repo_id) if answer.found and answer.entry.get("hf") is False else None


@functools.cache
def listed(repo_id):
    """The listed commit and files {path: (size, sha256, url)}: the torrent's files the listing has a sha256
    for. None if the repo isn't listed, has no .torrent (a licence-gated listing carries none) or no sha256s.
    Raises Unreadable when the site answered with something this client cannot read: that is not an outage,
    and functools.cache keeps no exception, so the answer is parsed again on the next call."""
    answer = lookup(repo_id)
    if not answer.found:
        return None
    try:
        data = torrent_file(repo_id)
    except LicenseRequired:
        return None  # a gated .torrent is the same answer as "no .torrent" for the listing check
    if not data:
        return None
    from pirateface.client import torrent  # torrent imports api

    try:
        sha = {f["path"]: f["sha256"] for f in answer.entry.get("files") or []}
        files = {path: (size, sha[path], url) for path, size, url in torrent.files_in(data) if path in sha}
        found = {"repo_id": answer.entry["repoId"], "commit": answer.entry["revision"], "files": files}
    except torrent.Unsafe:
        return None  # a listing the client won't write: same answer as "not only on Pirate Face"
    except (MemoryError, RecursionError):
        # Not an answer about the site: never turn our own exhaustion into "unreadable, forever".
        raise
    except Exception as e:
        # Deliberately broad: the exception surface of a bencode parser is not a list anyone can keep
        # in step. Anything that is not Unsafe means the answer could not be read.
        raise Unreadable(f"{repo_id}: the site's listing could not be read ({e})") from e
    return found | {"trust": "Pirate Face's listing"} if files else None


def current_files(repo_id):
    """(revision, {path: (size, sha256 or None)}, hf_head_revision) the listing names now
    (GET /api/models/<repo>), or None if the site doesn't say. revision is the commit the torrent was packed
    from; hf_head_revision is Hugging Face's newer commit, when the site names one. The .torrent may be older:
    /api/torrents describes the torrent, not this."""
    answer = _get_json(f"/api/models/{repo_id}", 10)
    try:
        row = answer["modelRow"]
        snapshot = row["snapshot"]
        files = {f["path"]: (f["size"], f.get("sha256")) for f in snapshot["files"]}
        revision = row["revision"]
        head = row.get("hfHeadRevision")
    except (KeyError, TypeError, AttributeError):
        return None
    if not (isinstance(revision, str) and files):
        return None
    head = head if isinstance(head, str) and head.strip() else None
    return (revision, files, head)


def file_root(root):
    """One file's own swarm, by BEP 52 pieces root (GET /api/files/<root>): name, infohashV2, siblings
    (the listed uploads holding it) and the path of its .torrent. None if not listed or unreachable."""
    if time.monotonic() < api_transport._down_until:
        return None
    try:
        with request(f"{API}/api/files/{root}", 15) as r:
            return json.load(r)
    except urllib.error.HTTPError:
        return None  # an answer about this file (404: not listed)
    except Exception:
        api_transport._mark_down()  # no answer: the next lookups fail fast for UNREACHABLE_FOR, as lookup() does
        return None


def rows_by_sha256(digests):
    """The listed rows whose sha256 is one of these digests (POST /api/files/by-sha256, at most 100 per call),
    as a {digest: [rows]} map keyed by the lowercased digests.

    An empty map is an answer: no listed model holds these files. Raises Unreachable when the site cannot be
    reached, Unreadable when the site's answer is refused or cannot be read."""
    rows = {}
    digests = sorted({digest.lower() for digest in digests})
    for start in range(0, len(digests), 100):
        chunk = digests[start : start + 100]
        payload = json.dumps({"hashes": chunk}).encode()
        try:
            status, body = _http_request_json(
                f"{API}/api/files/by-sha256",
                30,
                headers={"Content-Type": "application/json"},
                policy=NO_REDIRECTS,
                method="POST",
                data=payload,
            )
        except urllib.error.HTTPError as e:
            raise Unreadable(f"the site refused the lookup (HTTP {e.code})") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Unreachable(f"could not reach {API} ({e})") from e
        except json.JSONDecodeError as e:
            raise Unreadable(f"the site's answer could not be read ({e})") from e
        if status != 200:
            raise Unreadable(f"the site answered HTTP {status}")
        if not isinstance(body, dict):
            raise Unreadable("the site's answer was not a {hash: [rows]} map")
        for digest in chunk:
            listed = body.get(digest)
            if not isinstance(listed, list):
                raise Unreadable(f"the site's answer was missing or malformed for {digest}")
            for row in listed:
                if not isinstance(row, dict) or not row.get("repoId") or not row.get("path"):
                    raise Unreadable(f"the site's answer was malformed for {digest}")
            rows[digest] = listed
    return rows


def download(path, key=None):
    """A .torrent on the site (path as the API gives it), or None."""
    headers = {"Authorization": f"Bearer {key}"} if key else _key_headers()
    with contextlib.suppress(Exception):
        return _torrent(path, headers=headers)
    return None


def trackers(key):
    """Public trackers plus, last, this account's seeding tracker (from the site, so changes need no release)."""
    lines = _get_json("/api/trackers", 15, key, parse=lambda body: body.decode().split()) or []
    return [t for t in lines if t.startswith(("udp://", "http://", "https://"))] or TRACKERS


@functools.cache
def licenses():
    """The licenses Pirate Face lists, and repos approved one by one."""
    with request(f"{API}/api/licenses", 30) as r:
        return json.load(r)


def min_client_version():
    """The oldest pirateface Pirate Face takes submissions from (GET /api/cli), or None if it doesn't say."""
    answer = _get_json("/api/cli", 15)  # None from an older site without /api/cli, or offline
    minimum = answer.get("minVersion") if isinstance(answer, dict) else None
    return minimum if isinstance(minimum, str) and re.fullmatch(r"\d+(\.\d+)*", minimum) else None


def _release(v):
    return [int(x) for x in re.match(r"\d+(?:\.\d+)*", v).group().split(".")]


def older(a, b):
    """a < b, comparing release numbers like 0.1.2 (a suffix such as .dev1 is ignored)."""
    return _release(a) < _release(b)


def submit(key, body, path="/api/community-torrents"):
    """POST a community torrent. Returns (HTTP status, JSON answer)."""
    return post(key, path, json.dumps(body).encode(), 120)


def upgrade(key, body):
    """POST a hybrid rebuild of a v1-only torrent ({from, torrent, manifest}). Returns (HTTP status, JSON answer)."""
    return submit(key, body, "/api/torrents/upgrade")


def torrent_status(infohash, timeout=15):
    """Pirate Face's record of a torrent by v1 infohash ({infohash, repo, status, supersededBy, revision,
    v11Infohash, servedSpec}), or None."""
    return _get_json(f"/api/torrents/{infohash}", timeout)


def my_torrents(key):
    """This account's listed v1-only torrents as [{repo, infohash}], for pf seed --upgrade --mine.
    None if the site did not answer (key rejected or unreachable)."""
    answer = _get_json("/api/torrents?mine=1", 30, key)
    return answer.get("torrents") if isinstance(answer, dict) else None


def restore(key, data):
    """POST raw .torrent bytes to /api/torrents/restore. Returns (HTTP status, JSON answer)."""
    return post(key, "/api/torrents/restore", data, 60, "application/x-bittorrent")


def work_allowance(key, timeout=15):
    """This account's work allowance (GET /api/work/allowance): canClaim, reason, active and maximum
    leases, completedToday, resetsAt, cooldown and the rolling-window counts. None if the site did not
    answer (key rejected or unreachable). The request has no side effects."""
    answer = _get_json("/api/work/allowance", timeout, key)
    return answer if isinstance(answer, dict) else None

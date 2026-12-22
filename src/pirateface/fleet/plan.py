"""The Smart Seeding plan: POST /api/smart-seed/plan, parsed into typed records. The endpoint answers which
individual files the network needs most inside the pledged budget, and which held files it may evict."""

import json
import urllib.error
from dataclasses import dataclass

from pirateface.client.api import request
from pirateface.config import API


class Unavailable(Exception):
    """No usable plan this time: the endpoint is not deployed, errored, unreachable, or answered something
    this client cannot read. The message says which; nothing is deleted on any of these."""


@dataclass(frozen=True)
class PlanFile:
    path: str
    file_root: str
    size_bytes: int
    seeders: int
    leechers: int


@dataclass(frozen=True)
class PlanModel:
    repo_id: str
    infohash: str
    reason: str
    files: tuple


@dataclass(frozen=True)
class Plan:
    budget_bytes: int
    allocated_bytes: int
    models: tuple
    evict: tuple


def _number(entry, key):
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Unavailable(f"the Smart Seeding plan's answer is malformed: {key} is missing or not a number")
    return value


def _parse_file(entry):
    return PlanFile(
        path=entry["path"],
        file_root=str(entry.get("file_root") or ""),
        size_bytes=int(_number(entry, "size_bytes")),
        seeders=int(entry.get("seeders") or 0),
        leechers=int(entry.get("leechers") or 0),
    )


def _parse(body):
    if not isinstance(body, dict):
        raise Unavailable("the Smart Seeding plan's answer is not an object")
    try:
        models = tuple(
            PlanModel(
                repo_id=model["repo_id"],
                infohash=str(model["infohash"]),
                reason=str(model.get("reason") or ""),
                files=tuple(_parse_file(file) for file in model["files"]),
            )
            for model in body["models"]
        )
        evict = tuple(str(entry) for entry in body.get("evict") or [])
    except (KeyError, TypeError, ValueError) as e:
        raise Unavailable(f"the Smart Seeding plan's answer is malformed: {e}") from e
    return Plan(
        budget_bytes=int(_number(body, "budget_bytes")),
        allocated_bytes=int(_number(body, "allocated_bytes")),
        models=models,
        evict=evict,
    )


def _plan_json(budget_bytes, holding, node_id=None, name=None):
    """The POST body: the budget and every unique held root, deduplicated in order, plus this node's
    identity (node_id, and the optional --name label) when given."""
    body = {"budget_bytes": budget_bytes, "holding": list(dict.fromkeys(holding))}
    if node_id:
        body["node_id"] = node_id
    if name:
        body["name"] = name
    return json.dumps(body).encode()


def fetch(budget_bytes, holding, node_id=None, name=None):
    """The plan for budget_bytes, asking POST /api/smart-seed/plan with the held file roots in the JSON
    body, and carrying this node's identity (node_id, and the optional --name label) so the site can
    account per node once it keys Smart Seeding by (account, node_id) (#426). Raises Unavailable with the
    message the user needs when there is no usable plan: a 404 (the endpoint is not deployed yet), an
    error status, no answer, or a body this client cannot read."""
    url = f"{API}/api/smart-seed/plan"
    try:
        with request(
            url,
            30,
            method="POST",
            headers={"Content-Type": "application/json"},
            data=_plan_json(budget_bytes, holding, node_id, name),
        ) as answer:
            body = json.loads(answer.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Unavailable(
                "the server does not offer a Smart Seeding plan yet: POST /api/smart-seed/plan is not deployed"
            ) from e
        if e.code >= 500:
            raise Unavailable(f"the server answered {e.code} to the Smart Seeding plan request") from e
        raise Unavailable(f"the server refused the Smart Seeding plan request (HTTP {e.code})") from e
    except Exception as e:  # no connection, timeout, a body that is not JSON: an outage, not an answer
        raise Unavailable(f"could not reach the Smart Seeding plan: {e}") from e
    return _parse(body)

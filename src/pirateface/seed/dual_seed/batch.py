"""Dual-seed many torrents one after another, within a RAM budget and --limit."""

from dataclasses import dataclass, field

from pirateface._internal.key import read_key
from pirateface.config import API
from pirateface.seed import clients, user
from pirateface.seed.dual_seed import ram, report
from pirateface.seed.dual_seed.one import dual_seed_one
from pirateface.seed.dual_seed.targets import _index_client_torrents, _targets
from pirateface.seed.user import SeedError


@dataclass
class _Batch:
    """The limits of one run, and what happened so far."""

    dry_run: bool
    limit: int | None
    ram_plan: ram.RamPlan
    done: list = field(default_factory=list)
    already: list = field(default_factory=list)
    collisions: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    est_ram_used: int = 0
    total_payload_bytes: int = 0
    pause_reason: str | None = None
    paused_for_low_ram: bool = False
    remaining: int = 0

    def record(self, result):
        """File one dual_seed_one result under its outcome."""
        if result.get("skipped") == "already":
            self.already.append(result)
        elif result.get("skipped") == "collision":
            self.collisions.append(result)
        else:
            self.done.append(result)
            self.est_ram_used += result.get("est_ram_bytes", 0)
            self.total_payload_bytes += result.get("payload_bytes", 0)


def _before_add_guard(ram_budget, est_ram_used, upgraded):
    """Callback checked inside dual_seed_one once exact payload size is known, before touching disk/client."""

    def _check(target_repo, _payload_bytes, next_est):
        if ram_budget is None:
            return None
        if upgraded and est_ram_used + next_est > ram_budget:
            return report._budget_pause_reason(target_repo, next_est, est_ram_used, ram_budget)
        if not upgraded and next_est > ram_budget:
            print(
                f"    Note: {target_repo} (est. +{report._fmt_bytes(next_est)} RAM) exceeds the "
                f"{report._fmt_bytes(ram_budget)} run budget; allowing 1 torrent so this batch makes progress."
            )
        return None

    return _check


def _low_ram_reason(batch):
    """Why to pause when available RAM is under the safety floor, or None."""
    floor = batch.ram_plan.safety_floor
    if floor is None:
        return None
    avail = batch.ram_plan.initial_avail if batch.dry_run else ram.available_ram_bytes()
    if avail is None or avail >= floor:
        return None
    return report._low_ram_pause_reason(avail, floor, len(batch.done))


def _over_budget_reason(batch, label, known_size):
    """Why to pause when a torrent of known size would exceed the RAM budget, or None. The first one always runs."""
    budget = batch.ram_plan.budget
    if budget is None or not batch.done or known_size is None:
        return None
    next_est = ram.estimate_ram_bytes(known_size)
    if batch.est_ram_used + next_est <= budget:
        return None
    return report._budget_pause_reason(label, next_est, batch.est_ram_used, budget)


def _pause_before(batch, label, known_size):
    """Why the batch must stop before this torrent, or None."""
    if batch.limit is not None and len(batch.done) >= batch.limit:
        return f"reached --limit {batch.limit}"
    if reason := _low_ram_reason(batch):
        batch.paused_for_low_ram = True
        return reason
    return _over_budget_reason(batch, label, known_size)


def _process(batch, client, key, target, client_index):
    """Dual-seed one target and record the outcome. Returns why the batch must stop instead, or None."""
    label, repo, old_v1, status, _known_size = target
    try:
        result = dual_seed_one(
            client,
            key,
            repo,
            old_v1,
            status=status,
            dry_run=batch.dry_run,
            client_index=client_index,
            before_add=_before_add_guard(batch.ram_plan.budget, batch.est_ram_used, len(batch.done)),
            cumulative_ram=batch.est_ram_used,
        )
    except Exception as e:  # one torrent's error must not stop the rest of the batch
        batch.problems.append(f"{label}: {e}")
        return None
    if result.get("paused"):
        return result["paused"]
    batch.record(result)
    return None


def _process_all(batch, client, key, targets, client_index):
    """Dual-seed the targets in order until one of them must wait for a later run."""
    for idx, target in enumerate(targets):
        label, known_size = target[0], target[4]
        reason = _pause_before(batch, label, known_size) or _process(batch, client, key, target, client_index)
        if reason:
            batch.pause_reason = reason
            batch.remaining = len(targets) - idx
            return


def _account_key(mine, dry_run):
    """The user's key. A dry run never prompts for one, and only --mine needs it there."""
    if not dry_run:
        return user.load_key()
    key = read_key()
    if mine and not key:
        raise SeedError(f"set PIRATEFACE_KEY (from {API}/settings) to use --mine with --dry-run")
    return key


def run(repo=None, mine=False, dry_run=False, limit=None, max_ram_gb=None):
    """Dual-seed one repo (or --mine, or the whole client), smallest payload first with RAM-headroom
    batching. Rechecks stay strictly sequential. Every failure is recorded and reported, so one bad
    torrent does not stop the others. Safe to rerun: torrents whose 1.1 twin is already in the client
    are skipped by infohash."""
    client = clients.v2_client_or_fail()
    key = _account_key(mine, dry_run)
    client_rows = client.torrents()
    client_index = _index_client_torrents(client_rows)
    targets = _targets(client, key, repo, mine, client_rows=client_rows, client_index=client_index)
    report._print_header(client.name, repo, mine, len(targets))
    if not targets:
        print("    Nothing to dual-seed.")
        return

    batch = _Batch(dry_run, limit, ram._ram_plan(max_ram_gb))
    report._print_batch_guard(*batch.ram_plan, limit)
    _process_all(batch, client, key, targets, client_index)
    report._print_summary(batch, dry_run, report._command_hint(repo, mine, limit, max_ram_gb))

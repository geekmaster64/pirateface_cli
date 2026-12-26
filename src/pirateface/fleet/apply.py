"""What one plan asks the Smart Seeding directory to do: which models' missing files to fetch, and which held
files to evict. Pure decisions -- no disk, no network -- so the budget and eviction rules are testable
without a swarm. Eviction happens only when higher-priority files need the space, and only for the
held files the plan's evict list names."""

from dataclasses import dataclass, field

from pirateface.fleet import store
from pirateface.fleet.plan import PlanFile, PlanModel


@dataclass(frozen=True)
class FetchJob:
    """One model's files the Smart Seeding directory does not hold yet."""

    model: PlanModel
    files: tuple[PlanFile, ...]


@dataclass
class Decision:
    jobs: list = field(default_factory=list)
    evictions: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # (repo_id, path or None, reason) files not fetched this cycle


class Stalls:
    """Fetch attempts per model that ended without downloading anything. After `after` such passes in a row a model
    is parked until `seconds` later; decide() passes over parked models, so their missing files reserve no budget
    while models that do arrive use it. When the park ends the model gets one attempt; another failure parks it
    again. Pure: the caller supplies the clock and whether a pass's failures count."""

    def __init__(self, after, seconds):
        self.after = after
        self.seconds = seconds
        self._count = {}
        self._until = {}

    def record(self, infohash, progressed, now):
        """One finished attempt. Returns the time the model is parked until when this attempt parks it."""
        if progressed:
            self._count.pop(infohash, None)
            self._until.pop(infohash, None)
            return None
        count = self._count.get(infohash, 0) + 1
        self._count[infohash] = count
        if self.after > 0 and count >= self.after:
            self._count[infohash] = self.after - 1  # one more failure after the park re-parks it
            self._until[infohash] = now + self.seconds
            return self._until[infohash]
        return None

    def record_pass(self, outcomes, online, now):
        """The attempts of one pass over the plan, [(infohash, downloaded anything)]. A failure counts only when
        another model of the same pass downloaded, or `online` (a callable, asked only when that is needed) says
        the site and Hugging Face answer: when nothing moved and pf is offline, every model would fail alike, and an
        outage must park nothing. Returns ({infohash: parked until} for the models this pass parks, whether the
        failures counted)."""
        counted = any(progressed for _, progressed in outcomes)
        if not counted and outcomes:
            counted = bool(online())
        parked = {}
        for infohash, progressed in outcomes:
            if progressed or counted:
                until = self.record(infohash, progressed, now)
                if until is not None:
                    parked[infohash] = until
        return parked, counted

    def parked(self, now):
        """{infohash: parked until} for every model still parked at `now`."""
        return {infohash: until for infohash, until in self._until.items() if until > now}


def _ranks(plan):
    """{infohash or repo_id: place in the plan}, 0 being the most wanted."""
    ranks = {}
    for rank, model in enumerate(plan.models):
        ranks[model.infohash] = rank
        ranks[model.repo_id] = rank
    return ranks


def _rank_of(entry, ranks):
    """The held file's place in the plan; after every listed model when the plan no longer lists it."""
    return ranks.get(entry.infohash, ranks.get(entry.repo_id, len(ranks)))


def _eviction_candidates(plan, held, ranks, protected, incomplete):
    """The held files that may be evicted, least priority first."""
    named = {(entry.infohash, entry.path) for entry in store.evictable(held, plan.evict)}
    candidates = [
        entry
        for entry in held
        if entry.infohash not in protected
        and (entry.infohash, entry.path) in (incomplete if entry.full_bytes else named)
        and (entry.stalled or not entry.full_bytes)
    ]
    # The plan's evict list is a set of candidates, not a drop list: order it least priority first
    # (superseded files the plan no longer lists, then the last-ranked models), so the minimum needed
    # is dropped and the most-wanted held files survive.
    candidates.sort(key=lambda entry: _rank_of(entry, ranks), reverse=True)
    return candidates


class _Packing:
    """The space in the Smart Seeding directory while decide() packs one file after another into it. Records the
    evictions and the skipped files in the decision."""

    def __init__(self, decision, plan, held, budget_bytes, fleet_dir, protected, reserve, incomplete):
        self.decision, self.held, self.fleet_dir = decision, held, fleet_dir
        self.budget_bytes, self.reserve = budget_bytes, reserve
        self.protected, self.incomplete = protected, incomplete
        self.occupied = self.used = store.occupied_bytes(fleet_dir, held)  # used: without what the reserve drops
        self.ranks = _ranks(plan)
        self.evict_pool = _eviction_candidates(plan, held, self.ranks, protected, incomplete)

    def add(self, rank, model, file):
        """Make room for one missing file of the model at this rank. Returns whether it is to be fetched."""
        mine = self._partials_of(model, file)
        need = file.size_bytes
        need -= min(need, self._disk_bytes(mine))
        evicting, room = self._make_room(rank, need, mine)
        if room + need > self.budget_bytes:
            self._skip_too_big(model, file, need, mine)
            return False
        if evicting or mine:
            spoken_for = {id(entry) for entry in evicting} | {id(entry) for entry in mine}
            self.evict_pool = [entry for entry in self.evict_pool if id(entry) not in spoken_for]
        growth = room + need - self.occupied
        self.occupied += growth
        if self.used + growth > min(self.budget_bytes, max(self.budget_bytes - self.reserve, self.used)):
            self._skip(model, file, "the space left is held for models built here")
            return False
        self.decision.evictions.extend(evicting)
        self.used += growth
        return True

    def _partials_of(self, model, file):
        """The unfinished downloads of this very file.

        A partial of this very file is not free for another one: its bytes are re-checked by
        the fetch (download.py), so it is never evicted here, and only the bytes it does not
        yet hold count against the budget. The partial is taken from held, not the eviction
        pool: the plan's evict list rarely names a partial, and the credit must apply anyway.
        It is credited with the bytes on disk now -- the same live measure occupied_bytes uses
        for partials -- so the credit and the occupancy cannot disagree."""
        return [
            entry
            for entry in self.held
            if entry.partial and (entry.infohash, entry.path) == (model.infohash, file.path)
        ]

    def _disk_bytes(self, entries):
        return sum(store.disk_bytes(self.fleet_dir, entry) for entry in entries)

    def _make_room(self, rank, need, mine):
        """(files to evict for `need` more bytes, bytes occupied without them). Changes nothing: evict only when the
        file fits after the evictions, so one too big for the budget takes nothing held down with it."""
        evicting = []
        room = self.occupied
        for entry in self.evict_pool:
            if room + need <= self.budget_bytes:
                break
            if entry in mine:
                continue
            # Complete files at this priority or higher must remain seeded.
            if not entry.partial and _rank_of(entry, self.ranks) <= rank:
                continue
            evicting.append(entry)
            room -= store.disk_bytes(self.fleet_dir, entry)
        return evicting, room

    def _skip(self, model, file, reason):
        self.decision.skipped.append((model.repo_id, file.path, reason))

    def _skip_too_big(self, model, file, need, mine):
        """Skip a file that cannot be finished: what it has on disk may go for other files, and goes now when over
        the budget."""
        left = max(self.budget_bytes - self.occupied, 0)
        self._skip(model, file, f"needs {need} bytes and only {left} are left in the budget")
        spare = [
            entry
            for entry in mine
            if entry not in self.evict_pool
            and (entry.infohash, entry.path) in self.incomplete
            and entry.infohash not in self.protected
        ]
        if spare and self.occupied > self.budget_bytes:
            self.decision.evictions.extend(spare)
            freed = self._disk_bytes(spare)
            self.occupied, self.used = self.occupied - freed, self.used - freed
        else:
            self.evict_pool = spare + self.evict_pool


def decide(plan, held, budget_bytes, fleet_dir, protected=(), reserve=0, incomplete=(), parked=None, rejected=None):
    """The fetch jobs and evictions this plan needs, in plan order (the plan's priority order).

        `held` is the manifest's entries with files that are gone already pruned. Bytes occupied by held
        files count against the budget. Files are packed one at a time, the way the plan packs them: a file
        is fetched only while the total stays within budget_bytes, evicting named held files first when the
        space is not there. A file too big for the budget is skipped without evicting anything for it. The plan's evict array is
    the set of eligible candidates, not a resolved drop list: only the least-priority candidates needed
    to free the space are dropped, most-wanted held files never. `protected` infohashes are never evicted.
    `incomplete`: (infohash, path) of the unfinished downloads known to miss bytes. Only these may go without the plan
    naming them, once they stalled or no longer fit.
    `reserve` bytes stay free for models built here: a download that would use them is dropped from the decision,
    together with its evictions, so a reserve can never cause an eviction.
    `parked` (infohash -> until, from Stalls.parked) names models whose recent fetches downloaded nothing: their
    missing files are neither fetched nor counted against the budget this cycle. What is held of them is kept or
    evicted by the same rules as any other file.
    `rejected` infohashes libtorrent refused this run. A stall is not one of them: it stays in the plan until
    parking sets it aside. A rejected model's missing files take none of the budget. What is held of it follows
    the same rules as any other file."""
    decision = Decision()
    parked = parked or {}
    rejected = set() if rejected is None else rejected
    # Partials are on disk but unusable: the plan must still ask the worker to fetch them.
    held_keys = {(entry.infohash, entry.path) for entry in held if not entry.partial}
    packing = _Packing(decision, plan, held, budget_bytes, fleet_dir, protected, reserve, incomplete)
    for rank, model in enumerate(plan.models):
        if model.infohash in parked:
            continue  # nothing fetched or reserved for it this cycle; runner said so when it parked the model
        if model.infohash in rejected:
            continue  # libtorrent refused it: the same bytes fail again, so it takes none of the budget
        fitting = []
        for file in model.files:
            if (model.infohash, file.path) not in held_keys and packing.add(rank, model, file):
                fitting.append(file)
        if fitting:
            decision.jobs.append(FetchJob(model, tuple(fitting)))
    return decision

class WorkError(Exception):
    """A job failed: the lease, the source bytes, or the build did not check out."""

    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


class WorkUnreachable(WorkError):
    """A request that produced no answer this lane can act on: the site could not be reached, or it answered
    something the client cannot use, such as a 409 naming no lease. Not a job failure: the worker pauses and
    retries, escalating to a cap."""

    allow_lapse = False  # An unconfirmed release needs a full lease interval without renewal.


class LeaseLost(WorkError):
    """The build lost its lease: it lapsed, was taken away, or could not be renewed in time. The job goes
    back to the queue and may come back to this lane, so its finished files are kept."""


class Oversize(WorkError):
    """The site leased a job bigger than --max-size asked for. Skipped, with a pause: the same row may be
    offered again, so retrying it at once only spins."""


class LeaseHeld(WorkError):
    """The site answered a lease poll with 409 naming a lease this account holds, and no checkpoint here names that
    lease.

    A checkpoint naming a different lease is left alone: it is this lane's hashed files, and the next job overwrites
    it. This arm runs because of the 409 and not because of that checkpoint, and the pause ends with another poll, so
    a job offered after it is taken.

    A 409 of this kind can be a job this client refused as oversized and kept, so the same row is not offered again;
    a release the site did not take; another lane or machine on the account; or a killed run.

    The lane does not hand it back. `site.release` carries no proof of who holds the lease, so releasing one that
    may be another worker's would cancel that worker's build. It waits instead: a poll may itself count as
    activity, so the wait is a single pause longer than the 10-minute lapse, with nothing sent in between.
    Whether a poll really refreshes the lease is the site's behaviour and not verifiable from here; if it does
    not, this pause is merely slower than it needs to be."""

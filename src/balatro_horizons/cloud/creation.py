"""Holding a create whose outcome is unknown, and releasing it only on sight.

A lost response, timeout, dropped connection or 5xx may follow an accepted create,
and so may a controller crash before the Droplet ID is recorded. A fresh Droplet
can be missing from listings for a while, and the action log can show its create
in progress with no resource ID yet. Empty reads therefore prove nothing, however
long they last. The run keeps its reservation and its slot, and blocks launches,
until its Droplet is found, by run tag, by exact name, or by an ID the action log
names, carrying both tags, and its deletion is verified.

Every teardown path goes through `CreateResolver.tear_down`, so none of them can
settle such a run on empty listings and no recorded IDs. The one exception is an
adopted orphan, which always has its Droplet ID recorded first.
"""

import re
from datetime import timedelta

from .provider import NoTimeLeft, ProviderError
from .settings import droplet_name, run_tag

# Our clock and the provider's can disagree; read the action log this far further back.
CLOCK_SKEW_SECONDS = 300


def definite_rejection(error):
    """A 4xx means the API refused the request before acting; nothing was made."""
    return isinstance(error, ProviderError) and re.fullmatch(r"HTTP_4\d\d", str(error))


def never_acted(error):
    """A call that ran out of time before any attempt the API may have acted on: none was
    sent, or each was answered 429. Nothing was made, and nothing needs looking for."""
    return isinstance(error, NoTimeLeft) and not error.may_have_acted


def create_outcome_unknown(record):
    """A create was attempted, and neither a Droplet ID nor a rejection is recorded."""
    if record.create_attempted_at is None or record.create_rejected:
        return False
    return not record.resources and not record.released


class CreateResolver:
    def __init__(self, ledger, provider, settings, teardown, clock):
        self.ledger = ledger
        self.provider = provider
        self.settings = settings
        self.teardown = teardown
        self.clock = clock
        # Per run, the run-tag rows a resolve found with no tags; reconcile reports them.
        self.unverifiable = {}

    def tear_down(self, record, reason):
        """The one way in to teardown; a create with no known outcome is held instead."""
        if record.state == "create_unresolved":
            return self.resolve(record)
        if create_outcome_unknown(record):
            return self.hold(record, reason)
        return self.teardown.run(record, reason)

    def hold(self, record, reason, resolve=True):
        """Hold the create, then look for its Droplet; with `resolve` false, the run's next
        step looks instead."""
        now = self.clock()
        record.teardown_reason = reason
        record.move("create_unresolved", now, reason)
        self.ledger.save(record)
        return self.resolve(record) if resolve else record

    def resolve(self, record):
        """Tear down what is found; anything less, including nothing, keeps the hold.

        The run-tag listing, the name lookup and the action log are separate observations: a
        read that fails adds nothing, and never cancels what another read returned.
        """
        tagged = self.listing(self.provider.list_droplets, run_tag(record.run_id))
        named = self.listing(self.provider.find_droplets_by_name, droplet_name(record.run_id))
        # The provider matched these rows by our run tag, yet they show no tags, as they do to
        # a token without tag:read: they can't be told ours, and the hold stays. A name is no
        # such match, since any Droplet can carry it, so an untagged name row is never held on.
        hidden = sorted({d.id for d in tagged if not d.tags})
        if hidden:
            self.unverifiable[record.run_id] = hidden
            return record
        found = {d.id for d in tagged + named if self.owned(d, record.run_id)}
        found |= self.named_by_actions(record)
        return self.tear(record, found) if found else record

    @staticmethod
    def listing(read, key):
        """The Droplets one listing returns, or none when the read fails."""
        try:
            return read(key)
        except Exception:
            return []

    def named_by_actions(self, record):
        """Our Droplets among those the action log names by ID since the attempt.

        An in-progress create with no ID yet, or an ID that answers 404, names nothing.
        """
        since = record.create_attempted_at - timedelta(seconds=CLOCK_SKEW_SECONDS)
        try:
            actions = self.provider.list_create_actions(since)
            current = [self.provider.get_droplet(action.resource_id) for action in actions
                       if action.resource_id is not None]
        except Exception:
            return set()
        # A Droplet with another owner's tags is never touched. One read with no tags may be
        # someone else's untagged Droplet, so it isn't held on: the run-tag listing catches
        # hidden tags.
        return {d.id for d in current if d is not None and self.owned(d, record.run_id)}

    def owned(self, droplet, run_id):
        return self.settings.owner_tag in droplet.tags and run_tag(run_id) in droplet.tags

    def tear(self, record, droplet_ids):
        for droplet_id in droplet_ids:
            record.remember(droplet_id)
        return self.teardown.run(record, record.teardown_reason)

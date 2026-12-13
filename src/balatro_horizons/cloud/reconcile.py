"""The independent reconciler: safe to run from a timer while the controller is down."""

import re
import time
from contextlib import ExitStack

from .creation import CreateResolver
from .games import settle_games
from .install import stop_reason
from .ledger import RUN_ID_PATTERN, RunRecord
from .settings import run_id_from_tags, utc_now
from .teardown import Teardown

RECONCILE_LOCK_WAIT_SECONDS = 30


def stale_reason(record, now, settings):
    """Why the reconciler may tear a run down without the controller, or None."""
    if record.state in ("tearing_down", "cleanup_unverified"):
        return record.teardown_reason
    if not record.live:
        return None
    return stop_reason(record, settings, now)


def reconcile(ledger, provider, settings, *, clock=utc_now, sleep=time.sleep,
              wait_seconds=RECONCILE_LOCK_WAIT_SECONDS):
    teardown = Teardown(ledger, provider, settings, clock, sleep)
    resolver = CreateResolver(ledger, provider, settings, teardown, clock)
    # The lock is taken inside, so the teardowns' tag samples are written once it is let go.
    with teardown.held_samples(), ledger.lock(wait_seconds):
        # A live worker whose game can't be read stops the pass before anything is ended.
        ledger.check_games()
        torn = []
        for run_id in [record.run_id for record in ledger.runs() if record.live]:
            with ExitStack() as held:
                # A run with a controller step in flight is that controller's to end.
                if not ledger.claim(held, run_id):
                    continue
                record = ledger.get(run_id)
                if record.state == "create_unresolved":
                    torn.append(summary(resolver.resolve(record), resolver))
                    continue
                reason = stale_reason(record, clock(), settings)
                if reason:
                    torn.append(summary(resolver.tear_down(record, reason), resolver))
        found = reconcile_inventory(ledger, provider, settings, teardown, clock)
        settle_games(ledger, settings, clock())
        return {"runs": torn} | found


def reconcile_inventory(ledger, provider, settings, teardown, clock):
    """Read everything this controller owns: adopt orphans, watch unmatched Droplets.

    The caller holds the ledger lock. The result is recorded so the launch gate and
    status can tell a complete read from a failed one.
    """
    ledger.check_games()
    try:
        listed = provider.list_droplets(settings.owner_tag)
    except Exception:
        # A failed listing proves nothing, so it deletes nothing and closes the gate.
        ledger.save_inventory(False, clock())
        return {"orphans": [], "unmatched": [], "orphan_scan": "LIST_FAILED"}
    unverifiable = unverifiable_ids(listed, settings.owner_tag)
    if unverifiable:
        # Listed by the owner tag yet read without it, as a token without tag:read or a
        # Droplet mid-destroy shows it: no row can be told ours or another's, and the sweep
        # proves nothing.
        ledger.save_inventory(False, clock())
        return {"orphans": [], "unmatched": [], "orphan_scan": "OWNERSHIP_UNVERIFIABLE",
                "unverifiable": unverifiable}
    orphans = []
    for droplet, run_id in orphan_droplets(ledger, listed):
        with ExitStack() as held:
            # A step still settling the run may hold it; a later sweep adopts the Droplet.
            if not ledger.claim(held, run_id):
                continue
            record = adopt(ledger, run_id, droplet, clock(), settings)
            orphans.append(summary(teardown.run(record, "orphan")) | {"droplet_id": droplet.id})
    unmatched = watch_unmatched(ledger, listed, clock())
    ledger.save_inventory(True, clock())
    return {"orphans": orphans, "unmatched": unmatched, "orphan_scan": "COMPLETE"}


def unverifiable_ids(listed, owner_tag):
    """IDs of Droplets an owner-tag listing returned without the owner tag, sorted. Any one
    of them means the listing can't tell this controller's Droplets from another's."""
    return sorted(d.id for d in listed if owner_tag not in d.tags)


def usable_run_id(droplet):
    run_id = run_id_from_tags(droplet.tags)
    return run_id if run_id is not None and re.fullmatch(RUN_ID_PATTERN, run_id) else None


def orphan_droplets(ledger, owned):
    """Owner-tagged Droplets whose run tag names no live ledger run."""
    for droplet in owned:
        run_id = usable_run_id(droplet)
        if run_id is None:
            continue
        record = ledger.get(run_id)
        if record is None or not record.live:
            yield droplet, run_id


def adopt(ledger, run_id, droplet, now, settings):
    """Give an orphan a ledger run in teardown, so an unverified delete fails closed."""
    # Settle from when the provider made it; only an unknown age falls back to now. A worker
    # adopted with no record had no game.
    record = ledger.get(run_id) or RunRecord(
        run_id=run_id, games=[], state="tearing_down", created_at=droplet.created_at or now,
        deadline=now, reserved_usd=settings.worst_case_usd,
    )
    record.remember(droplet.id)
    record.teardown_reason = "orphan"
    record.teardown_started_at = now
    record.verified_at = None
    record.move("tearing_down", now, "orphan")
    ledger.save(record)
    return record


def watch_unmatched(ledger, owned, now):
    """Alert on owned Droplets with no usable run tag; they hold launches from then on.

    They are never deleted: without a run tag the both-tags filter cannot confirm them.
    With no DELETE of ours to acknowledge, no later read can show them gone.
    """
    listed = {droplet.id for droplet in owned if usable_run_id(droplet) is None}
    for droplet_id in sorted(listed):
        ledger.note_unmatched(droplet_id, now)
    return [{"droplet_id": record.droplet_id, "state": "present"}
            for record in ledger.unmatched()]


def summary(record, resolver=None):
    found = {"run_id": record.run_id, "state": record.state, "reason": record.teardown_reason}
    hidden = resolver.unverifiable.get(record.run_id) if resolver else None
    return (found | {"unverifiable": hidden}) if hidden else found

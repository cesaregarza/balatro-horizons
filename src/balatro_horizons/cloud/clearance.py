"""Clear one unmatched watch on the evidence teardown trusts for its own deletes.

`bh cloud clear-unmatched` never deletes a Droplet. Under the ledger lock it checks, in
order, and refuses at the first failure with the watch left in place: the ID is watched,
the reason is not empty, the ID has a completed destroy, it then reads 404 by ID, and it
is then missing from an owner-tag listing whose every row carries the owner tag. A
completed destroy is our acknowledged DELETE in a ledger run, or a completed destroy in
the action log that started no earlier than the watch, less the clock-skew allowance.

On success it writes a clearance record, then removes the watch. A crash between the two
leaves the hold, and a rerun finishes the job. A cleared ID that is listed again without a
run tag is watched again. A run that released the ID keeps its own hold.
"""

import json
import os
import uuid
from datetime import UTC, timedelta
from pathlib import Path

from .creation import CLOCK_SKEW_SECONDS
from .durable import sync_directory
from .reconcile import RECONCILE_LOCK_WAIT_SECONDS, unverifiable_ids
from .settings import utc_now
from .teardown import LOOKUP_SECONDS


class ClearRefused(ValueError):
    """The watch stays; the code names the check that failed."""


def clearances_dir(ledger_root):
    return Path(ledger_root) / "cleared"


def clear_unmatched(ledger, provider, settings, droplet_id, reason, *, clock=utc_now,
                    wait_seconds=RECONCILE_LOCK_WAIT_SECONDS):
    """Clear the watch on `droplet_id`, or raise ClearRefused; returns the clearance."""
    with ledger.lock(wait_seconds):
        watch = next((w for w in ledger.unmatched() if w.droplet_id == droplet_id), None)
        if watch is None:
            raise ClearRefused("UNMATCHED_NOT_WATCHED")
        if not reason.strip():
            raise ClearRefused("CLEAR_REASON_EMPTY")
        runs = ledger.runs()
        destroy = destroy_evidence(runs, provider, watch, clock)
        by_id = gone_by_id(provider, droplet_id, clock)
        listing = unlisted(provider, settings, droplet_id, clock)
        clearance = {"droplet_id": droplet_id, "found_at": watch.found_at.isoformat(),
                     "cleared_at": clock().isoformat(), "reason": reason,
                     "evidence": {"destroy": destroy, "by_id": by_id, "listing": listing}}
        clearance = record_clearance(ledger.root, watch, clearance)
        remove_watch(ledger.unmatched_dir / f"{droplet_id}.json")
    released = sorted(run.run_id for run in runs if droplet_id in run.released)
    return clearance | {"still_held_by": released}


def destroy_evidence(runs, provider, watch, clock):
    """Our acknowledged DELETE of the ID, else a completed destroy of it in the action log
    that started no earlier than the watch, less the clock-skew allowance."""
    for run in runs:
        for resource in run.resources:
            if resource.id == watch.droplet_id and resource.acknowledged_at is not None:
                return {"kind": "acknowledged_delete", "run_id": run.run_id,
                        "acknowledged_at": resource.acknowledged_at.isoformat()}
    since = watch.found_at - timedelta(seconds=CLOCK_SKEW_SECONDS)
    ends = clock() + timedelta(seconds=LOOKUP_SECONDS)

    def time_left():
        return (ends - clock()).total_seconds()

    try:
        actions = provider.list_destroy_actions(since=since, time_left=time_left)
    except Exception as error:
        # NO_TIME_LEFT is the provider's code for a read that ran out of time.
        timed_out = str(error) == "NO_TIME_LEFT"
        raise ClearRefused("DESTROY_LOG_TIMED_OUT" if timed_out else "DESTROY_LOG_FAILED") from None
    if time_left() <= 0:
        # As in teardown: a read that returns after its time shows nothing.
        raise ClearRefused("DESTROY_LOG_TIMED_OUT")
    completed = [action for action in actions
                 if action.resource_id == watch.droplet_id and action.status == "completed"]
    if not completed:
        raise ClearRefused("DESTROY_NOT_FOUND")
    in_time = [action for action in completed if action.started_at >= since]
    if not in_time:
        raise ClearRefused("DESTROY_BEFORE_WATCH")
    action = max(in_time, key=lambda found: found.started_at)
    return {"kind": "action_log", "action_id": action.id,
            "started_at": action.started_at.isoformat(), "read_at": clock().isoformat()}


def gone_by_id(provider, droplet_id, clock):
    try:
        current = provider.get_droplet(droplet_id)
    except Exception:
        raise ClearRefused("DROPLET_READ_FAILED") from None
    if current is not None:
        raise ClearRefused("DROPLET_STILL_PRESENT")
    return {"status": 404, "read_at": clock().isoformat()}


def unlisted(provider, settings, droplet_id, clock):
    try:
        listed = provider.list_droplets(settings.owner_tag)
    except Exception:
        raise ClearRefused("OWNER_LISTING_FAILED") from None
    if unverifiable_ids(listed, settings.owner_tag):
        # The inventory refuses this listing too: it can't show the ID is not ours.
        raise ClearRefused("OWNERSHIP_UNVERIFIABLE")
    if any(droplet.id == droplet_id for droplet in listed):
        raise ClearRefused("DROPLET_STILL_LISTED")
    return {"listed": False, "read_at": clock().isoformat()}


def record_clearance(ledger_root, watch, clearance):
    """Create the watch's clearance record, or return the one a crashed earlier run made.

    The record is linked into place from a synced temporary file, so it is never seen
    half-written, and an existing one is never replaced.
    """
    directory = clearances_dir(ledger_root)
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    # Synced on every run, not only on creation: a run that crashed after the mkdir left a
    # visible directory whose entry may not be durable, and the watch is removed after this.
    sync_directory(directory.parent)
    stamp = watch.found_at.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"{watch.droplet_id}-{stamp}.json"
    temporary = directory / f"{path.name}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write((json.dumps(clearance, sort_keys=True) + "\n").encode("utf8"))
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.link(temporary, path)
    except FileExistsError:
        clearance = json.loads(path.read_text())
    finally:
        os.unlink(temporary)
    sync_directory(directory)
    return clearance


def remove_watch(path):
    os.unlink(path)
    sync_directory(path.parent)

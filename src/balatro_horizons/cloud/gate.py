"""The launch gate: durable blockers, concurrency and the infrastructure budget.

Infrastructure money is bounded here on its own, apart from model spend.
"""

from datetime import timedelta


def exposure_usd(record, settings, now):
    """Settled cost once verified gone; until then the larger of reserved and elapsed."""
    if record.state == "torn_down":
        return record.settled_usd or 0.0
    elapsed_hours = (now - record.created_at).total_seconds() / 3600
    return max(record.reserved_usd, elapsed_hours * settings.hourly_price_usd)


def remaining_budget_usd(runs, settings, now):
    """Status for the current launch. Settled siblings still count until the last worker exits."""
    active = {r.pool_id or r.batch_id or r.run_id for r in runs if r.live}
    committed = sum(exposure_usd(r, settings, now) for r in runs
                    if (r.pool_id or r.batch_id or r.run_id) in active)
    return settings.infrastructure_budget_usd - committed


BLOCKING_STATES = {"cleanup_unverified": "CLEANUP_UNVERIFIED",
                   "create_unresolved": "CREATE_UNRESOLVED"}
# The live states with no alert of their own. A run still in one well past its deadline has
# lost what should have ended it: its controller, or the reconciler's passes.
OVERDUE_STATES = ("provisioning", "running", "tearing_down")


def blockers(records, settings, now):
    """The durable records that refuse launches; status shows exactly these as alerts.

    Each is read from the record that commits it, so no second write can be lost.
    Each may be billing unnoticed, and none is cleared without evidence. An unmatched watch
    clears only through `bh cloud clear-unmatched`: a completed destroy of the ID, then a
    404 by ID, then its absence from the owner-tag listing. A run left live in a state with
    no alert of its own is overdue once `now` is more than `overdue_after_minutes` past its
    deadline.
    """
    found = [{"code": BLOCKING_STATES[r.state], "run_id": r.run_id, "droplet_id": None,
              "since": r.history[-1].at} for r in records.runs if r.state in BLOCKING_STATES]
    grace = timedelta(minutes=settings.overdue_after_minutes)
    found += [{"code": "RUN_OVERDUE", "run_id": r.run_id, "droplet_id": None,
               "since": r.deadline + grace,
               "minutes_past_deadline": int((now - r.deadline).total_seconds() // 60)}
              for r in records.runs if r.state in OVERDUE_STATES and now > r.deadline + grace]
    found += [{"code": "UNMATCHED_DROPLET", "run_id": None, "droplet_id": w.droplet_id,
               "since": w.found_at} for w in records.unmatched]
    inventory = records.inventory
    if inventory is not None and not inventory.complete:
        found.append({"code": "INVENTORY_UNVERIFIED", "run_id": None, "droplet_id": None,
                      "since": inventory.at})
    return found


def launch_refusals(records, settings, now, size=1):
    """Every blocker's code, then the capacity limits for `size` more runs, which are not
    alerts."""
    reasons = list(dict.fromkeys(blocker["code"] for blocker in blockers(records, settings, now)))
    if sum(record.live for record in records.runs) + size > settings.max_concurrent_workers:
        reasons.append("CONCURRENCY_LIMIT")
    if settings.worker_reservation(size) > settings.infrastructure_limit:
        reasons.append("INFRASTRUCTURE_BUDGET")
    return reasons

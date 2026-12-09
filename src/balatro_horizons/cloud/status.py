"""The status report `bh cloud status` prints and the dashboard shows: one function, two readers.

It reads only the durable records and the launch gate's own functions. It never builds a
provider client, and reading creates no directory and no lock. `bh cloud alert` posts the
alerts of this same report to the phone.
"""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from .gate import blockers, exposure_usd, launch_refusals, remaining_budget_usd
from .launch.identity import ledger_view
from .ledger import Ledger, SeededSummary
from .model_spend import read_spend, spend_path, totals
from .settings import load_settings

ALERT_MESSAGES = {
    "CLEANUP_UNVERIFIED": "Cleanup of run {run_id} is unverified. New launches are refused "
                          "until a later sweep verifies its Droplets are gone.",
    "CREATE_UNRESOLVED": "The create for run {run_id} may have succeeded. New launches are "
                         "refused until its Droplet is found and its deletion verified; "
                         "empty reads never clear it.",
    "UNMATCHED_DROPLET": "Droplet {droplet_id} is one this controller may not delete: it lost "
                         "its run's tags, or carries the owner tag with no usable run tag. New "
                         "launches are refused until `bh cloud clear-unmatched {droplet_id}` "
                         "clears it on a completed destroy, a 404 and no owner-tag listing.",
    "INVENTORY_UNVERIFIED": "The last read of the owned inventory failed or couldn't show "
                            "ownership tags. New launches are refused until a complete read.",
    "RUN_OVERDUE": "Run {run_id} is still live {minutes_past_deadline} minutes past its "
                   "deadline: neither its controller nor a reconcile has ended it. New "
                   "launches are refused until it is torn down.",
}


class CloudStatusError(Exception):
    """No settings file was given, or a record or the settings could not be read; the code
    names which."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def active_alerts(records, settings, now):
    """One alert per durable blocker, from the same records the launch gate reads. Each
    names the Droplets its run's record holds, if it has a run."""
    droplets = {record.run_id: sorted(record.resource_ids()) for record in records.runs}
    return [blocker | {"since": blocker["since"].isoformat(),
                       "droplet_ids": droplets.get(blocker["run_id"], []),
                       "message": ALERT_MESSAGES[blocker["code"]].format(**blocker)}
            for blocker in blockers(records, settings, now)]


def episode_of(record):
    """A play run's imported episode, as status shows it: its ID and its outcome."""
    summary = record.episode_summary
    return None if summary is None else {"episode_id": summary.episode_id,
                                         "outcome": summary.outcome}


def model_of(ledger_root, record):
    """A model run's agent, model, cap and link, and its spend: the record's final copy, or
    while the run lasts, its proxy's file as it stands. Measured spend and held exposure
    are apart."""
    run = record.model_run
    spend = record.model_spend
    if spend is None:
        found = read_spend(spend_path(ledger_root, record.run_id))
        spend = None if found is None else totals(found)
    return {"agent": run.agent, "model": run.model, "cap_usd": run.max_episode_cost_usd,
            "link": record.model_link,
            "spend": None if spend is None else spend.model_dump(mode="json")}


def by_batch(runs):
    """The runs with each batch's together, the batches in the order their first run comes."""
    order = {}
    for record in runs:
        order.setdefault(record.batch, len(order))
    return sorted(runs, key=lambda record: order[record.batch])


def status_report(ledger, settings, now):
    # Each kind of record is read once, and every field built from it uses that one read.
    records = ledger.read()
    runs, inventory = records.runs, records.inventory
    refusals = launch_refusals(records, settings, now)
    return {
        "read_at": now.isoformat(),
        # Which store this is, so the dashboard and the launcher can be checked against it.
        "ledger": ledger_view(ledger.root),
        "launches": "REFUSED" if refusals else "ALLOWED",
        "refusals": refusals,
        "alerts": active_alerts(records, settings, now),
        "workers": {"live": sum(record.live for record in runs),
                    "max": settings.max_concurrent_workers},
        "inventory": None if inventory is None else {
            "complete": inventory.complete, "checked_at": inventory.at.isoformat()},
        "budget_usd": {
            "total": settings.infrastructure_budget_usd,
            "remaining": round(remaining_budget_usd(runs, settings, now), 6),
            "worst_case_per_run": round(settings.worst_case_usd, 6),
        },
        "runs": [run_row(ledger.root, record, settings, now) for record in by_batch(runs)],
    }


class SeededRow(BaseModel):
    """A seeded run as status shows it: its codes and costs and its typed summary, and
    nothing that names or locates its game: no episode, archive digest, seed reference or
    slot."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    batch_id: str
    classification: Literal["seeded"]
    state: str
    created_at: str
    deadline: str
    teardown_reason: str | None
    results_copy: str | None
    store_import: str | None
    summary: SeededSummary | None
    cost_usd: float
    reserved_usd: float
    settled_usd: float | None
    model: dict | None = None


def run_row(ledger_root, record, settings, now):
    row = {
        "run_id": record.run_id, "batch_id": record.batch, "state": record.state,
        "created_at": record.created_at.isoformat(), "deadline": record.deadline.isoformat(),
        "teardown_reason": record.teardown_reason, "results_copy": record.results_copy,
        "store_import": record.store_import,
        # The gate's own estimate, so the runs add up to the total less the remainder.
        "cost_usd": round(exposure_usd(record, settings, now), 6),
        "reserved_usd": record.reserved_usd, "settled_usd": record.settled_usd,
    } | ({} if record.model_run is None else {"model": model_of(ledger_root, record)})
    if record.classification != "seeded":
        configuration = ({} if record.configuration is None
                         else {"configuration": record.configuration.model_dump()})
        return row | configuration | {"episode": episode_of(record)}
    return SeededRow.model_validate(row | {"classification": "seeded",
                                           "summary": record.seeded_summary}).model_dump(
        mode="json", exclude_unset=True)


def read_settings(settings_path):
    """The settings file, read fresh from disk. A missing path, or a file that cannot be read,
    is an error with a named code."""
    if settings_path is None:
        # load_settings would fall back to the checked-in file, whose budget, price and run
        # hours belong to no particular controller: its report would look healthy and be wrong.
        raise CloudStatusError("CLOUD_SETTINGS_UNBOUND")
    try:
        return load_settings(settings_path)
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise CloudStatusError("CLOUD_SETTINGS_INVALID") from error


def read_report(data_dir, settings, now):
    """The report at `now` for a data directory, its records read fresh from disk. A record
    that cannot be read is an error with a named code."""
    try:
        return status_report(Ledger(Path(data_dir) / "cloud"), settings, now)
    except (OSError, ValueError) as error:
        raise CloudStatusError("CLOUD_LEDGER_UNREADABLE") from error


def read_status(data_dir, settings_path, now):
    """The report at `now` for a data directory and a settings file, both read fresh from disk
    on every call, as `bh cloud status --data-dir DATA_DIR --cloud-config SETTINGS_PATH` reads
    them.

    A missing settings path, or a record or settings file that cannot be read, is an error
    with a named code. It is never reported as an empty list, which would read as "nothing
    is running".
    """
    return read_report(data_dir, read_settings(settings_path), now)

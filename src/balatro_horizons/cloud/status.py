"""The status report `bh cloud status` prints and the dashboard shows: one function, two readers.

It reads only the durable records and the launch gate's own functions. It never builds a
provider client, and reading creates no directory and no lock. `bh cloud alert` posts the
alerts of this same report to the phone.
"""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from .games import ids
from .gate import blockers, exposure_usd, launch_refusals, remaining_budget_usd
from .launch.identity import ledger_view
from .ledger import GameRecord, Ledger, SeededSummary, never_admitted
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


def episode_of(game):
    """A play game's imported episode, as status shows it: its ID and its outcome."""
    summary = game.episode_summary
    return None if summary is None else {"episode_id": summary.episode_id,
                                         "outcome": summary.outcome}


def model_of(ledger_root, game):
    """A model game's agent, model, cap and link, and its spend: the game's final copy, or
    while the game lasts, its proxy's file as it stands. Measured spend and held exposure
    are apart."""
    run = game.model_run
    spend = game.model_spend
    if spend is None:
        found = read_spend(spend_path(ledger_root, game.game_id))
        spend = None if found is None else totals(found)
    return {"agent": run.agent, "model": run.model, "cap_usd": run.max_episode_cost_usd,
            "link": game.model_link,
            "spend": None if spend is None else spend.model_dump(mode="json")}


def joined(runs, found):
    """Each worker with its game, from one read of the games: a worker given none, or one
    torn down whose game file is gone, shows none."""
    by_id = {game.game_id: game for game in found}
    pairs = []
    for record in runs:
        named = ids(record)
        game = by_id.get(named[-1]) if named else None
        pairs.append((record, game if game is not None and game.worker_id == record.run_id
                      else None))
    return pairs


def by_batch(pairs):
    """The workers with each batch's together, the batches in the order their first game
    comes; a worker without a game is its own."""
    def batch(pair):
        record, game = pair
        return record.run_id if game is None else game.batch

    order = {}
    for pair in pairs:
        order.setdefault(batch(pair), len(order))
    return sorted(pairs, key=lambda pair: order[batch(pair)])


def action_count(game):
    """Imported counts are definitive. Older workers only sent heartbeats during play."""
    if not game:
        return None
    if game.seeded_summary:
        return game.seeded_summary.actions
    latest = game.worker_status.actions if game.worker_status else 0
    return max(game.actions_seen, latest) or None


def pool_stop_reason(pool):
    """Give the first stop its own preceding cause, ignoring later teardown failures."""
    failures = {}
    reason = None
    for event in pool.history:
        if event.action == "reset_failed":
            failures[event.game] = event.reason
        if event.action == "end":
            reason = (failures.get(event.game, "RESET_UNVERIFIED")
                      if event.reason == "reset_unverified" else None)
        if event.action == "stop":
            return reason if event.reason == "GAME_FAILED" and reason else event.reason
    return None


def attempt(game, number, role, machines, never_started=False):
    """A position's attempt other than the one it shows, by its number at that position and its
    role: replaced by the shown attempt, or an extra after it. Its imported outcome, how it
    ended when it has none, its state while it plays, or that it never started."""
    from .scores import ending

    if never_started:
        return {"attempt": number, "role": role,
                "worker": machines.get(game.worker_id) if game else None, "state": None,
                "outcome": None, "ending": "never_started", "actions": 0, "paid_calls": 0,
                "model_usd": 0.0, "exposure_usd": 0.0}
    summary, spend = game.seeded_summary, game.model_spend
    return {"attempt": number, "role": role, "worker": machines[game.worker_id], "state": game.state,
            "outcome": summary.outcome if summary else None,
            "ending": ending(game) if game.ended and not summary else None,
            "actions": summary.actions if summary else game.actions_seen,
            "paid_calls": spend.paid_calls if spend else 0,
            "model_usd": spend.measured_usd if spend else 0.0,
            "exposure_usd": spend.exposure_usd if spend else 0.0}


def pool_rows(ledger, records, settings, now):
    """All attempts, in plan order. The machine bill appears once per physical worker."""
    from .continuation import chains, reports, scored_attempts, void
    from .scores import ScoreArchive, benchmark_state, played, scored

    archive = ScoreArchive.read(ledger.root)

    workers = {w.run_id: w for w in records.runs}
    games = {g.game_id: g for g in records.games}
    for pool, retired in reports(ledger, games, workers, archive.pools):
        owners = [workers[name] for name in pool.workers if name in workers]
        machines = {name: i for i, name in enumerate(pool.workers, 1)}
        costs = [exposure_usd(worker, settings, now) for worker in owners]
        rows = []
        stop = pool_stop_reason(pool)
        later, shown = chains(pool), scored_attempts(pool, games, workers)
        for i, name in enumerate(pool.order):
            game = games.get(shown[name])
            state = "queued" if pool.state in ("binding", "running") else "not_run"
            if game:
                state = "not_run" if game.ended and not played(game) else game.state
            model = model_of(ledger.root, game) if game and game.model_run else None
            spend = model and model.get("spend")
            summary = game and game.seeded_summary
            rows.append({
                "number": i + 1, "worker": machines.get(game.worker_id) if game else None,
                "seed_number": i // max(1, len(pool.variants)) + 1,
                "variant": i % len(pool.variants) if pool.variants else None,
                "state": state,
                "result": game.result if game else None,
                "outcome": summary.outcome if summary else None,
                "evidence": summary.evidence if summary else None,
                "scored": bool(not retired and pool.variants and scored(
                    ledger.root, game, pool.variants[i % len(pool.variants)])),
                "actions": action_count(game),
                "last_progress_at": (game.grace_from.isoformat()
                                     if game and not game.ended and game.grace_from else None),
                "import": game.store_import if game else None,
                "model_usd": spend["measured_usd"] if spend else None,
                "paid_calls": spend["paid_calls"] if spend else None,
                "exposure_usd": spend["exposure_usd"] + spend["open_usd"] if spend else None,
                # A model game with no spend book never opened its proxy, so nothing could be
                # reserved for it: once it ends unstarted, nothing is pending.
                "model_pending": bool(model and not (spend and spend["final"])
                                      and (spend or state != "not_run")),
                "started_at": game.start_sent_at.isoformat() if game and game.start_sent_at else None,
            })
            if name in later:
                tried = [name, *later[name]]
                scored_at = tried.index(shown[name])
                rows[-1]["previous"] = [
                    attempt(games.get(a), n + 1, "replaced" if n < scored_at else "extra", machines,
                            void(pool, games, workers, a))
                    for n, a in enumerate(tried)
                    if n != scored_at and (a in games or void(pool, games, workers, a))]
        attempts = rows + [p for r in rows for p in r.get("previous", [])]
        state = benchmark_state(pool, sum(r["scored"] for r in rows))
        yield {"state": state, "created_at": pool.history[0].at.isoformat(),
               "request_id": pool.request_id, "stake": pool.stake, "archived": retired,
               "workers": len(pool.workers), "live": sum(w.live for w in owners),
               "reason": None if state == "complete" else stop,
               "queue": pool.queue, "variants": [v.model_dump() for v in pool.variants],
               "games": rows, "model_pending": any(r["model_pending"] for r in rows),
               "exposure_usd": round(sum(r["exposure_usd"] or 0 for r in attempts), 6),
               "model_usd": round(sum(r["model_usd"] or 0 for r in attempts), 6),
               "model_cap_usd": pool.model_cap_usd, "cap_scope": pool.cap_scope,
               "infrastructure_cap_usd": pool.infrastructure_cap_usd,
               "infrastructure_usd": round(sum(costs), 6)}


def status_report(ledger, settings, now):
    # Each kind of record is read once, and every field built from it uses that one read.
    records = ledger.read()
    runs, inventory, found = records.runs, records.inventory, records.games
    workers = {record.run_id: record for record in runs}
    refusals = launch_refusals(records, settings, now)
    benchmarks = list(pool_rows(ledger, records, settings, now))
    active = next((row for row in benchmarks if row["live"]), None)
    limit = (active and active["infrastructure_cap_usd"]) or settings.infrastructure_budget_usd
    remaining = (limit - active["infrastructure_usd"] if active
                 else remaining_budget_usd(runs, settings, now))
    return {
        "read_at": now.isoformat(),
        "benchmarks": benchmarks,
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
            "total": limit,
            "remaining": round(remaining, 6),
            "historical_settled": round(sum(w.settled_usd or 0 for w in runs), 6),
            # A worker's reservation, under the name its readers know.
            "worst_case_per_run": round(settings.worst_case_usd, 6),
        },
        "runs": [run_row(ledger.root, record, game, settings, now)
                 for record, game in by_batch(joined(runs, found))],
        # Games whose admission did not finish, so they had no Droplet and never started.
        "not_admitted": sorted(game.game_id for game in found
                               if never_admitted(game, workers.get(game.worker_id))),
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
    result: str | None
    results_copy: str | None
    store_import: str | None
    summary: SeededSummary | None
    cost_usd: float
    reserved_usd: float
    settled_usd: float | None
    model: dict | None = None


def run_row(ledger_root, record, game, settings, now):
    """A worker's row, with its game's: the worker's teardown reason says why the machine
    ended, and `result` how its game did."""
    game = game or GameRecord(game_id=record.run_id, worker_id=record.run_id, state="ended",
                              result=None)
    row = {
        "run_id": record.run_id, "batch_id": game.batch, "state": record.state,
        "created_at": record.created_at.isoformat(), "deadline": record.deadline.isoformat(),
        "teardown_reason": record.teardown_reason, "result": game.result,
        "results_copy": game.results_copy, "store_import": game.store_import,
        # The gate's own estimate, so the runs add up to the total less the remainder.
        "cost_usd": round(exposure_usd(record, settings, now), 6),
        "reserved_usd": record.reserved_usd, "settled_usd": record.settled_usd,
    } | ({} if game.model_run is None else {"model": model_of(ledger_root, game)})
    if game.classification != "seeded":
        configuration = ({} if game.configuration is None
                         else {"configuration": game.configuration.model_dump()})
        return row | configuration | {"episode": episode_of(game)}
    return SeededRow.model_validate(row | {"classification": "seeded",
                                           "summary": game.seeded_summary}).model_dump(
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

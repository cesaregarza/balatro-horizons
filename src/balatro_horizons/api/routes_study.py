"""The Study tab: each plan's study view, which `bh results view` publishes beside its plan,
with live fields joined from one ledger read through the view's crosswalk.

Everyone the tailnet dashboard admits can read these routes: the operator header is no
identity gate. So every response is the view's own typed models and holds no run, game or
worker ID, no reason or evidence text, no path and no file content, on success or error.
Live fields enrich the rows the writer placed; they never add a row or change a count. Nothing
here opens the private root or imports code that does.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from balatro_horizons.cloud.gate import exposure_usd
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.scores import ScoreArchive
from balatro_horizons.cloud.settings import utc_now
from balatro_horizons.cloud.status import CloudStatusError, model_of, read_settings
from balatro_horizons.results.view import (
    Hex32,
    Live,
    Strict,
    Study,
    Time,
    View,
    Worker,
    age_seconds,
    planned_ids,
    read_envelope,
    stale,
    utc_second,
)

from .middleware import require_operator

router = APIRouter()


class Listed(Strict):
    plan_id: Hex32
    computed_at: Time | None = None
    age_seconds: int | None = None
    stale: bool | None = None
    # A refusal's code only, never its path or content.
    error: Annotated[str, Field(pattern=r"^STUDY_[A-Z_]{1,60}$")] | None = None


def live(ledger_root, worker, game, settings, now):
    """Every live field the tab shows, from the attempt's ledger records and nowhere else:
    what the game reported and spent from its game record, the machine's state and cost from
    its worker's. Unavailable unless the ledger holds both."""
    if worker is None or game is None:
        return Live(available=False)
    status = game.worker_status
    model = None if game.model_run is None else model_of(ledger_root, game)
    spend = None if model is None else model["spend"]
    started = None if status is None else status.started_at.get(status.stage)
    return Live(
        available=True, run_state=worker.state,
        worker=None if status is None else Worker(
            stage=status.stage, state=status.state, actions=status.actions, beats=status.beats,
            started_at=None if started is None else utc_second(started)),
        model_spend_usd=None if spend is None else spend["measured_usd"],
        model_exposure_usd=None if spend is None else spend["exposure_usd"] + spend["open_usd"],
        model_cap_usd=None if model is None else model["cap_usd"],
        infrastructure_usd=None if settings is None or worker.pool_id else round(
            exposure_usd(worker, settings, now), 6))


def refused(code, status=503):
    return JSONResponse({"error": code}, status_code=status)


@router.get("/api/study", dependencies=[Depends(require_operator)])
def study_plans(request: Request):
    """Each plan with a view, the newest computed first; one that can't be read is listed
    with its code, last."""
    root, now = request.app.state.store.root, utc_now()
    try:
        archived = ScoreArchive.read(root / "cloud").studies
        ids = [key for key in planned_ids(root) if key not in archived]
    except (OSError, ValueError):
        return refused("STUDY_VIEWS_UNREADABLE")
    read, failed = [], []
    for plan_id in ids:
        try:
            projection = read_envelope(root, plan_id).projection
        except ValueError as error:
            failed.append(Listed(plan_id=plan_id, error=str(error)))
            continue
        read.append(Listed(plan_id=plan_id, computed_at=projection.computed_at,
                           age_seconds=age_seconds(projection, now),
                           stale=stale(projection, now)))
    read.sort(key=lambda row: row.computed_at, reverse=True)
    return [row.model_dump(mode="json", exclude_none=True) for row in read + failed]


@router.get("/api/study/{plan_id}", dependencies=[Depends(require_operator)])
def study_plan(plan_id: str, request: Request):
    state = request.app.state
    try:
        archived = ScoreArchive.read(state.store.root / "cloud").studies
    except (OSError, ValueError):
        return refused("STUDY_VIEWS_UNREADABLE")
    if plan_id in archived:
        return refused("STUDY_VIEW_MISSING", 404)
    try:
        envelope = read_envelope(state.store.root, plan_id)
    except ValueError as error:
        code = str(error)
        return refused(code, {"STUDY_VIEW_MISSING": 404, "STUDY_PLAN_ID_INVALID": 400}.get(
            code, 503))
    try:
        settings = None if state.cloud_config is None else read_settings(state.cloud_config)
        ledger = Ledger(state.store.root / "cloud")
        found = joined(envelope, ledger.read(), ledger.root, settings, utc_now())
    except CloudStatusError as error:
        return refused(error.code)
    except (OSError, ValueError):
        # A record or a spend file that can't be read, or a damaged ledger (LedgerDamaged is
        # a ValueError); never a partial page.
        return refused("CLOUD_LEDGER_UNREADABLE")
    return found.model_dump(mode="json")


def joined(envelope, records, ledger_root, settings, now):
    """The projection as served: its own fields, each placed attempt with its live fields
    keyed by the full slot key, and the times. The crosswalk names each attempt's game (a
    run in the shape before workers is its own game), and the game names its worker."""
    projection = envelope.projection
    game_of = {link.key: link.run_id for link in envelope.crosswalk.links}
    games = {game.game_id: game for game in records.games}
    workers = {record.run_id: record for record in records.runs}

    def attempt_live(key):
        game = games.get(game_of.get(key))
        worker = None if game is None else workers.get(game.worker_id)
        return live(ledger_root, worker, game, settings, now)

    slots = [slot.model_copy(update={"attempts": [item.model_copy(update={
        "live": attempt_live((slot.condition, slot.label, slot.replicate, item.attempt))})
        for item in slot.attempts]}) for slot in projection.slots]
    shown = {name: getattr(projection, name) for name in View.model_fields}
    return Study.model_validate(shown | {
        "slots": slots, "age_seconds": age_seconds(projection, now),
        "stale": stale(projection, now), "live_read_at": utc_second(now)})

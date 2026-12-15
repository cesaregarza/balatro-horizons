"""The cloud runner's status, read fresh from the durable records and the controller's
settings file on every request."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from balatro_horizons.cloud.scores import benchmark_scores
from balatro_horizons.cloud.settings import utc_now
from balatro_horizons.cloud.status import CloudStatusError, read_status

from .middleware import require_operator

router = APIRouter()


@router.get("/api/cloud/status", dependencies=[Depends(require_operator)])
def cloud_status(request: Request):
    """The report `bh cloud status` prints for the dashboard's data directory and the settings
    file `bh review --cloud-config` named. The server keeps none of it between requests."""
    state = request.app.state
    try:
        return read_status(state.store.root, state.cloud_config, utc_now())
    except CloudStatusError as error:
        return JSONResponse({"error": error.code}, status_code=503)


@router.get("/api/cloud/scores", dependencies=[Depends(require_operator)])
def cloud_scores(request: Request):
    """One aggregate per launch, independent of cloud credentials or launch access. Launches
    on the same games and stake are grouped by the settings file `bh review --cloud-config`
    named; without one, each launch stands alone."""
    state = request.app.state
    try:
        return benchmark_scores(state.store.root, state.cloud_config)
    except (OSError, ValueError):
        return JSONResponse({"error": "CLOUD_LEDGER_UNREADABLE"}, status_code=503)

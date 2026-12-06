"""Bootstrap and operator configuration routes."""

import hashlib
import json
import os

from fastapi import APIRouter, Depends, Request

from balatro_horizons.config import Config
from balatro_horizons.storage.journal import atomic_json

from .middleware import require_operator
from .models import SettingsInput

router = APIRouter()
# Routes that act for the operator. View-only mode never mounts them.
actions = APIRouter()
# Agent names RunService runs as built-in players; a configured model may not use one.
BUILT_IN_PLAYERS = frozenset({"heuristic", "random_legal", "human"})


def model_revision(model):
    """Content hash of one configured model record, as the browser displayed it."""
    return hashlib.sha256(json.dumps(model.model_dump(), sort_keys=True).encode()).hexdigest()


def public_config(config):
    revisions = {key: model_revision(model) for key, model in config.models.items()}
    return {**config.public(), "model_revisions": revisions}


@router.get("/api/bootstrap")
def bootstrap(request: Request):
    """The token is acceptable here because the supported bind is loopback."""
    config = request.app.state.config
    return {
        "operator_token": request.app.state.operator_token,
        "config": public_config(config),
        "workbench": config.workbench_enabled,
        "view_only": request.app.state.view_only,
        "cloud_launch": request.app.state.launch is not None,
        "paid_credentials": {
            name: bool(os.environ.get(key))
            for name, key in (("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"))
        },
    }


@actions.put("/api/settings", dependencies=[Depends(require_operator)])
def update_settings(request: Request, data: SettingsInput):
    state = request.app.state
    if state.runs.thread and state.runs.thread.is_alive():
        raise ValueError("WORKER_BUSY")
    if BUILT_IN_PLAYERS & set(data.models):
        raise ValueError("RESERVED_MODEL_ALIAS")
    state.config = Config.model_validate(
        {**state.config.model_dump(), **data.model_dump(exclude_unset=True)}
    )
    atomic_json(state.settings_path, state.config.model_dump())
    return public_config(state.config)

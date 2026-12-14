"""Validated request models for the HTTP boundary.

Keeping these models separate from route registration makes the application
factory small and gives the CLI and browser the same strict input contract.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from balatro_horizons.cloud.launch.records import Selection
from balatro_horizons.cloud.settings import DEFAULT_STAKE, Stake
from balatro_horizons.cost_limits import DollarCap, require_capped_defaults
from balatro_horizons.harness.context.freeze import validate_choice


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunInput(Input):
    agent: str = "heuristic"
    offline: bool = True
    calibration: bool = False
    seed: str | None = Field(default=None, min_length=1, max_length=32, pattern=r"^[A-Za-z0-9]+$")
    preset: Literal["pilot", "smoke"] | None = None
    deck: str | None = None
    stake: str | None = None
    cost_override: Literal[10, "uncapped"] | None = None
    confirm_uncapped: bool = Field(default=False, strict=True)
    model_settings: dict | None = None
    model_revision: str | None = None

    @field_validator("deck", "stake")
    @classmethod
    def standard_game_choice(cls, value, info):
        return validate_choice(value, info.field_name)

    @model_validator(mode="after")
    def confirmed_cost_override(self):
        if self.preset is not None and (self.deck is not None or self.stake is not None):
            raise ValueError("PRESET_WITH_EXPLICIT_CONFIGURATION")
        if self.cost_override == "uncapped" and not self.confirm_uncapped:
            raise ValueError("UNCAPPED_CONFIRMATION_REQUIRED")
        return self


class OpenReview(Input):
    episode_id: str
    retrospective: bool = False
    prior_seed_exposure: bool = False


class OperatorEpisodes(Input):
    episode_ids: list[str]


class OpenExplorer(Input):
    episode_id: str
    retrospective: bool = False
    prior_seed_exposure: bool = False
    include_view: bool = True


class SeekReview(Input):
    decision: int = Field(ge=0, strict=True)


class BranchInput(Input):
    episode_id: str
    decision: int = Field(ge=0)
    mode: Literal[
        "agent_continue", "single_action_override", "short_human_sequence", "human_takeover"
    ]
    actions: list[dict] = Field(default_factory=list, max_length=20)
    confirm_uncapped: bool = Field(default=False, strict=True)


class PanelInput(Input):
    count: int = Field(default=20, ge=1, le=200)


class BatchInput(Input):
    panel_id: str
    agents: list[str] = Field(min_length=1, max_length=10)
    replicates: int = Field(default=2, ge=1, le=10)


class BatchRun(Input):
    offline: bool = True


class VerifyInput(Input):
    mode: Literal["checkpoint", "seed_prefix", "checkpoint_probe"] = "checkpoint"
    episode_id: str
    decision: int = Field(ge=0)
    probe_action: dict | None = None


class BudgetContinuationInput(Input):
    combined_cap_usd: DollarCap | None = None
    additional_cost_usd: Literal[10] | None = None
    parent_terminal_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    authorize_paid: bool = Field(default=False, strict=True)
    confirm_uncapped: bool = Field(default=False, strict=True)
    accept_compatible_update: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def explicit_funding(self):
        if (self.combined_cap_usd is None) == (self.additional_cost_usd is None):
            raise ValueError("ONE_BUDGET_OVERRIDE_REQUIRED")
        if not self.authorize_paid:
            raise ValueError("BUDGET_PLAN_AUTHORIZATION_REQUIRED")
        if self.additional_cost_usd is not None or self.combined_cap_usd == "uncapped":
            if not self.plan_hash:
                raise ValueError("BUDGET_PLAN_AUTHORIZATION_REQUIRED")
        if self.combined_cap_usd == "uncapped" and not self.confirm_uncapped:
            raise ValueError("UNCAPPED_CONFIRMATION_REQUIRED")
        return self


class RestoreInput(Input):
    parent_head: str = Field(pattern=r"^[a-f0-9]{64}$")
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    authorize_paid: bool = Field(default=False, strict=True)
    accept_compatible_update: bool = Field(default=False, strict=True)
    confirm_uncapped: bool = Field(default=False, strict=True)


class SettingsInput(Input):
    skills: Literal["balatro-guide-v1", "none"] = "balatro-guide-v1"
    budgets: dict
    models: dict

    @model_validator(mode="after")
    def capped_defaults(self):
        require_capped_defaults(self.budgets.get("max_episode_cost_usd"),
                                self.budgets.get("max_batch_cost_usd"))
        return self


class BenchmarkPreview(Input):
    stake: Stake = DEFAULT_STAKE
    preset: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    count: int = Field(ge=1, strict=True)
    benchmark: Selection


class LaunchStart(Input):
    stake: Stake = DEFAULT_STAKE
    benchmark: Selection | None = None
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    preset: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    # Bounded by the operator's setting, which the start checks before it expands run IDs.
    count: int = Field(ge=1, strict=True)
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class LaunchConfirm(Input):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    # The passkey's answer in the standard JSON form; the routes check its shape.
    assertion: dict

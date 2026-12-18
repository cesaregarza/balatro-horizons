"""Shared harness defaults and validated operator overrides.

Edit defaults here, then restart with matching certification. Episode YAML and
saved operator settings override model defaults; existing runs freeze their
resolved configuration. Never pass the whole operator config to a player.
"""

import math
from datetime import date
from pathlib import Path
from typing import ClassVar, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from balatro_horizons.cost_limits import DollarCap, require_capped_defaults
from balatro_horizons.game.environment import Environment

ROOT = Path(__file__).resolve().parents[2]
# Where this machine's game runs. git ignores private/, and a machine without the file,
# such as the Windows laptop, keeps each config's own values.
MACHINE_FILE = ROOT / "private/machine.yaml"
MACHINE_FIELDS = ("platform", "runtime", "launch_timeout_seconds")

# Transport bytes, model tokens, and dollar reservations have independent units.
DEFAULT_INPUT_TOKEN_LIMIT = 32_768
# A tool follow-up carries the provider's opaque continuation back verbatim.
# Use the same transport envelope in both directions. Provider counts still
# decide input eligibility, and saved or explicit byte limits still win.
PROVIDER_MESSAGE_BYTES = 32 * 1024 * 1024
DEFAULT_REQUEST_BYTE_LIMIT = PROVIDER_MESSAGE_BYTES
INPUT_TOKEN_SAFETY_MARGIN = 512
CONTEXT_FRAMING_BYTES = 4_096
CONTEXT_SETTINGS_BYTES = 1_024

# Public context and retrieval. These are protocol defaults, not game mechanics.
RECENT_PUBLIC_EVENT_LIMIT = 20
AUTOMATIC_PUBLIC_EVENT_COUNT = 2
EVENT_SUMMARY_CHARACTERS = 240
HELPER_PAGE_BYTES = 2_048
RETAINED_HELPER_RESULTS = 3
NOTEBOOK_KEY_MIN = 1
NOTEBOOK_KEY_MAX = 64
WORKING_MEMORY_DECISIONS = 3
WORKING_MEMORY_BYTES = 24_576
WORKING_MEMORY_HELPER_BYTES = 4_096
DEFAULT_GUIDE_PAGE_BYTES = 4_096
DEFAULT_HISTORY_PAGE_EVENTS = 10
MAX_HISTORY_PAGE_EVENTS = 20
SKILL_DESCRIPTION_PREVIEW_CHARACTERS = 160
ALWAYS_LOADED_MAX_BYTES = 1_024

# Agent-authored fields: keep tool schemas and action validation in agreement.
MAX_MEMORY_CHARACTERS = 4_096
MAX_DECISION_NOTE_CHARACTERS = 512
MAX_ARITHMETIC_CHARACTERS = 256
MAX_ABORT_REASON_CHARACTERS = 256
MAX_ARITHMETIC_NODES = 64

# Provider transport is independent of the Windows game bridge's timeout below.
PROVIDER_TIMEOUT_SECONDS = 90


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


# An overloaded provider's default retry schedule: the attempts in all, and the wait before
# the second, doubled before each later one up to the cap, each wait then moved by up to
# the jitter's share either way.
OVERLOAD_ATTEMPTS = 5
OVERLOAD_BACKOFF_SECONDS = 5.0
OVERLOAD_BACKOFF_CAP_SECONDS = 40.0
OVERLOAD_JITTER = 0.2
# The longest any one retry waits, a provider's own retry-after included.
MAX_RETRY_DELAY_SECONDS = 60.0
# The most an overload schedule may wait in all within one provider exchange. Each wait
# counts at its longest: the backoff cap moved up by the jitter, or a retry-after at its
# own cap, whichever is longer. The default's four waits come to 240 seconds; the limit
# keeps a configured schedule from holding a game far past what a passing overload needs.
MAX_OVERLOAD_WAIT_SECONDS = 300.0


class Limits(Options):
    # Each of these is left out of the dump while unset, so limits without them keep their
    # dump and every hash taken of it; unset, the default schedule above applies.
    LATER: ClassVar = ("overload_attempts", "overload_backoff_seconds",
                       "overload_backoff_cap_seconds")

    max_game_actions: int = Field(default=1500, ge=1)
    max_provider_calls: int = Field(default=2000, ge=1)
    max_helper_calls_per_decision: int = Field(default=8, ge=0)
    max_input_tokens_per_call: int = Field(default=DEFAULT_INPUT_TOKEN_LIMIT, ge=128)
    max_request_bytes: int = Field(default=DEFAULT_REQUEST_BYTE_LIMIT, ge=1024)
    max_output_tokens_per_call: int = Field(default=32_768, ge=64)
    max_consecutive_invalid_actions: int = Field(default=3, ge=1)
    max_transport_attempts: int = Field(default=3, ge=1, le=3)
    memory_max_characters: int = Field(
        default=MAX_MEMORY_CHARACTERS, ge=0, le=MAX_MEMORY_CHARACTERS
    )
    paid_calls_enabled: bool = False
    max_episode_cost_usd: DollarCap | None = None
    max_batch_cost_usd: DollarCap | None = None
    # An overloaded provider's retry schedule, apart from every other retryable failure's.
    overload_attempts: int | None = Field(default=None, ge=1)
    overload_backoff_seconds: float | None = Field(default=None, gt=0)
    overload_backoff_cap_seconds: float | None = Field(default=None, gt=0)

    @model_serializer(mode="wrap")
    def without_unset_later_fields(self, handler):
        data = handler(self)
        for name in self.LATER:
            if getattr(self, name) is None:
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def overload_schedule_fits_its_limit(self):
        """The cap covers its base, and the schedule's waits, each at its longest, stay
        within the stated limit."""
        if self.overload_backoff_cap < self.overload_backoff:
            raise ValueError("overload_backoff_cap_seconds is below overload_backoff_seconds")
        longest = max(self.overload_backoff_cap * (1 + OVERLOAD_JITTER), MAX_RETRY_DELAY_SECONDS)
        if (self.overload_attempt_limit - 1) * longest > MAX_OVERLOAD_WAIT_SECONDS:
            raise ValueError(f"the overload schedule may wait longer than "
                             f"{MAX_OVERLOAD_WAIT_SECONDS:g} seconds")
        return self

    @property
    def overload_attempt_limit(self):
        return OVERLOAD_ATTEMPTS if self.overload_attempts is None else self.overload_attempts

    @property
    def overload_backoff(self):
        return (OVERLOAD_BACKOFF_SECONDS if self.overload_backoff_seconds is None
                else self.overload_backoff_seconds)

    @property
    def overload_backoff_cap(self):
        return (OVERLOAD_BACKOFF_CAP_SECONDS if self.overload_backoff_cap_seconds is None
                else self.overload_backoff_cap_seconds)


class LongContext(Options):
    """A long-context tier: a request with more input tokens than `above_input_tokens` is
    priced entirely at these rates, output included."""

    above_input_tokens: int = Field(gt=0)
    input_usd_per_million: float = Field(gt=0)
    cached_input_usd_per_million: float = Field(gt=0)
    cache_write_input_usd_per_million: float = Field(gt=0)
    output_usd_per_million: float = Field(gt=0)

    @property
    def maximum_input_usd_per_million(self):
        return max(self.input_usd_per_million, self.cached_input_usd_per_million,
                   self.cache_write_input_usd_per_million)


class ModelConfig(Options):
    # Each of these is left out of the dump while unset, so a model without them keeps its
    # dump and every hash taken of it.
    LATER: ClassVar = ("context_window_tokens", "long_context", "context_check_date",
                       "tool_history")

    provider: Literal["openai", "anthropic"]
    model: str = Field(min_length=1)
    input_usd_per_million: float = Field(gt=0)
    output_usd_per_million: float = Field(gt=0)
    cached_input_usd_per_million: float | None = Field(default=None, gt=0)
    cache_write_input_usd_per_million: float | None = Field(default=None, gt=0)
    pricing_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    settings: dict = Field(default_factory=dict)
    # A frozen harness choice. Omitted models keep their original native provider turns.
    tool_history: Literal["calls"] | None = None
    # The documented context window and long-context tier, and the date both were checked.
    context_window_tokens: int | None = Field(default=None, gt=0)
    long_context: LongContext | None = None
    context_check_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @model_serializer(mode="wrap")
    def without_unset_later_fields(self, handler):
        data = handler(self)
        for name in self.LATER:
            if getattr(self, name) is None:
                data.pop(name, None)
        return data

    @property
    def maximum_input_usd_per_million(self):
        return max(
            self.input_usd_per_million,
            self.cached_input_usd_per_million or 0,
            self.cache_write_input_usd_per_million or 0,
        )

    def rates(self, input_tokens):
        """The rates for a request with this many input tokens: the long-context tier's
        above its threshold, the standard rates otherwise."""
        tier = self.long_context
        return tier if tier is not None and input_tokens > tier.above_input_tokens else self

    @model_validator(mode="after")
    def supported(self):
        if self.tool_history and self.provider != "openai":
            raise ValueError("tool-call history requires OpenAI")
        if (self.cached_input_usd_per_million is None) != (
            self.cache_write_input_usd_per_million is None
        ):
            raise ValueError("configure both cache read and write rates")
        self.supported_context()
        from balatro_horizons.harness.transport import validate_settings

        validate_settings(self.provider, self.model, self.settings)
        date.fromisoformat(self.pricing_date)
        if self.model != self.model.strip() or not self.model.strip():
            raise ValueError("explicit model identifier required")
        temperature = self.settings.get("temperature")
        if temperature is not None and (
            type(temperature) not in (int, float)
            or not math.isfinite(temperature)
            or not 0 <= temperature <= 2
        ):
            raise ValueError("invalid temperature")
        if "reasoning_effort" in self.settings and self.settings["reasoning_effort"] not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ):
            raise ValueError("invalid reasoning effort")
        if "reasoning_summary" in self.settings and self.settings["reasoning_summary"] not in (
            "auto",
            "concise",
            "detailed",
        ):
            raise ValueError("invalid reasoning summary")
        if "thinking_budget" in self.settings and (
            type(self.settings["thinking_budget"]) is not int
            or self.settings["thinking_budget"] < 1024
        ):
            raise ValueError("invalid thinking budget")
        if self.provider == "anthropic" and "thinking_budget" in self.settings:
            if "temperature" in self.settings:
                raise ValueError("temperature is incompatible with manual thinking")
        return self

    def supported_context(self):
        """A window or a tier needs its check date. A tier lies inside the window, and none
        of its rates is below the standard rate it replaces."""
        context = (self.context_window_tokens, self.long_context)
        if (self.context_check_date is None) != (context == (None, None)):
            raise ValueError("date the context window and long-context rates")
        if self.context_check_date is not None:
            date.fromisoformat(self.context_check_date)
        tier = self.long_context
        if tier is None:
            return
        if (self.context_window_tokens is not None
                and tier.above_input_tokens >= self.context_window_tokens):
            raise ValueError("a long-context tier starts inside the context window")
        pairs = [(name, getattr(self, name)) for name in (
            "input_usd_per_million", "cached_input_usd_per_million",
            "cache_write_input_usd_per_million", "output_usd_per_million")]
        if any(standard is not None and getattr(tier, name) < standard
               for name, standard in pairs):
            raise ValueError("long-context rates are at least the standard rates")


class Config(Options):
    # Review sessions and intervention controls are an explicit operator
    # opt-in. The ordinary dashboard remains enabled.
    workbench_enabled: bool = False
    skills: Literal["balatro-guide-v1", "none"] = "balatro-guide-v1"
    benchmark: dict = Field(
        default_factory=lambda: {
            "name": "balatro-horizons",
            "protocol_version": "0.1",
            "track": "structured-core",
            "objective": "native_run_win",
            "target_ante": 8,
        }
    )
    environment: Environment = Field(default_factory=Environment)
    sampling: dict = Field(default_factory=dict)
    budgets: Limits = Field(default_factory=Limits)
    execution: dict = Field(default_factory=lambda: {"workers": 1})
    models: dict[str, ModelConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def fixed_protocol(self):
        if self.execution != {"workers": 1}:
            raise ValueError("this release supports exactly one worker")
        if (
            self.benchmark.get("objective") != "native_run_win"
            or self.benchmark.get("target_ante") != 8
        ):
            raise ValueError("this protocol targets the native Ante 8 win event")
        return self

    def public(self):
        from balatro_horizons.harness.transport import model_presets, public_capability_table

        return {
            "benchmark": self.benchmark,
            "workbench": self.workbench_enabled,
            "skills": self.skills,
            "deck": self.environment.deck,
            "stake": self.environment.stake,
            "budgets": self.budgets.model_dump(),
            "models": {k: v.model_dump() for k, v in self.models.items()},
            "model_capabilities": public_capability_table(self.models),
            "model_presets": model_presets(),
        }


def apply_effort(config, agent, effort):
    """Use the identical validated settings in the proxy and frozen episode."""
    if agent not in config.models:
        raise ValueError("MODEL_AGENT_UNKNOWN")
    current = config.models[agent]
    settings = current.settings | {"reasoning_effort": effort}
    config.models[agent] = ModelConfig.model_validate(current.model_dump() | {"settings": settings})


def load_config(path=None, *, machine=None):
    """The config at `path`, with the machine file's environment fields merged in."""
    raw = yaml.safe_load(Path(path or ROOT / "configs/pilot.yaml").read_text())
    machine = MACHINE_FILE if machine is None else machine
    config = Config.model_validate(_merge_machine(raw, machine))
    require_capped_defaults(config.budgets.max_episode_cost_usd, config.budgets.max_batch_cost_usd)
    return config


def _merge_machine(raw, path):
    """The machine file sets where this machine's game runs, for every config. A config that
    sets one of those fields itself while the file exists refuses, so neither value silently
    wins. With no file, the config is unchanged."""
    if not Path(path).is_file():
        return raw
    values = yaml.safe_load(Path(path).read_text())
    if not isinstance(values, dict):
        raise ValueError("MACHINE_FILE_INVALID")
    if set(values) - set(MACHINE_FIELDS):
        raise ValueError("MACHINE_FILE_UNKNOWN_FIELD")
    if not isinstance(raw, dict):
        return raw
    environment = raw.get("environment") or {}
    if not isinstance(environment, dict):
        return raw
    if set(environment) & set(MACHINE_FIELDS):
        raise ValueError("MACHINE_FILE_CONFLICT")
    return {**raw, "environment": {**environment, **values}}

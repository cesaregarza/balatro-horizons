"""Cloud runner settings, loaded from their own file rather than the run config."""

import hashlib
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from balatro_horizons.config import ROOT
from balatro_horizons.run_configuration import OPTIONS

DEFAULT_PATH = ROOT / "configs/cloud.yaml"
# Operations' private values; the directory is git-ignored.
ACCESS_PATH = ROOT / "private/cloud-access.yaml"
# The token is read at the moment a client is built and is never stored.
TOKEN_VARIABLE = "DIGITALOCEAN_TOKEN"


Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
DEFAULT_STAKE = "GOLD"


def known_stake(stake):
    if stake not in OPTIONS["stakes"]:
        raise ValueError("UNKNOWN_STAKE")
    return stake


Stake = Annotated[str, AfterValidator(known_stake)]


class Benchmark(BaseModel):
    """A generated queue, a pinned private file or a pinned results plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    plan_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    generate: bool = Field(default=False, strict=True)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    max_model_cost_usd: Decimal = Field(ge=0, allow_inf_nan=False)
    allow_run_cap: bool = Field(default=False, strict=True)
    games: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def exact_budget(self):
        if self.generate == (self.sha256 is not None) or (self.generate and self.plan_id):
            raise ValueError("BENCHMARK_SOURCE_INVALID")
        micro_usd(self.max_model_cost_usd)
        return self


class LaunchPreset(BaseModel):
    """A launch the dashboard may offer: an agent, a run config inside the harness, and
    whether it's paid. A paid preset names its model cap per game, in USD as the file's other
    money settings are written, and that cap must be whole micro-dollars."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    config: str = Field(min_length=1, max_length=900)
    paid: bool = False
    reasoning_efforts: tuple[Effort, ...] = ()
    max_episode_cost_usd: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def exact_cap(cls, data):
        # A float has already lost the digits the file wrote; only the loader's Decimal, or
        # an int, says exactly what the cap is.
        if isinstance(data, dict) and isinstance(data.get("max_episode_cost_usd"), float):
            raise ValueError("LAUNCH_CAP_NOT_EXACT")
        return data

    @model_validator(mode="after")
    def cap_when_paid(self):
        if self.paid != (self.max_episode_cost_usd is not None):
            raise ValueError("LAUNCH_CAP_ONLY_WHEN_PAID")
        if self.reasoning_efforts and (not self.paid or
                len(set(self.reasoning_efforts)) != len(self.reasoning_efforts)):
            raise ValueError("LAUNCH_EFFORTS_INVALID")
        if self.paid:
            micro_usd(self.max_episode_cost_usd)
        return self

    @property
    def episode_micro_usd(self):
        return None if self.max_episode_cost_usd is None else micro_usd(self.max_episode_cost_usd)


def micro_usd(amount: Decimal) -> int:
    """`amount` in whole micro-dollars, from its own digits and exponent, so no float and no
    rounding context touches it. A value finer than one micro-dollar is refused."""
    sign, digits, exponent = amount.as_tuple()
    number, shift = int("".join(map(str, digits)) or "0"), exponent + 6
    if shift < 0:
        number, rest = divmod(number, 10 ** -shift)
        if rest:
            raise ValueError("LAUNCH_CAP_FINER_THAN_A_MICRO_DOLLAR")
    else:
        number *= 10 ** shift
    return -number if sign else number


PresetName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]


class CloudSettings(BaseModel):
    # Budget and price feed sums and comparisons, so an infinite or NaN value is invalid.
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    # Part of the owner tag: the controller only ever deletes resources carrying it.
    controller_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    region: str = "nyc3"
    size: str = "s-2vcpu-8gb-amd"
    image: str = "ubuntu-24-04-x64"
    # A game's limit. A worker lives max_worker_hours from its create; unset, as in settings
    # written before workers outlived a game, it lives max_run_hours, as a run did.
    max_run_hours: float = Field(default=4, gt=0, le=72)
    max_worker_hours: float | None = Field(default=None, gt=0, le=72)
    hourly_price_usd: float = Field(default=0.063, gt=0)
    # An admission limit, not what the provider will create: keep it within the account's
    # Droplet limit and the model key's rate limits. A batch's creates run one after another
    # before any of its runs is supervised; the creates' deadline guard bounds that wait.
    max_concurrent_workers: int = Field(default=1, ge=1)
    # Maximum worker reservation per launch, shared by its entire queue.
    infrastructure_budget_usd: float = Field(gt=0)
    # From the create until the worker reports the game ready.
    boot_timeout_seconds: int = Field(default=1200, gt=0)
    heartbeat_grace_seconds: int = Field(default=300, gt=0)
    cleanup_verify_seconds: int = Field(default=600, gt=0)
    # How long a run may stay live past its deadline before it is overdue: status alerts on
    # it and launches are refused until it is torn down. The grace leaves room for a teardown
    # begun at the deadline to verify, and for the reconciler's next pass.
    overdue_after_minutes: int = Field(default=30, ge=10, le=240)
    # How many times a live run requeues a position whose game failed in play; 0 turns it off.
    # An operator's redo is never refused by it. The operator sets the limit here; the run's
    # budget is what bounds the redos' spend.
    max_dnf_redos_per_position: int = Field(default=2, ge=0)
    # The game's memory cap on a worker: the host's total memory less this reserve, and
    # never below the cap the game is certified with. A host left less than the floor above
    # the game's cap takes no game. Any reserve over the 8 GB size's headroom keeps that
    # size at the certified cap.
    game_memory_reserve_mib: int = Field(default=2048, gt=0)
    host_memory_floor_mib: int = Field(default=256, gt=0)
    retry_base_seconds: float = Field(default=2, gt=0)
    retry_max_seconds: float = Field(default=60, gt=0)
    poll_seconds: float = Field(default=15, gt=0)
    # The owner-only root outside the data directory that holds everything a seeded play
    # run leaves on the controller; unset, seeded launches are refused.
    seeded_root: Path | None = None
    # What the dashboard may start, by name; none unless the file names some.
    launch_presets: dict[PresetName, LaunchPreset] = {}
    benchmarks: dict[PresetName, Benchmark] = {}

    @model_validator(mode="after")
    def game_fits_a_worker(self):
        if self.max_worker_hours is not None and self.max_worker_hours < self.max_run_hours:
            raise ValueError("WORKER_HOURS_BELOW_RUN_HOURS")
        return self

    @property
    def owner_tag(self):
        return f"bh-owner:{self.controller_id}"

    @property
    def worker_hours(self):
        return self.max_run_hours if self.max_worker_hours is None else self.max_worker_hours

    @property
    def worst_case_usd(self):
        """A worker's reservation: its whole lifetime at the hourly price."""
        return float(self.worker_reservation(1))

    def worker_reservation(self, count):
        # Compare in dollars before display rounding, including exact fits like 3 × $0.10.
        return Decimal(str(self.worker_hours)) * Decimal(str(self.hourly_price_usd)) * count

    @property
    def infrastructure_limit(self):
        return Decimal(str(self.infrastructure_budget_usd))


def utc_now():
    return datetime.now(UTC)


def droplet_name(run_id):
    return f"bh-{run_id}"


def run_tag(run_id):
    return f"bh-run:{run_id}"


def run_id_from_tags(tags):
    prefix = run_tag("")
    found = [tag[len(prefix):] for tag in tags if tag.startswith(prefix)]
    return found[0] if len(found) == 1 else None


class ExactLoader(yaml.SafeLoader):
    """Reads each float as the Decimal its text names, so a cap becomes whole micro-dollars
    from the digits written. The settings model turns every other one back into a float."""


def exact_float(loader, node):
    try:
        return Decimal(loader.construct_scalar(node).replace("_", ""))
    except InvalidOperation:
        # .inf, .nan and base-60 forms, as YAML reads them; finite fields refuse the first two.
        return loader.construct_yaml_float(node)


ExactLoader.add_constructor("tag:yaml.org,2002:float", exact_float)


def read_settings(path: Path | None = None) -> tuple[CloudSettings, str]:
    """The settings and the SHA256 of the file's bytes, both from one read, so the digest
    names exactly what was parsed."""
    data = Path(path or DEFAULT_PATH).read_bytes()
    return CloudSettings.model_validate(yaml.load(data, Loader=ExactLoader)), hashlib.sha256(
        data).hexdigest()


def load_settings(path: Path | None = None) -> CloudSettings:
    return read_settings(path)[0]

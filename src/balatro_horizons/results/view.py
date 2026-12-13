"""A plan's study view for the dashboard's Study tab: one private envelope holding a typed
projection of the report's own counts and slot states, and a crosswalk from each attempt's
full slot key (condition, label, replicate, ordinal) to its run, for the live join.

The models here are the allowlist: labels, decks and roles as the public plan lists them,
enumerated states, categories and cost statuses, integers, costs and whole-second UTC times.
No run, game or worker ID, no reason or evidence text, no path. The envelope stores the
projection and the dashboard serves the same models, with each attempt's typed live fields
added; only the server reads the crosswalk. The leak screen in publish() is defence in depth.

The envelope is the one commit point, replaced by a single rename, so a reader sees the old
envelope or the new one, whole. This module imports nothing that opens the private root.
"""

import json
import os
import re
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from balatro_horizons.cloud.durable import durable_bytes
from balatro_horizons.cloud.ledger import RUN_ID_PATTERN, RunRecord, Stage, WorkerStatus

from .categories import SLOT_STATES, Category
from .screen import leaks

# v2 added each condition's and model's spend; a v1 envelope reads as another version until
# the writer's next run replaces it.
SCHEMA = "study-view-v2"
ENVELOPE = "study.json"
PLAN_ID = re.compile(r"[0-9a-f]{32}")
# Each attempt's cost is one of these. Only a measured cost is priced.
COST_STATUSES = ("measured", "model_spend_missing", "model_spend_partial", "unsettled")


def whole_second_utc(value):
    if value.utcoffset().total_seconds() != 0 or value.microsecond:
        raise ValueError("not a whole-second UTC time")
    return value


Time = Annotated[AwareDatetime, AfterValidator(whole_second_utc)]
State = Literal[SLOT_STATES]
CategoryName = Literal[tuple(member.value for member in Category)]
# A slot's code in seeds.csv: its state or its closing attempt's category, else missing.
Outcome = Literal[(*SLOT_STATES, *(member.value for member in Category), "missing")]
Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,47}$")]
Label = Annotated[str, Field(pattern=r"^[SR][0-9]{2,4}$")]
Count = Annotated[int, Field(ge=0)]
Usd = Annotated[float, Field(ge=0)]
Digits = Annotated[str, Field(pattern=r"^[0-9]{1,4}$")]
Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
# Display labels from the public config, with ModelConfig's own contract for a model name
# (any non-empty text) so no identifier a config admits can block the whole view.
ConfigText = Annotated[str, Field(min_length=1)]
RunState = RunRecord.model_fields["state"].annotation
WorkerState = WorkerStatus.model_fields["state"].annotation


def utc_second(moment):
    return moment.astimezone(UTC).replace(microsecond=0)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Worker(Strict):
    stage: Stage
    state: WorkerState
    actions: Count
    beats: Count
    started_at: Time | None


class Live(Strict):
    """A placed attempt's live fields, from its ledger record; `available` is false when the
    ledger holds none. Never stored: the dashboard adds it per read."""

    available: bool
    run_state: RunState | None = None
    worker: Worker | None = None
    model_spend_usd: Usd | None = None
    model_exposure_usd: Usd | None = None
    model_cap_usd: Usd | None = None
    infrastructure_usd: Usd | None = None


class Attempt(Strict):
    """An attempt by its ordinal within the slot, in start order. `closed` gives the slot its
    state; `surplus` came after every replicate closed."""

    attempt: int = Field(ge=1)
    category: CategoryName
    ante: Count | None
    rounds: Count | None
    cost_usd: Usd | None
    cost_status: Literal[COST_STATUSES]
    closed: bool
    surplus: bool
    live: Live | None = None


class Slot(Strict):
    label: Label
    deck: Annotated[str, Field(pattern=r"^[A-Z_]{1,32}$")] | None
    role: Literal["primary", "reserve"] | None
    condition: Name
    replicate: int = Field(ge=1)
    state: State
    outcome: Outcome
    attempts: list[Attempt]


class WinRange(Strict):
    low: Count
    high: Count
    planned: Count


class GameCost(Strict):
    mean: Usd | None
    median: Usd | None
    max: Usd | None
    games: Count


class Spend(Strict):
    """Measured attempts' spend, surplus included (report.spend): `priced` of `attempts`
    were measured, and per-action spend covers those that recorded their `actions`."""

    attempts: Count
    priced: Count
    total_usd: Usd | None
    mean_usd: Usd | None
    median_usd: Usd | None
    min_usd: Usd | None
    max_usd: Usd | None
    stdev_usd: Usd | None
    model_usd: Usd | None
    infrastructure_usd: Usd | None
    actions: Count
    model_usd_per_action: Usd | None


class ModelGroup(Strict):
    """The conditions run with one model at one reasoning effort; none for a run that asks
    no model, and unknown when the config can't prove the effort."""

    model: ConfigText | None
    reasoning_effort: ConfigText | None
    conditions: list[Name]
    spend: Spend


class Headline(Strict):
    """A condition's counts, copied from the report's own condition object, and its caps."""

    name: Name
    planned: Count
    attempts: Count
    covered: Count
    wins: Count
    slots: dict[State, Count]
    win_count_range: WinRange
    covered_games_win_rate: Annotated[float, Field(ge=0, le=1)] | None
    cost_per_valid_game_usd: GameCost
    measured_attempt_cost_usd: Usd | None
    surplus_attempts: Count
    categories: dict[CategoryName, Count]
    ante_reached: dict[Digits, Count]
    rounds_reached: dict[Digits, Count]
    max_episode_cost_usd: Usd | None
    max_batch_cost_usd: Usd | None
    spend: Spend


class Commitment(Strict):
    algorithm: Literal["HMAC-SHA256"]
    salt_bytes: int
    value: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class View(Strict):
    """What the tab shows. `unassignable_attempts` is the plan's unknown bucket: attempts
    that can't be placed, counted once and under no condition."""

    plan_id: Hex32
    commitment: Commitment
    computed_at: Time
    every_seconds: int = Field(ge=1)
    study_policy: Name
    models: list[ModelGroup]
    conditions: list[Headline]
    slots: list[Slot]
    unassignable_attempts: Count


class Projection(View):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    generation: Hex32


class Study(View):
    """The view as served: the projection's fields, live fields on each attempt, and when
    the live fields were read."""

    age_seconds: int
    stale: bool
    live_read_at: Time


class Link(Strict):
    condition: Name
    label: Label
    replicate: int = Field(ge=1)
    attempt: int = Field(ge=1)
    run_id: Annotated[str, Field(pattern=RUN_ID_PATTERN)]

    @property
    def key(self):
        return self.condition, self.label, self.replicate, self.attempt


class Crosswalk(Strict):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    plan_id: Hex32
    generation: Hex32
    links: list[Link]


class Envelope(Strict):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    plan_id: Hex32
    generation: Hex32
    projection: Projection
    crosswalk: Crosswalk


def envelope_path(data_dir, plan_id):
    """No path is built until the plan ID is shown to be one."""
    if not isinstance(plan_id, str) or not PLAN_ID.fullmatch(plan_id):
        raise ValueError("STUDY_PLAN_ID_INVALID")
    return Path(data_dir) / "results" / plan_id / ENVELOPE


def repeated(keys):
    keys = list(keys)
    return len(set(keys)) != len(keys)


def publish(data_dir, projection, links, secrets):
    """Validate and screen the envelope, then replace the plan's with one rename (temp file in
    the same folder, fsync, rename, fsync the folder). A failure before the rename leaves the
    old envelope whole; a failed folder sync after it raises ReplacedNotSynced, with the new
    envelope in place and whole but its durability unconfirmed."""
    if repeated((link["condition"], link["label"], link["replicate"], link["attempt"])
                for link in links):
        raise ValueError("RESULTS_VIEW_KEY_REPEATED")
    stamp = {"schema": SCHEMA, "plan_id": projection["plan_id"], "generation": uuid.uuid4().hex}
    envelope = Envelope.model_validate(stamp | {
        "projection": projection | stamp, "crosswalk": stamp | {"links": links}})
    unstored = {"projection": {"slots": {"__all__": {"attempts": {"__all__": {"live"}}}}}}
    data = (json.dumps(envelope.model_dump(mode="json", by_alias=True, exclude=unstored),
                       sort_keys=True, indent=2) + "\n").encode("utf8")
    if leaks({ENVELOPE: data}, secrets):
        raise ValueError("RESULTS_VIEW_PRIVACY_SCAN_FAILED")
    path = envelope_path(data_dir, envelope.plan_id)
    durable_bytes(path, data, private=True)
    return path


def regular(path, results):
    """The bytes of a regular file under `results`, opened once, never through a link."""
    try:
        if not path.parent.resolve(strict=True).is_relative_to(results):
            raise ValueError("STUDY_VIEW_OUTSIDE_RESULTS")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ValueError("STUDY_VIEW_MISSING") from None
    except OSError:
        # A link refused by O_NOFOLLOW lands here too.
        raise ValueError("STUDY_VIEW_UNREADABLE") from None
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise ValueError("STUDY_VIEW_NOT_A_FILE")
    with os.fdopen(descriptor, "rb") as stream:
        try:
            return stream.read()
        except OSError:
            raise ValueError("STUDY_VIEW_UNREADABLE") from None


def read_envelope(data_dir, plan_id):
    """The plan's envelope, one read, of this version, plan and generation throughout. Every
    refusal is a code carrying no path or content."""
    path = envelope_path(data_dir, plan_id)
    try:
        results = (Path(data_dir) / "results").resolve(strict=True)
    except OSError:
        raise ValueError("STUDY_VIEW_MISSING") from None
    data = regular(path, results)
    try:
        raw = json.loads(data)
    except ValueError:
        raise ValueError("STUDY_VIEW_MALFORMED") from None
    parts = [raw, *([raw.get("projection"), raw.get("crosswalk")] if isinstance(raw, dict)
                    else [])]
    if any(isinstance(part, dict) and part.get("schema", SCHEMA) != SCHEMA for part in parts):
        raise ValueError("STUDY_VIEW_WRONG_VERSION")
    try:
        envelope = Envelope.model_validate(raw)
    except ValidationError:
        raise ValueError("STUDY_VIEW_MALFORMED") from None
    if {(part.plan_id, part.generation) for part in (
            envelope, envelope.projection, envelope.crosswalk)} != {(plan_id, envelope.generation)}:
        raise ValueError("STUDY_VIEW_WRONG_PLAN")
    if repeated(link.key for link in envelope.crosswalk.links):
        raise ValueError("STUDY_VIEW_KEY_REPEATED")
    return envelope


def planned_ids(data_dir):
    """Every plan ID with an envelope entry, link or not; the read decides whether it is one."""
    results = Path(data_dir) / "results"
    if not results.exists():
        return []
    return sorted(entry.name for entry in results.iterdir()
                  if PLAN_ID.fullmatch(entry.name) and os.path.lexists(entry / ENVELOPE))


def age_seconds(projection, now: datetime):
    return round((now - projection.computed_at).total_seconds())


def stale(projection, now: datetime):
    """Past twice the writer's cadence, the view has missed at least one run."""
    return age_seconds(projection, now) > 2 * projection.every_seconds

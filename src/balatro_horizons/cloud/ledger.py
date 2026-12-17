"""One JSON file per run, plus the unmatched watch and the last inventory read, written durably."""

import fcntl
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
)

from balatro_horizons.harness.soul import POLICY as NO_SOUL
from balatro_horizons.harness.terminals import TERMINAL_CODE

from .durable import durable_json, ensure_directory

LIVE_STATES = (
    "provisioning", "create_unresolved", "running", "tearing_down", "cleanup_unverified",
)
RUN_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"
# A code a terminal summary may keep, as the harness keeps one.
TERMINAL_PATTERN = rf"^{TERMINAL_CODE.pattern}$"
# The worker's stages. Setup runs packages and dependencies; every game runs reset, bundle,
# harness, user, display and lock; a play job then runs certificate, model_link for a model
# run, and episode, a check job certificate and check, and a certify job battery. Records
# kept from the scripted driver's play job also name game, ready and play.
Stage = Literal["packages", "dependencies", "reset", "bundle", "harness", "user", "display",
                "lock", "certificate", "model_link", "episode", "check", "battery", "game",
                "ready", "play"]
# What binds a worker's status, and its archive, to one invocation: a game's ID, its
# assignment and its worker, or setup's worker alone. Only the live read checks them; the
# ledger keeps none.
IDENTITY = ("game_id", "assignment", "worker_id")
GameId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Cleanup = Literal["deleted", "absent", "failed"]
# Text the worker reports is capped, so a run record stays small.
Bounded = Annotated[str, Field(max_length=4000)]
# A provider's HTTP status, kept as a number and nothing else of its answer.
HttpStatus = Annotated[int, Field(ge=100, le=599)]


class LedgerBusy(RuntimeError):
    pass


class LedgerDamaged(ValueError):
    """A ledger path exists but is not what the ledger writes."""


class DestroyEvidence(BaseModel):
    """A destroy action the account action log showed for a resource."""

    model_config = ConfigDict(extra="forbid")

    action_id: int
    resource_id: int
    status: Literal["in-progress", "completed", "errored"]
    started_at: AwareDatetime


class Resource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Firewalls and SSH keys join this list in a later slice.
    kind: Literal["droplet"] = "droplet"
    id: int
    # The latest DELETE attempt, written before the request is sent.
    delete_requested_at: AwareDatetime | None = None
    # When the provider acknowledged our DELETE.
    acknowledged_at: AwareDatetime | None = None
    # The destroy action found for this ID, and when the action log was last read for it
    # and how that read ended.
    destroy_evidence: DestroyEvidence | None = None
    destroy_checked_at: AwareDatetime | None = None
    destroy_check: Literal["found", "unknown", "failed", "timed_out"] | None = None

    # A record written by an earlier version holds `not_found` for a lookup that finished
    # with no match. A miss proves nothing, so it reads as `unknown`.
    @field_validator("destroy_check", mode="before")
    @classmethod
    def earlier_miss_as_unknown(cls, value):
        return "unknown" if value == "not_found" else value


class LaterFields(BaseModel):
    """A model whose later fields stay out of its file while they hold their defaults.

    An earlier release rejects any key it does not know, so a play run, which never sets
    the certify job's fields, writes a file that release still reads.
    """

    LATER: ClassVar[tuple[str, ...]] = ()

    @model_serializer(mode="wrap")
    def without_unset_later_fields(self, handler):
        data = handler(self)
        for name in self.LATER:
            if getattr(self, name) == type(self).model_fields[name].default:
                data.pop(name, None)
        return data


class Archive(LaterFields):
    """An archive's size and SHA256, and as the worker reports it, the game it belongs to."""

    model_config = ConfigDict(extra="forbid")
    LATER = IDENTITY

    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=SHA256_PATTERN)
    game_id: GameId | None = None
    assignment: int | None = Field(default=None, ge=1)
    worker_id: GameId | None = None


class Harness(Archive):
    """The harness archive a run pushes: the commit it packs, and the native fingerprint of
    the source files inside it."""

    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    native_fingerprint: str = Field(pattern=SHA256_PATTERN)


class CertificateUsed(Archive):
    """The certificate a play run pushes: the selected generation it was read from, and the
    certificate file's size and SHA256."""

    generation: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")


class EpisodeSummary(BaseModel):
    """A play run's imported episode: its ID, and its summary's outcome and reason, each
    kept only when it is a code."""

    model_config = ConfigDict(extra="forbid")

    episode_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    outcome: str | None = Field(default=None, pattern=TERMINAL_PATTERN)
    reason: str | None = Field(default=None, pattern=TERMINAL_PATTERN)


class SeededSummary(LaterFields):
    """What the ledger keeps of a seeded run's game: its outcome code, the ante and round it
    reached and its committed actions. Never the episode, its archive or anything of the
    seed."""

    model_config = ConfigDict(extra="forbid")

    LATER = ("evidence",)
    evidence: Literal["native", "synthetic", "excluded"] | None = None
    outcome: str | None = Field(default=None, pattern=TERMINAL_PATTERN)
    ante: int | None = Field(default=None, ge=0)
    rounds: int | None = Field(default=None, ge=0)
    actions: int | None = Field(default=None, ge=0)


class ReceiptSize(BaseModel):
    """The size of the receipt a check job wrote; its contents never reach the status."""

    model_config = ConfigDict(extra="forbid")

    bytes: int = Field(ge=0, le=64 * 1024)


class CheckCleanup(BaseModel):
    """What became of each place a check's seed reached on the worker."""

    model_config = ConfigDict(extra="forbid")

    seed: Cleanup
    scratch: Cleanup
    ledger: Cleanup
    lovely_log: Cleanup
    saves: Cleanup


class LaunchPair(BaseModel):
    """The deck and stake a play launch chose, both from the catalog, resolved against its
    config once per batch."""

    model_config = ConfigDict(extra="forbid")

    deck: str = Field(pattern=r"^[A-Z_]{1,32}$")
    stake: str = Field(pattern=r"^[A-Z_]{1,32}$")


class ModelRun(LaterFields):
    """A model run's agent, its model and its two caps. Never the key or the token."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    # Before provider selection every model game used OpenAI.
    LATER = ("reasoning_effort", "provider")
    provider: Literal["openai", "anthropic"] = "openai"
    reasoning_effort: str | None = None
    agent: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    model: str = Field(min_length=1, max_length=200)
    max_episode_cost_usd: float = Field(gt=0)
    max_batch_cost_usd: float = Field(gt=0)


class ModelSpend(LaterFields):
    """A model run's spend from its proxy's file: provider-measured spend and held exposure
    apart, any reservation still open, the upstream calls by kind, and the refusals by code
    and by the check that refused them, and the provider statuses behind refused counts."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    LATER = ("refusal_checks", "count_statuses")

    cap_usd: float = Field(ge=0)
    measured_usd: float = Field(ge=0)
    exposure_usd: float = Field(ge=0)
    open_usd: float = Field(ge=0)
    paid_calls: int = Field(ge=0)
    count_calls: int = Field(ge=0)
    refusals: dict[str, int] = {}
    refusal_checks: dict[str, int] = {}
    count_statuses: dict[HttpStatus, int] = {}
    reservation_exceeded: bool = False
    final: bool = False


class Transition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: AwareDatetime
    state: str
    reason: str | None = None


class WorkerStatus(LaterFields):
    """The worker's status file: its stage, its heartbeats, and on the way out, what it saw
    and the archive it packed. Play workers report committed moves. Only the earlier
    scripted driver reported an outcome in this file."""

    model_config = ConfigDict(extra="forbid")
    LATER = ("beats", "evidence_archive", "receipt", "boundary", *IDENTITY)

    stage: Stage
    # Only records kept from before play existed carry "ready".
    state: Literal["running", "finished", "failed", "ready"]
    game_id: GameId | None = None
    assignment: int | None = Field(default=None, ge=1)
    worker_id: GameId | None = None
    reason: str | None = Field(default=None, max_length=200)
    actions: int = Field(default=0, ge=0)
    # While a battery command or the episode runs, a count that only grows.
    beats: int = Field(default=0, ge=0)
    outcome: Literal["game_over", "won", "action_cap"] | None = None
    started_at: dict[Stage, AwareDatetime] = {}
    finished_at: AwareDatetime | None = None
    observed: dict[Literal["kernel", "packages_sha256", "setup_packages_sha256",
                           "start_packages_sha256", "steamrt4", "game_version",
                           "renderer", "cloud_init", "seed", "game_unit", "game_units",
                           "request_ledger_bytes", "game_log", "check_cleanup"],
                   Bounded | CheckCleanup] = {}
    # Capped log tails, written only on failure.
    evidence: dict[Literal["stage_log", "display_stderr", "game_stderr"], Bounded] = {}
    # The archive the worker packed: a certify job's evidence once its battery began, or a
    # play job's episode once it began.
    evidence_archive: Archive | None = None
    # A check job's receipt, once written: its size only.
    receipt: ReceiptSize | None = None
    # A seeded play job's boundary mark: once its episode is about to cross it, every later
    # status carries it.
    boundary: Literal["crossed"] | None = None

    @field_validator("observed")
    @classmethod
    def only_cleanup_is_closed(cls, observed):
        if any((key == "check_cleanup") != isinstance(value, CheckCleanup)
               for key, value in observed.items()):
            raise ValueError("observed holds a closed value apart from check_cleanup")
        return observed


class CheckObserved(BaseModel):
    """What a check worker may report as observed, and nothing else. The seed, the
    scripted driver's fields and every evidence tail have no place here."""

    model_config = ConfigDict(extra="forbid")

    kernel: Bounded | None = None
    packages_sha256: Bounded | None = None
    setup_packages_sha256: Bounded | None = None
    start_packages_sha256: Bounded | None = None
    steamrt4: Bounded | None = None
    cloud_init: Bounded | None = None
    renderer: Bounded | None = None
    game_units: Bounded | None = None
    request_ledger_bytes: Bounded | None = None
    game_log: Bounded | None = None
    check_cleanup: CheckCleanup | None = None


class CheckStatus(BaseModel):
    """A check worker's status file, closed at every level: its stage, its heartbeats, the
    closed `observed` keys and the receipt's size. Nothing the generic status carries for
    evidence or the scripted driver is accepted, so a check run's status cannot carry a
    seed or a log tail home."""

    model_config = ConfigDict(extra="forbid")

    stage: Stage
    state: Literal["running", "finished", "failed"]
    game_id: GameId | None = None
    assignment: int | None = Field(default=None, ge=1)
    worker_id: GameId | None = None
    reason: str | None = Field(default=None, max_length=200)
    beats: int = Field(default=0, ge=0)
    started_at: dict[Stage, AwareDatetime] = {}
    finished_at: AwareDatetime | None = None
    observed: CheckObserved = CheckObserved()
    receipt: ReceiptSize | None = None

    def as_worker_status(self):
        """The generic status the record keeps, from this one's validated data alone."""
        return WorkerStatus.model_validate(self.model_dump(mode="json", exclude_none=True))


# What a game record holds that a run record written before workers outlived a game held
# itself: what the game plays, how it went and what came home.
GAME_FIELDS = ("batch_id", "kind", "seed_ref", "classification", "receipt", "config",
               "configuration", "soul_check", "model_run", "model_link", "model_spend",
               "harness", "certificate_used", "worker_status", "actions_seen", "beats_seen",
               "grace_from", "results_copy", "certificate", "store_import", "episode_summary",
               "seeded_summary")


class RunRecord(LaterFields):
    """A worker: its Droplet, its deadline, its reservation, its teardown and settlement.
    The run tag and every ownership path name it by its run ID. A record written before
    workers outlived a game has `games` unset and holds its one game's fields itself. Those
    are never rewritten: a game's writes go to its own record. Its machine fields are still
    saved, in the old shape with no `games` key. A worker written since holds no game
    fields: its games are records of their own."""

    # Times must carry a zone and amounts must be finite: the gate subtracts and sums them.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    LATER = ("kind", "harness", "beats_seen", "certificate", "certificate_used",
             "store_import", "episode_summary", "config", "model_run", "model_link",
             "model_spend", "batch_id", "seed_ref", "receipt", "classification",
             "seeded_summary", "configuration", "soul_check", "games", "pool_id")

    run_id: str
    # The worker's games, in the order it was given them. Unset on a record in the shape
    # before workers; empty on one that has had none, as an adopted orphan.
    games: list[GameId] | None = None
    pool_id: GameId | None = None
    # The batch launched with the run, named by its first run, for a batch of two or more.
    # Unset, as on a run launched alone or recorded before batches, the run is its own.
    batch_id: str | None = Field(default=None, pattern=RUN_ID_PATTERN)
    # What the worker does: run one harness episode, or certify the runtime. A record written
    # before kinds existed reads as play.
    kind: Literal["play", "certify", "check"] = "play"
    # A check run's reference to the seed the controller keeps privately; random, never
    # derived from the seed or its file.
    seed_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    # Set at admission: a seeded play run's artifacts live only under the private root, and
    # a record without a classification, as one written before them, fails closed.
    classification: Literal["ordinary", "seeded"] | None = None
    # A check run's receipt outcome: a code, never the receipt's contents or digest.
    receipt: str | None = None
    # The config a play run's episode runs, a path inside the harness; unset, the smoke
    # config.
    config: str | None = None
    # An ordinary play run's chosen deck and stake; unset without --deck or --stake, and on
    # a seeded run, whose private record keeps it.
    configuration: LaunchPair | None = None
    # A seeded play run's study policy, the only one the launch takes; unset, play is
    # unchecked. A code, never anything of the seed.
    soul_check: Literal[NO_SOUL] | None = None
    # A model run's agent, model and caps; unset for the heuristic.
    model_run: ModelRun | None = None
    # Set once a tick finds the run's tunnel to its proxy gone.
    model_link: Literal["lost"] | None = None
    # The model run's spend, copied from its proxy's final file at teardown.
    model_spend: ModelSpend | None = None
    # The harness archive the run pushes.
    harness: Harness | None = None
    # The selected certificate a play run pushes, read at its launch.
    certificate_used: CertificateUsed | None = None
    state: Literal["provisioning", "create_unresolved", "running", "tearing_down", "torn_down",
                   "cleanup_unverified"]
    created_at: AwareDatetime
    deadline: AwareDatetime
    reserved_usd: float = Field(ge=0)
    resources: list[Resource] = []
    # IDs whose tags stopped matching; the unmatched watch owns them from then on.
    released: list[int] = []
    create_attempted_at: AwareDatetime | None = None
    # A 4xx answered the create, so the provider made nothing.
    create_rejected: bool = False
    # The Droplet's public IPv4 address, for SSH only; status never shows it.
    address: str | None = None
    # The latest SSH attempt's failure, cleared by a success; it names a boot timeout.
    last_ssh_failure: Literal["unreachable", "host_key_mismatch"] | None = None
    worker_started_at: AwareDatetime | None = None
    # The worker's latest report, kept after the Droplet is gone.
    worker_status: WorkerStatus | None = None
    # The most committed moves a read has shown; only a higher count restarts the grace.
    actions_seen: int = Field(default=0, ge=0)
    # Likewise for the worker's heartbeat count.
    beats_seen: int = Field(default=0, ge=0)
    grace_from: AwareDatetime | None = None
    # How the copy of the run's archive went: "copied", or why not. Unset when none was
    # tried. Records kept from the scripted driver name the copy of its results file.
    results_copy: str | None = None
    # A certify run's certificate store: "stored", or the check that failed.
    certificate: str | None = None
    # A play run's store import: "imported", "directory_sync_failed" while the store is in
    # place but its rename is not yet durable, or the check that failed.
    store_import: str | None = None
    # The episode a play run imported, kept from its verification while its import is
    # directory_sync_failed.
    episode_summary: EpisodeSummary | None = None
    # A seeded run's imported game, in place of its episode, which only its private record
    # names.
    seeded_summary: SeededSummary | None = None
    cancel_requested: bool = False
    teardown_reason: str | None = None
    teardown_started_at: AwareDatetime | None = None
    verified_at: AwareDatetime | None = None
    settled_usd: float | None = Field(default=None, ge=0)
    history: list[Transition] = []

    @property
    def live(self):
        return self.state in LIVE_STATES

    def resource_ids(self):
        return {resource.id for resource in self.resources}

    def resource(self, droplet_id):
        return next(resource for resource in self.resources if resource.id == droplet_id)

    def remember(self, droplet_id):
        if droplet_id not in self.resource_ids() and droplet_id not in self.released:
            self.resources.append(Resource(id=droplet_id))

    def release(self, droplet_id):
        self.resources = [r for r in self.resources if r.id != droplet_id]
        self.released.append(droplet_id)

    def move(self, state, at, reason=None):
        self.state = state
        self.history.append(Transition(at=at, state=state, reason=reason))


class Replayed(BaseModel):
    """Already paid on prior attempts. Only the logical score includes this prefix."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    actions: int = Field(gt=0)
    measured: int = Field(ge=0)
    held: int = Field(ge=0)
    seconds: float = Field(ge=0)
    replay_seconds: float = Field(default=0, ge=0)


class GameRecord(LaterFields):
    """One game: what it plays, how it went and what came home. Its worker's record holds
    the machine and the money; a game holds neither, and no create field, so nothing reads
    a game as a create to resolve."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    LATER = ("replayed", "replay_failed")
    replayed: Replayed | None = None
    replay_failed: bool = False
    game_id: GameId
    worker_id: GameId
    assignment: int = Field(default=1, ge=1)
    # assigned to its worker; started once its start may have been sent; playing once the
    # worker reported play begun; ended with its result.
    state: Literal["assigned", "started", "playing", "ended"]
    # Written before the start is sent: from then on the game counts as started.
    start_sent_at: AwareDatetime | None = None
    # The game's limit, from its start, never past its worker's deadline.
    deadline: AwareDatetime | None = None
    # How the game ended: a run record's teardown reason, as the game's own.
    result: str | None = None
    batch_id: str | None = Field(default=None, pattern=RUN_ID_PATTERN)
    kind: Literal["play", "certify", "check"] = "play"
    seed_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    classification: Literal["ordinary", "seeded"] | None = None
    receipt: str | None = None
    config: str | None = None
    configuration: LaunchPair | None = None
    soul_check: Literal[NO_SOUL] | None = None
    model_run: ModelRun | None = None
    model_link: Literal["lost"] | None = None
    model_spend: ModelSpend | None = None
    harness: Harness | None = None
    certificate_used: CertificateUsed | None = None
    worker_status: WorkerStatus | None = None
    actions_seen: int = Field(default=0, ge=0)
    beats_seen: int = Field(default=0, ge=0)
    grace_from: AwareDatetime | None = None
    results_copy: str | None = None
    certificate: str | None = None
    store_import: str | None = None
    episode_summary: EpisodeSummary | None = None
    seeded_summary: SeededSummary | None = None
    history: list[Transition] = []

    @property
    def ended(self):
        return self.state == "ended"

    @property
    def batch(self):
        return self.batch_id or self.game_id

    @property
    def import_pending(self):
        """A play game's copied archive awaits its import: the record keeps the archive's
        descriptor, or for a seeded game its private record does, and its import has not
        ended, or ended with the sync of its rename failed. A certify game, or a record kept
        from the scripted driver, never has one."""
        status = self.worker_status
        described = self.classification == "seeded" or (
            status is not None and status.evidence_archive is not None)
        return (self.kind == "play" and self.results_copy == "copied" and described
                and self.store_import in (None, "directory_sync_failed"))

    def move(self, state, at, reason=None):
        self.state = state
        self.history.append(Transition(at=at, state=state, reason=reason))


def legacy_game(record: RunRecord):
    """The one game of a record in the shape before workers, as a game record. A view only:
    it is never saved over the run record, and a game file saved for the run wins over it."""
    if not record.live:
        state = "ended"
    elif record.state == "running":
        state = "playing"
    else:
        state = "started" if record.worker_started_at is not None else "assigned"
    return GameRecord(
        game_id=record.run_id, worker_id=record.run_id, state=state,
        deadline=record.deadline,
        result=record.teardown_reason if state == "ended" else None,
        history=[Transition(at=record.history[-1].at, state=state)],
        **{name: getattr(record, name) for name in GAME_FIELDS})


# A game ended because its worker record was never written.
REFUSED = "refused"


def never_admitted(game: GameRecord, worker: RunRecord | None):
    """Whether the game's admission never finished: it has no worker record, and it is
    still assigned with no start marked, or ended as refused for that. Only a crash between
    admission's two writes leaves such a game. A game that got further and has no worker
    record is damage: its worker may be out there playing it."""
    return worker is None and game.start_sent_at is None and (
        game.state == "assigned" or (game.ended and game.result == REFUSED))


class UnmatchedDroplet(BaseModel):
    """An owner-tagged Droplet without one usable run tag: never deleted, only watched."""

    model_config = ConfigDict(extra="forbid")

    droplet_id: int
    found_at: AwareDatetime


class InventoryCheck(BaseModel):
    """The last read of the owner-tag inventory; an incomplete one closes the gate."""

    complete: bool
    at: AwareDatetime


class Records(BaseModel):
    """What one read of the ledger returned. Not a snapshot: the files are read one by one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    runs: list[RunRecord]
    unmatched: list[UnmatchedDroplet]
    inventory: InventoryCheck | None
    # Read after the runs, so a game an admission wrote before its worker is never missed.
    games: list[GameRecord] = []


class Ledger:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.runs_dir = self.root / "runs"
        self.games_dir = self.root / "games"
        self.unmatched_dir = self.root / "unmatched"
        self.inventory_path = self.root / "inventory.json"

    def get(self, run_id):
        path = self.runs_dir / f"{run_id}.json"
        return read_record(path) if present(path, "file") else None

    def runs(self):
        return [read_record(path) for path in json_files(self.runs_dir)]

    def save(self, record: RunRecord):
        durable_json(self.runs_dir / f"{record.run_id}.json", record.model_dump(mode="json"))

    def save_game(self, game: GameRecord):
        durable_json(self.games_dir / f"{game.game_id}.json", game.model_dump(mode="json"))

    def get_game(self, game_id):
        path = self.games_dir / f"{game_id}.json"
        return read_game(path) if present(path, "file") else None

    def game_of(self, worker: RunRecord):
        """The worker's game, the one a worker holds while it plays one game: its saved
        record, or for a run in the shape before workers, the view of the game it holds
        itself, unless a game file was since saved for it. None for a worker given none. A
        game the worker names but no file holds is damage: it was written before the worker."""
        if worker.games is None:
            return self.get_game(worker.run_id) or legacy_game(worker)
        if not worker.games:
            return None
        game = self.get_game(worker.games[-1])
        if game is None or game.worker_id != worker.run_id:
            raise LedgerDamaged("LEDGER_DAMAGED")
        return game

    def assigned(self, worker):
        """All games still owned by this worker, in assignment order."""
        if worker.games is None:
            return [self.game_of(worker)]
        assigned = []
        for name in worker.games:
            game = self.get_game(name)
            if game is None or game.worker_id != worker.run_id:
                raise LedgerDamaged("LEDGER_DAMAGED")
            assigned.append(game)
        return assigned

    def reread(self, game: GameRecord):
        """The game as the ledger holds it now: its saved file, or for the view of a run in
        the shape before workers, a fresh view of that run."""
        return self.get_game(game.game_id) or legacy_game(self.get(game.worker_id))

    def check_games(self, runs=None, games=None):
        """Raise LedgerDamaged when a live worker's game can't be read, or an unended game
        that got past its admission has no worker record: a worker may then be playing a
        game no reader can see, so every pass that would end it stops, and nothing is
        deleted. Checks `runs` against `games` when a read already holds both."""
        runs = self.runs() if runs is None else runs
        found = {game.game_id: game for game in (self.games(runs) if games is None else games)}
        for worker in runs:
            named = found.get(worker.games[-1]) if worker.live and worker.games else None
            if worker.live and worker.games and (named is None
                                                 or named.worker_id != worker.run_id):
                raise LedgerDamaged("LEDGER_DAMAGED")
        workers = {worker.run_id for worker in runs}
        for game in found.values():
            # Read again before it counts: a worker recorded after `runs` was read may
            # have started its game by the time the games were.
            if (not game.ended and game.worker_id not in workers
                    and not never_admitted(game, None) and self.get(game.worker_id) is None):
                raise LedgerDamaged("LEDGER_DAMAGED")

    def games(self, runs=None):
        """Every game: each saved, then each run's in the shape before workers that has no
        game file of its own, from `runs` when a read already holds them."""
        saved = [read_game(path) for path in json_files(self.games_dir)]
        named = {game.game_id for game in saved}
        return saved + [legacy_game(record) for record in (self.runs() if runs is None else runs)
                        if record.games is None and record.run_id not in named]

    def unmatched(self):
        return [UnmatchedDroplet.model_validate_json(path.read_text())
                for path in json_files(self.unmatched_dir)]

    def save_unmatched(self, record: UnmatchedDroplet):
        durable_json(self.unmatched_dir / f"{record.droplet_id}.json",
                     record.model_dump(mode="json"))

    def note_unmatched(self, droplet_id, now):
        """Start watching a Droplet this controller must not delete; it blocks from then on."""
        if any(record.droplet_id == droplet_id for record in self.unmatched()):
            return
        self.save_unmatched(UnmatchedDroplet(droplet_id=droplet_id, found_at=now))

    def inventory(self):
        if not present(self.inventory_path, "file"):
            return None
        return InventoryCheck.model_validate_json(self.inventory_path.read_text())

    def save_inventory(self, complete, at):
        check = InventoryCheck(complete=complete, at=at)
        durable_json(self.inventory_path, check.model_dump(mode="json"))

    def read(self):
        """Each kind of record once. Takes no lock; the caller decides whether to hold one."""
        # Hazard: a sweep writes runs, then unmatched Droplets, then the inventory. Reading in the
        # opposite order keeps a complete inventory from coming with records older than its sweep.
        inventory = self.inventory()
        unmatched = self.unmatched()
        runs = self.runs()
        games = self.games(runs)
        self.check_games(runs, games)
        return Records(runs=runs, unmatched=unmatched, inventory=inventory, games=games)

    @contextmanager
    def lock(self, wait_seconds=0.0):
        """Serialize every ledger mutation between the controller and the reconciler, except
        a controller step's writes to its own run, which the run lock covers."""
        with exclusive(self.root / "ledger.lock", wait_seconds, "LEDGER_BUSY"):
            yield

    @contextmanager
    def run_lock(self, run_id, wait_seconds=0.0):
        """Held by a controller step and any other writer acting on a live run. Pool
        steps briefly take the ledger lock inside it to serialize claims and starts.
        Only a writer holding
        no ledger lock may wait for it, so a step's network waits never hold up the ledger.
        The file is never deleted: a waiter may have it open, and would lock a file no one
        else sees."""
        with exclusive(self.root / "locks" / f"{run_id}.lock", wait_seconds, "RUN_BUSY"):
            yield

    def claim(self, held, run_id):
        """Take the run lock into `held`, an ExitStack, if no one holds it; else False."""
        try:
            held.enter_context(self.run_lock(run_id))
        except LedgerBusy:
            return False
        return True

    @contextmanager
    def import_lock(self):
        """Held through an import pass, so one pass at a time imports a ledger's stores. It
        never waits: LedgerBusy("IMPORT_BUSY") while another pass holds it."""
        with exclusive(self.root / "import.lock", 0.0, "IMPORT_BUSY"):
            yield

    @contextmanager
    def controller_lock(self):
        """Held for a controller's lifetime, so a restart knows the previous one is gone."""
        with exclusive(self.root / "controller.lock", 0.0, "CONTROLLER_BUSY"):
            yield


def present(path: Path, kind):
    """Whether a ledger path exists as a "file" or a "directory".

    Only a stat that says the path is not there counts as missing. A path of the wrong
    type is damage, and any other error (no permission, a file where a parent directory
    should be) is raised as it is: neither may read as an empty ledger.
    """
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    if not (stat.S_ISREG(mode) if kind == "file" else stat.S_ISDIR(mode)):
        raise LedgerDamaged("LEDGER_DAMAGED")
    return True


def json_files(directory: Path):
    if not present(directory, "directory"):
        return []
    # iterdir raises when the directory cannot be listed, where glob would hide it.
    # Interrupted writes leave only *.tmp files, which never count.
    return sorted(path for path in directory.iterdir() if path.name.endswith(".json"))


def read_record(path: Path):
    """Parse a run record, then check what every writer guarantees but the model cannot.

    A new record has no history until its first move(), so these are checked on records
    read back, not in the model: a record is always moved before it is saved, its state
    is only ever assigned by move(), and teardown settles it before moving it to torn_down.
    """
    record = RunRecord.model_validate_json(path.read_text())
    if not record.history or record.history[-1].state != record.state:
        raise LedgerDamaged("LEDGER_DAMAGED")
    if record.state == "torn_down" and record.settled_usd is None:
        raise LedgerDamaged("LEDGER_DAMAGED")
    return record


def read_game(path: Path):
    """Parse a game record, then check what every writer guarantees: it is moved before it
    is saved, and an ended game names its result. A file that doesn't parse is damage too,
    so a worker whose game can't be read is held, never torn down on a guess."""
    try:
        game = GameRecord.model_validate_json(path.read_text())
    except ValueError:
        raise LedgerDamaged("LEDGER_DAMAGED") from None
    if not game.history or game.history[-1].state != game.state:
        raise LedgerDamaged("LEDGER_DAMAGED")
    if game.ended and game.result is None:
        raise LedgerDamaged("LEDGER_DAMAGED")
    return game


@contextmanager
def exclusive(path: Path, wait_seconds, busy_code):
    ensure_directory(path.parent)
    give_up = time.monotonic() + wait_seconds
    with path.open("a") as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    raise LedgerBusy(busy_code) from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)

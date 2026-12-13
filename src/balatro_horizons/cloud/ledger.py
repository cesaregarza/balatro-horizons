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


class SeededSummary(BaseModel):
    """What the ledger keeps of a seeded run's game: its outcome code, the ante and round it
    reached and its committed actions. Never the episode, its archive or anything of the
    seed."""

    model_config = ConfigDict(extra="forbid")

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


class ModelRun(BaseModel):
    """A model run's agent, its model and its two caps. Never the key or the token."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    agent: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    model: str = Field(min_length=1, max_length=200)
    max_episode_cost_usd: float = Field(gt=0)
    max_batch_cost_usd: float = Field(gt=0)


class ModelSpend(BaseModel):
    """A model run's spend from its proxy's file: provider-measured spend and held exposure
    apart, any reservation still open, the upstream calls by kind and the refusals by code."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    cap_usd: float = Field(ge=0)
    measured_usd: float = Field(ge=0)
    exposure_usd: float = Field(ge=0)
    open_usd: float = Field(ge=0)
    paid_calls: int = Field(ge=0)
    count_calls: int = Field(ge=0)
    refusals: dict[str, int] = {}
    reservation_exceeded: bool = False
    final: bool = False


class Transition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: AwareDatetime
    state: str
    reason: str | None = None


class WorkerStatus(LaterFields):
    """The worker's status file: its stage, its heartbeats, and on the way out, what it saw
    and the archive it packed. Records kept from the scripted driver also hold its committed
    moves and how its play ended; nothing writes those now."""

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
    observed: dict[Literal["kernel", "packages_sha256", "steamrt4", "game_version",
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


class RunRecord(LaterFields):
    # Times must carry a zone and amounts must be finite: the gate subtracts and sums them.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    LATER = ("kind", "harness", "beats_seen", "certificate", "certificate_used",
             "store_import", "episode_summary", "config", "model_run", "model_link",
             "model_spend", "batch_id", "seed_ref", "receipt", "classification",
             "seeded_summary", "configuration", "soul_check")

    run_id: str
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

    @property
    def batch(self):
        return self.batch_id or self.run_id

    @property
    def import_pending(self):
        """A play run's copied archive awaits its import: the record keeps the archive's
        descriptor, or for a seeded run its private record does, and its import has not
        ended, or ended with the sync of its rename failed. A certify run, or a record kept
        from the scripted driver, never has one."""
        status = self.worker_status
        described = self.classification == "seeded" or (
            status is not None and status.evidence_archive is not None)
        return (self.kind == "play" and self.results_copy == "copied" and described
                and self.store_import in (None, "directory_sync_failed"))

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


class Ledger:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.runs_dir = self.root / "runs"
        self.unmatched_dir = self.root / "unmatched"
        self.inventory_path = self.root / "inventory.json"

    def get(self, run_id):
        path = self.runs_dir / f"{run_id}.json"
        return read_record(path) if present(path, "file") else None

    def runs(self):
        return [read_record(path) for path in json_files(self.runs_dir)]

    def save(self, record: RunRecord):
        durable_json(self.runs_dir / f"{record.run_id}.json", record.model_dump(mode="json"))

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
        return Records(runs=runs, unmatched=unmatched, inventory=inventory)

    @contextmanager
    def lock(self, wait_seconds=0.0):
        """Serialize every ledger mutation between the controller and the reconciler, except
        a controller step's writes to its own run, which the run lock covers."""
        with exclusive(self.root / "ledger.lock", wait_seconds, "LEDGER_BUSY"):
            yield

    @contextmanager
    def run_lock(self, run_id, wait_seconds=0.0):
        """Held by a controller step, which holds no other lock, and by any other writer
        that acts on a live run, so one writer at a time changes it. Only a writer holding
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

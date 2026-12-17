"""The provider and worker interfaces the controller depends on."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import JsonValue

from .ledger import WorkerStatus


class ProviderError(Exception):
    """A provider call that failed; the message is a short code, never a response body."""


class NoTimeLeft(ProviderError):
    """NO_TIME_LEFT: a call ran out of the time it was given. `may_have_acted` is false only
    when no attempt the provider may have acted on was made: none was in flight when the
    time ran out, and each one before was answered 429, which the API answers before
    acting. The call then made nothing."""

    def __init__(self, may_have_acted):
        super().__init__("NO_TIME_LEFT")
        self.may_have_acted = may_have_acted


@dataclass(frozen=True)
class DropletSpec:
    name: str
    region: str
    size: str
    image: str
    tags: tuple[str, ...]
    # The registered key's fingerprint, as the provider records it.
    ssh_key: str
    # The cloud-config that installs the run's pinned host key.
    user_data: str


@dataclass(frozen=True)
class Droplet:
    id: int
    name: str
    status: str
    tags: tuple[str, ...]
    # When the provider made it; None when the provider did not say or said nonsense.
    created_at: datetime | None = None
    # None until the provider reports a usable public IPv4 address.
    public_ipv4: str | None = None
    # The shape of the networks the provider sent, with every value dropped; None if none.
    network_shape: JsonValue | None = None


@dataclass(frozen=True)
class InboundRule:
    protocol: str
    ports: str
    # Each source as (kind, value), for example ("addresses", "203.0.113.7/32").
    sources: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Firewall:
    tags: tuple[str, ...]
    inbound_rules: tuple[InboundRule, ...]


@dataclass(frozen=True)
class Size:
    slug: str
    available: bool
    price_hourly: float
    regions: tuple[str, ...]


class Provider(Protocol):
    def create_droplet(self, spec: DropletSpec, *,
                       time_left: Callable[[], float] | None = None) -> Droplet:
        """`time_left`, when given, returns the seconds the create may still take. No
        attempt starts once none is left, each attempt and each wait before a retry fits in
        what is left, and a create that runs out raises NoTimeLeft: its outcome is unknown
        unless it says no attempt may have acted. Without it, the create keeps its retry
        policy.
        """

    def get_droplet(self, droplet_id: int, *,
                    time_left: Callable[[], float] | None = None) -> Droplet | None:
        """Return None when the provider answers 404: the Droplet is gone.

        `time_left`, when given, returns the seconds the read may still take. No attempt
        starts once none is left, each attempt and each wait before a retry fits in what
        is left, and a read that runs out raises. Without it, the read keeps its full
        retry policy.
        """

    def list_droplets(self, tag: str) -> list[Droplet]: ...

    def find_droplets_by_name(self, name: str) -> list[Droplet]: ...

    def list_create_actions(self, since: datetime) -> list["CreateAction"]:
        """The Droplet create actions the read found, newest first, back to `since`. A
        page past where the read stops is never read, so a result proves only what it
        contains. A disorder on the pages read fails the read.

        Creates that have no resource ID yet are kept, and so is each action's status.
        """

    def list_destroy_actions(self, since: datetime, *,
                             time_left: Callable[[], float] | None = None) -> list["DestroyAction"]:
        """The Droplet destroy actions the read found, newest first, back to `since`. A
        page past where the read stops is never read, so a result proves only what it
        contains. A disorder on the pages read fails the read.

        `time_left`, when given, budgets each page's attempts and waits: they fit in what
        is left, and a read that runs out raises NO_TIME_LEFT. Decoding a received page is
        not budgeted, so the caller rechecks the budget before trusting the result. Without
        `time_left`, every page keeps the full retry policy.
        """

    def delete_droplet(self, droplet_id: int) -> bool:
        """Delete one Droplet by ID; True only when the provider acknowledged the DELETE."""

    def ssh_key_registered(self, fingerprint: str) -> bool: ...

    def get_firewall(self, firewall_id: str) -> Firewall | None:
        """Return None when the provider answers 404."""

    def list_sizes(self) -> list[Size]: ...


@dataclass(frozen=True)
class CreateAction:
    # None while the provider has not yet named the Droplet it is making.
    resource_id: int | None
    started_at: datetime
    status: str


@dataclass(frozen=True)
class DestroyAction:
    id: int
    resource_id: int | None
    started_at: datetime
    status: str


@dataclass(frozen=True)
class WorkerReport:
    """One read of a running worker. It carries no time: only the controller's clock decides.

    It says one of four things: no news, when the read failed or found nothing, and every
    field is unset; progress, as the worker's heartbeat count, or the committed-move count a
    worker of the scripted driver reports; finished, with the counts; or a named failure.
    """

    actions: int | None = None
    beats: int | None = None
    finished: bool = False
    # worker_failed:<stage>, a seeded worker's own failure, or worker_status_malformed for
    # a status that does not parse.
    failure: str | None = None
    # The status the read found, which the run keeps.
    status: WorkerStatus | None = None


class WorkerChannel(Protocol):
    """Progress, completion and failure reported by a running worker."""

    def report(self, run_id: str, timeout: float) -> WorkerReport:
        """One read, which may take no more than `timeout` seconds."""


# The failures a seeded worker names itself, which end the run under their own names: a
# refused game a job already began among them, which is no failed reset.
SEEDED_FAILURES = ("seed_not_applied", "boundary_unwritable", "game_already_started")
# A play worker's stop on a pair that isn't the launch's, before anything was played.
PLAY_FAILURES = ("configuration_not_applied",)
RESET_FAILED = "worker_reset_failed"


def worker_failure(record, status):
    """How a failed worker's run ends: a seeded worker's own failure, or any play worker's
    stop on its pair, by its name; any other by the stage that failed. A reset that failed
    or proved less than a clean machine retires its worker under its own name."""
    if record.classification == "seeded" and status.reason in SEEDED_FAILURES:
        return status.reason
    if status.stage == "reset":
        return RESET_FAILED
    if record.kind == "play" and status.reason in PLAY_FAILURES:
        return status.reason
    return f"worker_failed:{status.stage}"

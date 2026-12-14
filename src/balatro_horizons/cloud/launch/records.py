"""The launcher's files: the inbox the dashboard files into, and the records only the
launcher writes, under its lock.

An inbox item is both the request and its doorbell: the path unit starts the launcher when
one lands. Every start answers each item it reads and then removes it, or moves it aside, so
nothing makes the path unit fire again and again. A record is the request's whole story: the
signed terms once issued, the take, each run's outcome and its final state. The challenge is
the SHA256 of the terms exactly as the record holds them.
"""

import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from balatro_horizons.storage.journal import digest

from ..certificates import read_capped
from ..durable import durable_json, sync_directory
from ..settings import DEFAULT_STAKE, Effort, PresetName, Stake
from .identity import strict_json

EXPIRY = timedelta(minutes=5)
REQUEST_ID = r"^[0-9a-f]{32}$"
HASH = r"^[0-9a-f]{64}$"
ITEM = re.compile(r"([0-9a-f]{32})\.(prepare|confirm)\.json")
# Anyone who reaches the dashboard can ask for a challenge, so open ones are capped.
OPEN_CHALLENGES = 4
NOTES_KEPT = 8
REJECTED_KEPT = 64
FINAL_STATES = ("admitted", "refused", "expired")


class LaunchPaths:
    def __init__(self, ledger_root):
        self.root = Path(ledger_root) / "launch"
        self.inbox = self.root / "inbox"
        self.records = self.root / "records"
        self.owner = self.root / "owner"
        self.rejected = self.root / "rejected"
        self.lock = self.root / "launcher.lock"

    def item(self, request_id, kind):
        return self.inbox / f"{request_id}.{kind}.json"

    def record(self, request_id):
        return self.records / f"{request_id}.json"


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Variant(Model):
    preset: PresetName
    effort: Effort | None = None


class Selection(Model):
    variants: list[Variant] = Field(min_length=1)
    cap_scope: Literal["game", "run"] = "game"
    # Digits survive the browser round trip unchanged.
    model_cap: str = Field(pattern=r"^[0-9]{1,10}(\.[0-9]{1,6})?$")
    infrastructure_cap: str | None = Field(default=None, pattern=r"^[0-9]{1,10}(\.[0-9]{1,6})?$")


class LaunchRequest(Model):
    stake: Stake = DEFAULT_STAKE
    benchmark: Selection | None = None
    preset: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")
    # The operator's setting bounds it, checked before any run ID is expanded.
    count: int = Field(ge=1, strict=True)
    preview_hash: str = Field(pattern=HASH)


class PrepareItem(LaunchRequest):
    request_id: str = Field(pattern=REQUEST_ID)
    ledger_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class ConfirmItem(Model):
    request_id: str = Field(pattern=REQUEST_ID)
    assertion: dict


class Note(Model):
    at: AwareDatetime
    code: str
    check: str | None = None


class Transition(Model):
    state: str
    at: AwareDatetime


class RunOutcome(Model):
    run_id: str
    outcome: str
    state: str | None = None
    reasons: list[str] = []


class LaunchRecord(Model):
    request_id: str = Field(pattern=REQUEST_ID)
    request: LaunchRequest
    state: Literal["issued", "taken", "launched", "interrupted", "admitted", "refused",
                   "expired"]
    # The signed part, kept as it was written: the request and ledger IDs, the plan, a
    # nonce, the time of issue and the expiry.
    terms: dict | None = None
    plan_hash: str | None = None
    reasons: list[str] = []
    assertion_sha256: str | None = None
    runs: list[RunOutcome] = []
    notes: list[Note] = []
    reconciliation_needed_at: AwareDatetime | None = None
    final_at: AwareDatetime | None = None
    history: list[Transition] = []

    @property
    def taken(self):
        return any(step.state == "taken" for step in self.history)

    @property
    def unfinished(self):
        """Taken, and not yet final, whatever its state says since: the restart trigger."""
        return self.taken and self.final_at is None

    @property
    def run_ids(self):
        return [] if self.terms is None else list(self.terms["plan"]["run_ids"])

    def move(self, state, at, final=None):
        """`final` says whether the move ends the request; without it, a state in
        FINAL_STATES does."""
        self.state = state
        self.history.append(Transition(state=state, at=at))
        if final is None:
            final = state in FINAL_STATES
        if final:
            self.final_at = at

    def note(self, code, at, check=None):
        """Keep the last few notes, each also one JSON line on stderr for the journal."""
        self.notes = [*self.notes, Note(at=at, code=code, check=check)][-NOTES_KEPT:]
        log({"request_id": self.request_id, "note": code, "check": check})


def log(fields):
    print(json.dumps(fields, sort_keys=True), file=sys.stderr, flush=True)


def challenge(terms):
    """What the passkey signs: the SHA256 of the record's terms."""
    return bytes.fromhex(digest(terms))


def expires_at(record):
    return datetime.fromisoformat(record.terms["expires_at"])


def within_expiry(record, now):
    """The launcher's clock against its own record. A host without a battery clock can come
    back from a power cut with its clock behind, so a time before the issue counts as expired
    too."""
    return datetime.fromisoformat(record.terms["issued_at"]) <= now < expires_at(record)


class LaunchFiles:
    """The records and the inbox of one ledger."""

    def __init__(self, ledger_root):
        self.paths = LaunchPaths(ledger_root)

    def get(self, request_id):
        path = self.paths.record(request_id)
        if not path.exists():
            return None
        return LaunchRecord.model_validate_json(path.read_bytes())

    def all(self):
        if not self.paths.records.is_dir():
            return []
        return [LaunchRecord.model_validate_json(path.read_bytes())
                for path in sorted(self.paths.records.glob("*.json"))]

    def save(self, record):
        durable_json(self.paths.record(record.request_id), record.model_dump(mode="json"),
                     private=record.request.benchmark is not None)

    def item_names(self):
        """Every name in the inbox the path unit's glob matches, in order."""
        if not self.paths.inbox.is_dir():
            return []
        return sorted(name for name in os.listdir(self.paths.inbox) if name.endswith(".json"))

    def waiting(self, request_id, kind):
        return self.paths.item(request_id, kind).exists()

    def read_item(self, name):
        """The item at `name`, or None for anything that isn't an item: a name or content
        that doesn't conform, a link, or a file over the cap."""
        match = ITEM.fullmatch(name)
        if match is None:
            return None
        model = PrepareItem if match.group(2) == "prepare" else ConfirmItem
        try:
            item = model.model_validate(strict_json(read_capped(self.paths.inbox, [name])))
        except (OSError, ValueError, ValidationError):
            return None
        return item if item.request_id == match.group(1) else None

    def file_item(self, request_id, kind, item):
        durable_json(self.paths.item(request_id, kind), item.model_dump(mode="json"))

    def remove_item(self, name):
        (self.paths.inbox / name).unlink(missing_ok=True)
        sync_directory(self.paths.inbox)

    def move_aside(self, name):
        """Out of the inbox for good: into rejected/, or deleted once that holds its cap."""
        source = self.paths.inbox / name
        try:
            self.paths.rejected.mkdir(exist_ok=True)
            if len(os.listdir(self.paths.rejected)) >= REJECTED_KEPT:
                raise OSError("rejected items at their cap")
            os.replace(source, self.paths.rejected / f"{name}.{uuid.uuid4().hex}")
            sync_directory(self.paths.rejected)
        except OSError as error:
            source.unlink(missing_ok=True)
            log({"item": name, "deleted": str(error)})
        sync_directory(self.paths.inbox)


def open_challenges(records, now):
    """Issued records not yet expired: each one a challenge anyone could still confirm."""
    return sum(record.state == "issued" and within_expiry(record, now) for record in records)


def assertion_digest(assertion):
    return digest(assertion)

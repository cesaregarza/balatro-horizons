"""Start games from the dashboard: mounted only with --cloud-launch, on a view-only server
bound to the controller's settings file and its exact public origin.

These routes read the ledger, the settings file, the launcher's records and the owner's
passkey, and file one inbox item per step. They never read a key, never build a provider
client, and never authorize a launch: the operator token only reads and files. Only the
owner's passkey authorizes one, and the launcher checks it again, with its own clock and its
own files, before it acts. One lock covers each check and the filing it allows, so two
requests can't both pass a check that only one may.
"""

import re
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from balatro_horizons.cloud import durable, pool
from balatro_horizons.cloud.launch import benchmark
from balatro_horizons.cloud.launch.identity import IDENTIFIED, read_identity
from balatro_horizons.cloud.launch.owner import confirmation_refusal, read_owner, request_options
from balatro_horizons.cloud.launch.plan import (
    CountOffer,
    count_refusals,
    preview_terms,
    public_terms,
    usd,
)
from balatro_horizons.cloud.launch.records import (
    EXPIRY,
    ITEM,
    OPEN_CHALLENGES,
    ConfirmItem,
    LaunchFiles,
    PrepareItem,
    assertion_digest,
    open_challenges,
    within_expiry,
)
from balatro_horizons.cloud.ledger import Ledger, LedgerBusy
from balatro_horizons.cloud.settings import DEFAULT_STAKE, Stake, read_settings, utc_now
from balatro_horizons.storage.journal import digest

from .middleware import require_operator
from .models import BenchmarkPreview, LaunchConfirm, LaunchStart

router = APIRouter(dependencies=[Depends(require_operator)])
BODY_BYTES = 1 << 16
REQUEST_ID = re.compile(r"[0-9a-f]{32}")


@dataclass
class LaunchBinding:
    """What the routes are bound to at startup. Tests may set the clock."""

    origin: str
    rp_id: str
    data_root: Path
    settings_path: Path
    clock: Callable = utc_now
    lock: threading.Lock = field(default_factory=threading.Lock)


class Refusal(Exception):
    def __init__(self, status, body):
        super().__init__(body["error"])
        self.status, self.body = status, body


def refused(status, code, **extra):
    return Refusal(status, {"error": code, **extra})


class Reading:
    """One read of everything a check needs, so every answer is made from one view."""

    def __init__(self, binding):
        self.binding = binding
        try:
            self.settings, self.settings_sha256 = read_settings(binding.settings_path)
        except (OSError, ValueError, yaml.YAMLError):
            raise refused(503, "CLOUD_SETTINGS_INVALID") from None
        self.ledger = Ledger(binding.data_root / "cloud")
        self.files = LaunchFiles(self.ledger.root)
        try:
            # Items first: the launcher saves a record before it removes the item it answers,
            # so a request it answers between these reads is still found.
            self.items = set(self.files.item_names())
            self.records = self.ledger.read()
            self.launches = {record.request_id: record for record in self.files.all()}
        except (OSError, ValueError):
            raise refused(503, "CLOUD_LEDGER_UNREADABLE") from None
        self.ledger_state, identity = read_identity(self.ledger.root)
        self.ledger_id = identity.ledger_id if self.ledger_state == IDENTIFIED else None
        self.owner = read_owner(self.files.paths)
        self.now = binding.clock()

    def waiting(self, request_id, kind):
        return f"{request_id}.{kind}.json" in self.items

    def busy(self, kinds=("prepare", "confirm"), challenges=True):
        """Whether a launch is in flight: a live run, a taken request not yet resolved, an
        item of `kinds` still waiting for the launcher, or, with `challenges`, the open
        challenges at their cap. A challenge nobody confirmed blocks nothing until then."""
        return (any((match := ITEM.fullmatch(name)) and match.group(2) in kinds
                    for name in self.items)
                or any(run.live for run in self.records.runs)
                or any(record.unfinished for record in self.launches.values())
                or (challenges and open_challenges(self.launches.values(), self.now)
                    >= OPEN_CHALLENGES))

    def common_refusals(self):
        """What stops every count alike: the ledger's identity, the owner's passkey, and a
        launch already in flight."""
        found = [] if self.ledger_state == IDENTIFIED else [self.ledger_state]
        if self.owner is None:
            found.append("OWNER_NOT_ENROLLED")
        if self.busy():
            found.append("CLOUD_LAUNCH_BUSY")
        return found

    def refusals(self, preset, count, request_id):
        return self.common_refusals() + count_refusals(self.settings, preset, count, self.records,
                                                       self.now, request_id)

    def terms(self, preset, count, request_id, stake):
        return preview_terms(self.settings, self.settings_sha256, preset, count,
                             self.records.runs, self.now, self.ledger_id, request_id, stake)

    def require_count(self, count):
        """The operator's setting is the only count limit, checked before any run ID is
        expanded."""
        if count is not None and not 1 <= count <= self.settings.max_concurrent_workers:
            raise refused(400, "CLOUD_LAUNCH_COUNT_INVALID")

    def preview(self, preset, count, stake):
        presets = self.settings.launch_presets
        if preset is not None and preset not in presets:
            raise refused(400, "CLOUD_LAUNCH_PRESET_UNKNOWN")
        self.require_count(count)
        request_id = secrets.token_hex(16)
        slots = self.settings.max_concurrent_workers
        counts = [] if preset is None else self.offer(preset, request_id)
        terms = None if preset is None or count is None else self.terms(
            preset, count, request_id, stake)
        return {
            "request_id": request_id, "ledger": {"id": self.ledger_id, "state": self.ledger_state},
            "owner_enrolled": self.owner is not None, "slots": slots,
            **({"benchmarks": benchmark.catalog(self.settings)} if self.settings.benchmarks else {}),
            "presets": [{"name": name, "agent": value.agent, "paid": value.paid,
                         "per_game_cap_usd": usd(value.episode_micro_usd) if value.paid else None}
                        for name, value in sorted(presets.items())],
            "preset": preset, "count": count, "counts": counts, "terms": public_terms(terms),
            "refusals": [] if terms is None else self.refusals(preset, count, request_id),
            "preview_hash": None if terms is None else digest(terms),
        }

    def offer(self, preset, request_id):
        """The counts the picker offers, from one read: every count from 1 that could launch,
        then the first that can't and why, or up to the setting. A refusal that stops every
        count offers count 1 alone, carrying it. The selected count is checked on its own,
        with the launcher's checks."""
        common = self.common_refusals()
        offer = CountOffer(self.settings, preset, self.records, self.now, request_id)
        counts = []
        for size in range(1, self.settings.max_concurrent_workers + 1):
            reasons = common + offer.refusals(size)
            short = offer.shortfall_usd(size) if "INFRASTRUCTURE_BUDGET" in reasons else 0.0
            counts.append({"count": size, "refusals": reasons, "shortfall_usd": short})
            # Every refusal is the same at each count or tightens as it grows, so none clears.
            if reasons:
                break
        return counts

    def view(self, request_id):
        """The request as the browser shows it. Expiry is read from the launcher's record;
        the launcher decides it again with its own clock."""
        record = self.launches.get(request_id)
        if record is None:
            if not self.waiting(request_id, "prepare"):
                raise refused(404, "CLOUD_LAUNCH_REQUEST_UNKNOWN")
            return {"request_id": request_id, "state": "preparing", "final": False, "code": None,
                    "reasons": [], "reconciliation_needed": False,
                    "create_cleanup_verified": False, "notes": [], "terms": None,
                    "plan_code": None, "expires_at": None, "options": None, "runs": []}
        state = record.state
        if state == "issued" and self.waiting(request_id, "confirm"):
            state = "confirming"
        elif state == "issued" and not within_expiry(record, self.now):
            state = "expired"
        issued = state == "issued" and self.owner is not None
        final = record.final_at is not None or state == "expired"
        # finish() copies each recorded run's ledger state into its row when it makes the
        # record final, and an admission refusal owns no run.
        owned = [run for run in record.runs if run.outcome == "create_unresolved"]
        return {
            "request_id": request_id, "state": state, "final": final,
            "code": record.reasons[0] if record.reasons else None, "reasons": record.reasons,
            # Needed now: a final request's record keeps its note for audit, with nothing left
            # to reconcile.
            "reconciliation_needed": record.reconciliation_needed_at is not None and not final,
            "create_cleanup_verified": final and bool(owned) and all(
                run.state == "torn_down" for run in owned),
            "notes": [note.model_dump(mode="json") for note in record.notes],
            "terms": public_terms(record.terms and record.terms["plan"]),
            "plan_code": record.plan_hash and record.plan_hash[:8],
            "expires_at": record.terms and record.terms["expires_at"],
            "options": request_options(self.owner, record.terms, self.now) if issued else None,
            "runs": [] if record.request.benchmark else
                [run.model_dump(mode="json") for run in record.runs],
        }


def answer(work):
    try:
        return work()
    except Refusal as refusal:
        return JSONResponse(refusal.body, status_code=refusal.status)


async def body_of(request, model):
    """The body, refused over the cap before it is all read."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > BODY_BYTES:
            raise refused(413, "CLOUD_LAUNCH_BODY_TOO_LARGE")
    try:
        return model.model_validate_json(bytes(data))
    except ValidationError:
        raise refused(400, "INVALID_REQUEST") from None


@router.get("/api/cloud/launch/preview")
def preview(request: Request, preset: str | None = None, count: int | None = None,
            stake: Stake = DEFAULT_STAKE):
    """Counts and terms for a preset, with a fresh request ID; nothing is written."""
    return answer(lambda: Reading(request.app.state.launch).preview(preset, count, stake))


@router.get("/api/cloud/launch/requests/{request_id}")
def request_state(request: Request, request_id: str):
    def work():
        if not REQUEST_ID.fullmatch(request_id):
            raise refused(404, "CLOUD_LAUNCH_REQUEST_UNKNOWN")
        return Reading(request.app.state.launch).view(request_id)

    return answer(work)


def benchmark_quote(reading, body, request_id):
    try:
        item = LaunchStart(request_id=request_id, preset=body.preset, count=body.count,
                           stake=body.stake,
                           benchmark=body.benchmark, preview_hash="0" * 64)
        terms, reasons = benchmark.quote(reading.settings, reading.settings_sha256,
                                         reading.records, reading.now, reading.ledger_id, item)
    except (OSError, KeyError, ValueError, yaml.YAMLError):
        raise refused(400, "BENCHMARK_SELECTION_INVALID") from None
    return {"request_id": request_id, "terms": public_terms(terms),
            "refusals": reading.common_refusals() + reasons, "preview_hash": digest(terms)}


@router.post("/api/cloud/launch/benchmark")
async def benchmark_preview(request: Request):
    try:
        body = await body_of(request, BenchmarkPreview)
    except Refusal as refusal:
        return JSONResponse(refusal.body, status_code=refusal.status)
    return await run_in_threadpool(answer, lambda: benchmark_quote(
        Reading(request.app.state.launch), body, secrets.token_hex(16)))


@router.post("/api/cloud/launch/start")
async def start(request: Request):
    """File the prepare item, once: an existing request first, then busy, then the plan."""
    try:
        body = await body_of(request, LaunchStart)
    except Refusal as refusal:
        return JSONResponse(refusal.body, status_code=refusal.status)
    binding = request.app.state.launch
    return await run_in_threadpool(answer, lambda: filed_start(binding, body))


def filed_start(binding, body):
    with binding.lock:
        reading = Reading(binding)
        request_id = body.request_id
        stored = reading.launches.get(request_id)
        stored = stored.request if stored else waiting_request(reading, request_id)
        if stored is not None:
            if terms_of(stored) != terms_of(body):
                raise refused(409, "CLOUD_LAUNCH_REQUEST_REUSED")
            return synced(reading, request_id)
        if reading.busy():
            raise refused(409, "CLOUD_LAUNCH_BUSY")
        if body.benchmark is not None:
            quote = benchmark_quote(reading, body, request_id)
            if quote["preview_hash"] != body.preview_hash:
                raise refused(409, "CLOUD_LAUNCH_PLAN_CHANGED")
            if reasons := quote["refusals"]:
                raise refused(409, reasons[0], reasons=reasons)
            item = PrepareItem(ledger_id=reading.ledger_id, **body.model_dump())
            filed(reading, request_id, "prepare", item)
            return JSONResponse(reading.view(request_id), status_code=202)
        if body.preset not in reading.settings.launch_presets:
            raise refused(409, "CLOUD_LAUNCH_PLAN_CHANGED")
        reading.require_count(body.count)
        terms = reading.terms(body.preset, body.count, request_id, body.stake)
        if digest(terms) != body.preview_hash:
            raise refused(409, "CLOUD_LAUNCH_PLAN_CHANGED",
                          preview=reading.preview(body.preset, body.count, body.stake))
        reasons = reading.refusals(body.preset, body.count, request_id)
        if reasons:
            raise refused(409, reasons[0], reasons=reasons)
        item = PrepareItem(request_id=request_id, ledger_id=reading.ledger_id,
                           preset=body.preset, count=body.count, stake=body.stake,
                           preview_hash=body.preview_hash)
        filed(reading, request_id, "prepare", item)
        return JSONResponse(reading.view(request_id), status_code=202)


def terms_of(request):
    return request.preset, request.count, request.stake, request.preview_hash, request.benchmark


def waiting_request(reading, request_id):
    if not reading.waiting(request_id, "prepare"):
        return None
    item = reading.files.read_item(f"{request_id}.prepare.json")
    if item is None:
        raise refused(409, "CLOUD_LAUNCH_REQUEST_REUSED")
    return item


def synced(reading, request_id):
    """The request's view, for a retry: the inbox is synced again first, since the answer
    that filed its item may have been lost before the inbox's sync."""
    if reading.files.paths.inbox.is_dir():
        try:
            durable.sync_directory(reading.files.paths.inbox)
        except OSError:
            raise refused(503, "CLOUD_LAUNCH_NOT_FILED") from None
    return reading.view(request_id)


def filed(reading, request_id, kind, item):
    """File the item, and answer only once it and the inbox are synced. A write that fails
    takes its partial file with it; an item in place but not yet synced stays, and a retry
    finds it. The answer's view shows the item as waiting."""
    name = f"{request_id}.{kind}.json"
    try:
        reading.files.file_item(request_id, kind, item)
    except OSError:
        for partial in reading.files.paths.inbox.glob(f"{name}.*.tmp"):
            partial.unlink(missing_ok=True)
        raise refused(503, "CLOUD_LAUNCH_NOT_FILED") from None
    reading.items.add(name)


@router.post("/api/cloud/launch/confirm")
async def confirm(request: Request):
    """File the confirm item, once, after checking the assertion as the launcher will."""
    try:
        body = await body_of(request, LaunchConfirm)
    except Refusal as refusal:
        return JSONResponse(refusal.body, status_code=refusal.status)
    binding = request.app.state.launch
    return await run_in_threadpool(answer, lambda: filed_confirm(binding, body))


def filed_confirm(binding, body):
    with binding.lock:
        reading = Reading(binding)
        request_id = body.request_id
        record = reading.launches.get(request_id)
        sent = assertion_digest(body.assertion)
        if reading.waiting(request_id, "confirm"):
            item = reading.files.read_item(f"{request_id}.confirm.json")
            earlier = None if item is None else assertion_digest(item.assertion)
        else:
            earlier = record and record.assertion_sha256
        if earlier is not None:
            if earlier != sent:
                raise refused(409, "CLOUD_LAUNCH_REQUEST_REUSED")
            return synced(reading, request_id)
        if record is None or record.state != "issued":
            raise refused(409, "CLOUD_LAUNCH_NOT_ISSUED")
        if not within_expiry(record, reading.now):
            raise refused(409, "CLOUD_LAUNCH_EXPIRED")
        if reading.busy(kinds=("confirm",), challenges=False):
            raise refused(409, "CLOUD_LAUNCH_BUSY")
        if reading.owner is None:
            raise refused(409, "OWNER_NOT_ENROLLED")
        check = confirmation_refusal(reading.owner, binding.origin, binding.rp_id, record.terms,
                                     body.assertion)
        if check:
            raise refused(403, "OWNER_CONFIRMATION_INVALID", check=check)
        filed(reading, request_id, "confirm",
              ConfirmItem(request_id=request_id, assertion=body.assertion))
        return JSONResponse(reading.view(request_id), status_code=202)


def stop_terms(reading, request_id, expires):
    record = reading.launches.get(request_id)
    if not (record and record.unfinished and record.terms and record.request.benchmark
            and record.terms["ledger_id"] == reading.ledger_id and reading.owner):
        raise refused(409, "BENCHMARK_NOT_RUNNING")
    return {"action": "stop", "request_id": request_id, "plan_hash": record.plan_hash,
            "ledger_id": reading.ledger_id, "expires_at": expires}


@router.get("/api/cloud/launch/stop/{request_id}")
def stop_options(request: Request, request_id: str):
    def work():
        reading = Reading(request.app.state.launch)
        expires = (reading.now + EXPIRY).isoformat()
        terms = stop_terms(reading, request_id, expires)
        return {"expires_at": expires, "options": request_options(reading.owner, terms, reading.now)}
    return answer(work)


@router.post("/api/cloud/launch/stop")
async def stop(request: Request, expires: str):
    try:
        body = await body_of(request, LaunchConfirm)
    except Refusal as refusal:
        return JSONResponse(refusal.body, status_code=refusal.status)
    return await run_in_threadpool(answer, lambda: stop_queue(request.app.state.launch, body, expires))


def stop_queue(binding, body, expires):
    reading = Reading(binding)
    terms = stop_terms(reading, body.request_id, expires)
    try:
        if not reading.now < datetime.fromisoformat(expires) <= reading.now + EXPIRY:
            raise ValueError
    except (ValueError, TypeError):
        raise refused(409, "CLOUD_LAUNCH_EXPIRED") from None
    if confirmation_refusal(reading.owner, binding.origin, binding.rp_id, terms, body.assertion):
        raise refused(403, "OWNER_CONFIRMATION_INVALID")
    try:
        with reading.ledger.lock(2):
            key = reading.launches[body.request_id].run_ids[0]
            target = pool.read(reading.ledger, key)
            if target.request_id != body.request_id:
                raise refused(409, "BENCHMARK_NOT_RUNNING")
            if target.state == "running":
                target.record(reading.ledger, reading.now, "stop_authorized",
                              reason=assertion_digest(body.assertion))
                target.stop(reading.ledger, reading.now, "OWNER_STOP")
            return {"state": target.state}
    except (OSError, ValueError, LedgerBusy):
        raise refused(409, "BENCHMARK_STOP_UNCONFIRMED") from None

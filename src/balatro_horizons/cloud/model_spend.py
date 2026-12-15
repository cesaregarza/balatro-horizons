"""A model run's spend file: each attempt's reservation and how it settled, the run's
counts, and the digests of the reasoning items its completed responses returned.

While the run is supervised, only its proxy writes it, durably, before the step that
changed it goes on. Amounts are whole micro-dollars, always rounded up. An attempt is
released only if it was never dispatched, measured only from a well-formed usage, and
otherwise exposure: it keeps its whole reservation. The file is the truth, not the process:
a proxy that starts over an existing file loads it, and any attempt still open becomes
exposure. Once the final snapshot is written, nothing writes the file again.

The fence and a send hand off under the book's lock. Once the fence has taken it, admission
is closed and every attempt still reserved is released, so a call that comes to its handoff
after that is refused and never sent. A call that won its handoff may still reach the
provider after the final snapshot, when its process paused between the handoff and the
send, or its connection was slow to open. Such a call's reservation stays exposure, and
nothing writes the file after the final snapshot.
"""

import threading
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from balatro_horizons.config import PROVIDER_TIMEOUT_SECONDS
from balatro_horizons.harness.transport.openai import request_rates

from .durable import durable_json
from .ledger import HttpStatus, LaterFields, ModelSpend, present

HTTP_STATUS = TypeAdapter(HttpStatus)


def http_status(status):
    """The status when it is one the record can hold, else None: a provider can answer with
    any number, and one the strict reader would refuse must never reach the file."""
    try:
        return HTTP_STATUS.validate_python(status, strict=True)
    except ValidationError:
        return None

OPEN = ("reserved", "dispatched")
State = Literal["reserved", "dispatched", "measured", "exposure", "released"]


def micro_usd(charges):
    """Whole micro-dollars for (tokens, USD per million) charges, rounded up: a token at
    one USD per million is one micro-dollar."""
    total = sum((Decimal(tokens) * Decimal(str(rate)) for tokens, rate in charges), Decimal(0))
    return int(total.to_integral_value(rounding=ROUND_CEILING))


def count_charges(model, limits, input_tokens):
    """The count path's bound: the count at the highest input rate of its tier, and the
    output cap at that tier's output rate. None when no tier prices the count."""
    rates = request_rates(model, input_tokens)
    if rates is None:
        return None
    return [(input_tokens, rates.maximum_input_usd_per_million),
            (limits.max_output_tokens_per_call, rates.output_usd_per_million)]


def ceiling_charges(model, limits):
    """Hold the configured input limit for counted Claude requests. OpenAI reasoning
    replay needs the full documented window and prices that cover it."""
    if model.provider == "anthropic":
        return [(limits.max_input_tokens_per_call, model.maximum_input_usd_per_million),
                (limits.max_output_tokens_per_call, model.output_usd_per_million)]
    window = model.context_window_tokens
    if window is None or request_rates(model, window) is None:
        return None
    tiers = (model, model.rates(window))
    return [(window, max(tier.maximum_input_usd_per_million for tier in tiers)),
            (limits.max_output_tokens_per_call,
             max(tier.output_usd_per_million for tier in tiers))]


class SpendRefused(Exception):
    """The book admits no new attempt; the message is the code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Attempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: State
    reserved_micro_usd: int = Field(ge=0)
    measured_micro_usd: int | None = Field(default=None, ge=0)


class Spend(LaterFields):
    model_config = ConfigDict(extra="forbid")
    LATER = ("boundary", "refusal_checks", "count_statuses")

    run_id: str
    model: str
    cap_micro_usd: int = Field(ge=0)
    attempts: dict[str, Attempt] = Field(default_factory=dict)
    upstream_calls: dict[Literal["paid", "count"], int] = Field(
        default_factory=lambda: {"paid": 0, "count": 0})
    refusals: dict[str, int] = Field(default_factory=dict)
    # Which check refused a request, by its fixed name: never any of the request's text.
    refusal_checks: dict[str, int] = {}
    # The provider's status behind each count refused for it: a number, never its answer.
    count_statuses: dict[HttpStatus, int] = {}
    reservation_exceeded: bool = False
    reasoning_digests: list[str] = Field(default_factory=list)
    # A seeded run's boundary: written before the first request of any kind goes upstream.
    boundary: bool = False
    final: bool = False


def spend_path(ledger_root, run_id):
    return Path(ledger_root) / "model" / run_id / "spend.json"


def read_spend(path):
    """The spend file, or None when there is none. Reading creates nothing."""
    path = Path(path)
    return Spend.model_validate_json(path.read_text()) if present(path, "file") else None


def amounts(spend):
    """Classify attempts in whole micro-dollars, including unresolved reservations."""
    states = {state: 0 for state in ("measured", "exposure", "open")}
    for attempt in spend.attempts.values():
        if attempt.state == "measured":
            states["measured"] += attempt.measured_micro_usd
        elif attempt.state != "released":
            states["exposure" if attempt.state == "exposure" else "open"] += (
                attempt.reserved_micro_usd)
    return states


def totals(spend):
    """What the status and the record show: measured spend and held exposure apart."""
    states = amounts(spend)
    return ModelSpend(
        cap_usd=spend.cap_micro_usd / 1e6, measured_usd=states["measured"] / 1e6,
        exposure_usd=states["exposure"] / 1e6, open_usd=states["open"] / 1e6,
        paid_calls=spend.upstream_calls["paid"], count_calls=spend.upstream_calls["count"],
        refusals=dict(spend.refusals), refusal_checks=dict(spend.refusal_checks),
        count_statuses=dict(spend.count_statuses),
        reservation_exceeded=spend.reservation_exceeded,
        final=spend.final)


# A seeded run's proxy could not mark the boundary, so it forwarded nothing.
BOUNDARY_UNWRITABLE = "MODEL_BOUNDARY_UNWRITABLE"


class RunBudget:
    """One controller owns the queue. All its paid games share this admission lock.

    The only durable charges are the existing per-game files. Keep their latest
    totals here, including games whose proxies have closed. A controller restart
    drains a queue and never resumes spending from a fresh budget.
    """

    def __init__(self, cap_micro_usd):
        self.cap = cap_micro_usd
        self.changed = threading.Condition()
        self.games = {}
        self.committed = self.pending = 0
        self.reason = None

    def stop(self, reason):
        self.reason = self.reason or reason
        self.changed.notify_all()

    def record(self, spend):
        values = amounts(spend)
        charged = values["measured"] + values["exposure"]
        held = values["open"]
        prior_charge, prior_hold = self.games.get(spend.run_id, (0, 0))
        self.committed += charged - prior_charge
        self.pending += held - prior_hold
        self.games[spend.run_id] = charged, held
        if spend.reservation_exceeded:
            self.stop("MODEL_RESERVATION_EXCEEDED")
        elif self.committed >= self.cap:
            self.stop("MODEL_RUN_CAP")
        elif held < prior_hold:
            self.changed.notify_all()

    def admit(self, book, reservation):
        # Wait for peers to settle without holding the lock over provider I/O.
        ready = self.changed.wait_for(
            lambda: book.closed or self.reason or self.committed + reservation > self.cap
            or self.committed + self.pending + reservation <= self.cap,
            timeout=PROVIDER_TIMEOUT_SECONDS)
        if book.closed:
            raise SpendRefused("MODEL_RUN_CLOSED")
        if not ready or self.committed + reservation > self.cap:
            self.stop("MODEL_RUN_CAP")
        if self.reason:
            raise SpendRefused(self.reason)


class SpendBook:
    """One run's spend file, held by its proxy. Every change is written before the call that
    made it returns; once the book is final, a change is dropped and nothing is written.

    A seeded run's book marks the boundary in the file, durably, before the first call of
    any kind goes upstream. A mark that can't be written closes admission for good, so
    nothing is forwarded, and the book keeps that it failed in memory, where the final
    snapshot still finds it if no later write lands."""

    def __init__(self, path, run_id, model, cap_micro_usd, seeded=False, *, budget=None):
        self.path = Path(path)
        self.seeded = seeded
        self.boundary_unwritable = False
        self.budget = budget
        if budget is not None and budget.cap != cap_micro_usd:
            raise ValueError("MODEL_SPEND_MISMATCH")
        self._lock = budget.changed if budget else threading.Lock()
        with self._lock:
            self._load(run_id, model, cap_micro_usd)

    def _load(self, run_id, model, cap_micro_usd):
        found = read_spend(self.path)
        if found is None:
            self.spend = Spend(run_id=run_id, model=model, cap_micro_usd=cap_micro_usd)
            self._write()
        elif (found.run_id, found.model, found.cap_micro_usd) != (run_id, model, cap_micro_usd):
            raise ValueError("MODEL_SPEND_MISMATCH")
        else:
            self.spend = found
            self._expose_open()
            if self.budget:
                self.budget.record(found)
        # Admission: closed for good by the teardown's fence, or by a final file.
        self.closed = self.spend.final

    def gate(self, attempt_id=None):
        """The refusals that hold before anything is counted: a closed book, an overshot
        reservation, and for a paid attempt, an ID already recorded."""
        with self._lock:
            self._gate(attempt_id)

    def _gate(self, attempt_id):
        if self.closed:
            raise SpendRefused("MODEL_RUN_CLOSED")
        if self.spend.reservation_exceeded:
            raise SpendRefused("MODEL_RESERVATION_EXCEEDED")
        if attempt_id is not None and attempt_id in self.spend.attempts:
            raise SpendRefused("MODEL_ATTEMPT_DUPLICATE")

    def admit(self, attempt_id, reservation):
        """Record the attempt with its reservation, if measured spend, exposure, any open
        reservation and this one fit under the cap."""
        with self._lock:
            self._gate(attempt_id)
            if self.budget:
                self.budget.admit(self, reservation)
                self._gate(attempt_id)
            elif sum(amounts(self.spend).values()) + reservation > self.spend.cap_micro_usd:
                raise SpendRefused("MODEL_RUN_CAP")
            self.spend.attempts[attempt_id] = Attempt(state="reserved",
                                                      reserved_micro_usd=reservation)
            self._write()

    def refuse(self, code, check=None, status=None):
        with self._lock:
            if self.spend.final:
                return
            self.spend.refusals[code] = self.spend.refusals.get(code, 0) + 1
            if check is not None:
                self.spend.refusal_checks[check] = self.spend.refusal_checks.get(check, 0) + 1
            status = http_status(status)
            if status is not None:
                self.spend.count_statuses[status] = self.spend.count_statuses.get(status, 0) + 1
            self._write()

    def count_call(self):
        """The handoff of a count call the proxy is about to send upstream. Once admission is
        closed, it is refused and nothing changes."""
        with self._lock:
            if self.closed:
                raise SpendRefused("MODEL_RUN_CLOSED")
            self._cross()
            self.spend.upstream_calls["count"] += 1
            self._write()

    def dispatched(self, attempt_id):
        """The handoff of the paid call the proxy is about to send upstream for this attempt.
        Once admission is closed, it is refused and nothing changes: the fence released the
        attempt."""
        with self._lock:
            if self.closed:
                raise SpendRefused("MODEL_RUN_CLOSED")
            self._cross()
            self.spend.attempts[attempt_id].state = "dispatched"
            self.spend.upstream_calls["paid"] += 1
            self._write()

    def _cross(self):
        """A seeded run's boundary, marked durably before its first upstream call. A write
        that fails, or whose directory sync fails, sends nothing."""
        if not self.seeded or self.spend.boundary:
            return
        self.spend.boundary = True
        try:
            self._write()
        except OSError:
            # Nothing crossed, so the mark comes off; a later write that lands says so.
            self.spend.boundary = False
            self.boundary_unwritable = self.closed = True
            raise SpendRefused(BOUNDARY_UNWRITABLE) from None

    def release(self, attempt_id):
        """Nothing was sent upstream: the attempt costs nothing."""
        self._settle(attempt_id, "released")

    def expose(self, attempt_id, digests=()):
        self._settle(attempt_id, "exposure", digests=digests)

    def measure(self, attempt_id, measured, digests=()):
        self._settle(attempt_id, "measured", measured, digests)

    def _settle(self, attempt_id, state, measured=None, digests=()):
        with self._lock:
            if self.spend.final:
                return
            attempt = self.spend.attempts[attempt_id]
            attempt.state, attempt.measured_micro_usd = state, measured
            if measured is not None and measured > attempt.reserved_micro_usd:
                self.spend.reservation_exceeded = True
            known = set(self.spend.reasoning_digests)
            self.spend.reasoning_digests += [d for d in dict.fromkeys(digests) if d not in known]
            self._write()

    def recorded(self, digest):
        with self._lock:
            return digest in self.spend.reasoning_digests

    def close(self):
        """The fence: admission closes for good, and every attempt still reserved is released,
        in one locked step. A request that comes to its handoff after this is refused as
        closed and never sent."""
        with self._lock:
            self.closed = True
            if self.budget:
                self.budget.changed.notify_all()
            if self.spend.final:
                return
            reserved = [attempt for attempt in self.spend.attempts.values()
                        if attempt.state == "reserved"]
            for attempt in reserved:
                attempt.state = "released"
            if reserved:
                self._write()

    def finalize(self):
        """The final snapshot: any attempt still open becomes exposure, and nothing writes
        the file again."""
        with self._lock:
            self.closed = True
            if self.budget:
                self.budget.changed.notify_all()
            if self.spend.final:
                return
            self._expose_open(write=False)
            self.spend.final = True
            self._write()

    def totals(self):
        with self._lock:
            return totals(self.spend)

    def _expose_open(self, write=True):
        opened = [attempt for attempt in self.spend.attempts.values() if attempt.state in OPEN]
        for attempt in opened:
            attempt.state = "exposure"
        if opened and write and not self.spend.final:
            self._write()

    def _write(self):
        try:
            durable_json(self.path, self.spend.model_dump(mode="json"), private=True)
        except Exception:
            if self.budget:
                self.budget.stop("MODEL_SPEND_UNAVAILABLE")
            raise
        if self.budget:
            self.budget.record(self.spend)

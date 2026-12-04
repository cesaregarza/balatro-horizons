"""The reorder episode's Negative-joker probe and its owner-only receipt.

Each probe moves the episode's one Negative joker with the public reorder action, then
keeps what only a native run can show about that move: the installed handler's digest,
the lock's digest, the game's own state just before the request, the request itself, the
reply to it, and the order the game shows after it. The reply is kept the moment the call
returns or raises, before the session settles, so no later failure can hide it. The
receipt is written before the request is sent and again at each step after it.

Engine text is kept as it is only when it is on one of the lists below. Any other value
is kept as its sha256 and length, since it may carry a path or other private text.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from balatro_horizons.evidence.collect.action_rows import require
from balatro_horizons.game.contract import (
    ERROR_NAMES,
    HARNESS_FAULT_CODES,
    INFRASTRUCTURE_CODES,
    NOT_ALLOWED_CODES,
    PUBLIC_NATIVE_FALLBACKS,
    NativeFailure,
    NativeRejected,
)
from balatro_horizons.game.state.cards import cards
from balatro_horizons.game.windows_context import SESSION_ERROR_CODES
from balatro_horizons.observations.projection import canonical_json
from balatro_horizons.storage.journal import digest

if TYPE_CHECKING:
    from collections.abc import Callable

    from balatro_horizons.evidence.collect.acceptance import Audit

# The handler as installed under the runtime, where scripts/bootstrap_native.py patches it.
HANDLER = Path("Mods/balatrobot/src/lua/endpoints/rearrange.lua")
# The reorder_inventory fixture's one Negative joker, by the game's card key.
NEGATIVE_JOKER = "j_green_joker"
# The fixture's six owned jokers: the Negative one adds the sixth slot.
JOKERS = 6
# The fixture's six jokers by card key. Any other key is kept only as its digest.
JOKER_KEYS = frozenset(
    {"j_dusk", "j_green_joker", "j_half", "j_supernova", "j_order", "j_abstract"}
)
RECEIPT_MODE = 0o600

# Codes kept as they are: the contract's, its code-less fallbacks, and those either bridge's
# rpc raises itself. Any other code is a digest, such as a bare capital word that the
# classifier takes from an engine message as its code.
CODES = frozenset({
    *NOT_ALLOWED_CODES, *INFRASTRUCTURE_CODES, *HARNESS_FAULT_CODES, *PUBLIC_NATIVE_FALLBACKS,
    "RPC_TRANSPORT_UNKNOWN", "RPC_RESPONSE_INVALID", "RPC_RESPONSE_ID_MISMATCH",
    "NATIVE_RESPONSE_TOO_LARGE", "LINUX_RUNTIME_TOKEN_UNAVAILABLE",
    "WINDOWS_BRIDGE_TIMEOUT", "WINDOWS_BRIDGE_CLOSED", *SESSION_ERROR_CODES,
})
# The Windows bridge's code for a process it could not start carries the errno, which may
# be None. It is kept only when it matches whole.
OS_ERROR_CODE = re.compile(r"WINDOWS_BRIDGE_OS_ERROR_(?:[0-9]+|None)")
# Names kept as they are: the contract's three, and the pinned server's four error names.
NAMES = frozenset({
    *ERROR_NAMES.values(), "INTERNAL_ERROR", "BAD_REQUEST", "INVALID_STATE", "NOT_ALLOWED",
})
# Messages kept as they are, matched whole: each form that the pinned dispatcher, its
# validator and the handler send in reply to a rearrange request with jokers, with only
# numbers or state names filled in. The dispatcher's internal error carries the Lua error's
# text, which may hold a path, so it matches no form.
MESSAGES = tuple(re.compile(form) for form in (
    r"Must provide exactly one of: hand, jokers, or consumables",
    r"Can only rearrange one type at a time",
    r"No jokers available to rearrange",
    r"Must provide exactly [0-9]+ indices for jokers",
    r"Index out of range for jokers: -?[0-9]+",
    r"Duplicate index in jokers: -?[0-9]+",
    r"Method 'rearrange' requires one of these states: [A-Z_]+(?:, [A-Z_]+)*",
    r"Arguments must be a table",
    r"Field 'jokers' must be an array",
    r"Field 'jokers' array item at index [0-9]+ must be of type integer",
    r"Validation failed",
    r"Unknown method: rearrange",
))
# The request ledger's status words, as the project's dispatcher keeps them.
STATUSES = frozenset({"pending", "committed", "rejected", "unknown"})


class ReorderProbe:
    """The probes of one episode, and their receipt beside the episode's reorder report."""

    def __init__(self, audit: Audit, folder: Path):
        self.audit = audit
        self.path = folder / f"native-reorder-probe-{audit.eid}.json"
        runtime = Path(audit.config.environment.runtime)
        self.receipt: dict[str, Any] = {
            "handler_sha256": _handler_sha256(runtime / HANDLER),
            "environment_hash": digest(audit.game.lock),
            "probes": [],
        }

    def move_negative_joker(self, engine_state: str, checks: list[str], *, front: bool) -> None:
        """Move the Negative joker to the front, or to the back, in one reorder request.

        The game's own state must be `engine_state` and hold six jokers, one of them the
        Negative joker by key and edition; a failed check stops the move, by name, before its
        request. The probe catches nothing: the reply is kept at the call, and any failure,
        before the request or after its reply, goes on unchanged."""
        audit = self.audit
        raw = audit.game.inspect_raw()
        jokers = cards(raw, "jokers")
        keys = [card.get("key") for card in jokers]
        require(raw.get("state") == engine_state, "REORDER_PROBE_ENGINE_STATE_MISMATCH")
        require(len(jokers) == JOKERS, "REORDER_PROBE_JOKER_COUNT_MISMATCH")
        require(keys.count(NEGATIVE_JOKER) == 1, "REORDER_PROBE_JOKER_MISMATCH")
        moved = keys.index(NEGATIVE_JOKER)
        edition = (jokers[moved].get("modifier") or {}).get("edition")
        require(edition == "NEGATIVE", "REORDER_PROBE_EDITION_MISMATCH")
        others = [position for position in range(len(jokers)) if position != moved]
        positions = [moved, *others] if front else [*others, moved]
        phase = audit.obs.phase
        entry: dict[str, Any] = {
            "phase": phase,
            "engine_state": raw["state"],
            "joker_count": len(jokers),
            "moved_key": keys[moved],
            "moved_edition": edition,
        }
        self.receipt["probes"].append(entry)
        # The public view lists the jokers in the game's order, so these handles are sent as
        # exactly these positions.
        ordered = [audit.obs.state.jokers[position].id for position in positions]
        with audit.game.intercept_rpc_for_calibration(self._recording(entry)):
            audit.take({"type": "reorder", "area": "jokers", "ordered_ids": ordered})
        after = [card.get("key") for card in cards(audit.game.inspect_raw(), "jokers")]
        entry["observed"] = {
            "order_before": [_joker(key) for key in keys],
            "order_after": [_joker(key) for key in after],
        }
        self._write()
        expected = [keys[position] for position in positions]
        require(after == expected, "REORDER_PROBE_ORDER_NOT_APPLIED")
        checks.append(phase + ":negative_joker")

    def _recording(self, entry: dict[str, Any]) -> Callable:
        """A wrapper for the bridge's rpc during the probe's own move. It keeps the rearrange
        request in the entry, from an allowlist, and writes the receipt before sending it,
        then again with the reply the moment the call returns or raises, and with the status
        word when the session asks after that request. Every call, the settling inspects
        included, passes through unchanged, and every failure is raised again as it is."""

        def wrap(rpc: Callable) -> Callable:
            def recording(*args: Any, **keywords: Any) -> Any:
                method, params, request_id = _call(*args, **keywords)
                if method == "rearrange":
                    # A copy of the positions alone: the bridge adds its token to the body.
                    entry["request"] = {
                        "method": method,
                        "params": {"jokers": list(params["jokers"])},
                        "request_id": request_id,
                    }
                    self._write()
                    try:
                        result = rpc(*args, **keywords)
                    except BaseException as error:
                        entry["reply"] = _failed_reply(error)
                        self._write()
                        raise
                    entry["reply"] = {"status": "accepted"}
                    self._write()
                    return result
                if method == "bh_request_status" and _asks_after(params, entry):
                    status = rpc(*args, **keywords)
                    # The status word alone: the record's response and intent stay out.
                    word = status.get("status") if isinstance(status, dict) else None
                    entry.update(_kept("request_status", word, STATUSES.__contains__))
                    self._write()
                    return status
                return rpc(*args, **keywords)

            return recording

        return wrap

    def _write(self) -> None:
        """Replace the receipt with a new owner-only file, renamed into place."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, RECEIPT_MODE)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                # The umask can only narrow the mode it was opened with; this sets it exactly.
                os.fchmod(stream.fileno(), RECEIPT_MODE)
                stream.write(canonical_json(self.receipt) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(partial, self.path)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise


def _call(method: str, params: Any = None, request_id: Any = None, **_keywords: Any):
    """An rpc call's method, params and request ID, however they were passed."""
    return method, params, request_id


def _handler_sha256(path: Path) -> str:
    """The installed handler's sha256. A missing or empty handler is refused by name, so the
    receipt never holds an empty file's digest."""
    data = path.read_bytes() if path.is_file() else b""
    require(len(data) > 0, "REORDER_PROBE_HANDLER_MISSING")
    return hashlib.sha256(data).hexdigest()


def _asks_after(params: Any, entry: dict[str, Any]) -> bool:
    """Whether a status call asks after this entry's own request."""
    request = entry.get("request")
    return (
        isinstance(params, dict)
        and request is not None
        and params.get("request_id") == request["request_id"]
    )


def _failed_reply(error: BaseException) -> dict[str, Any]:
    """The rearrange call's failure, read as the session reads it. A rejection, and a
    failure with a name, are definite answers. A failure without a name leaves the outcome
    unknown, and the session then asks for the request's status, so no rejection is
    inferred from it. Any other exception keeps only that the outcome is unknown."""
    if isinstance(error, NativeRejected):
        status = "rejected"
    elif isinstance(error, NativeFailure):
        status = "unknown" if error.name is None else "failed"
    else:
        return {"status": "unknown"}
    return {
        "status": status,
        **_kept("code", error.code, _known_code),
        **_kept("name", error.name, NAMES.__contains__),
        **_kept("message", error.raw_message, _known_message),
    }


def _known_code(code: str) -> bool:
    return code in CODES or OS_ERROR_CODE.fullmatch(code) is not None


def _known_message(message: str) -> bool:
    # The project's dispatcher sends its code as the message.
    return _known_code(message) or any(form.fullmatch(message) for form in MESSAGES)


def _joker(key: Any) -> Any:
    """A joker's card key as it is when it is one of the fixture's, else its digest."""
    if key is None or (isinstance(key, str) and key in JOKER_KEYS):
        return key
    return _digest("key", key)


def _kept(field: str, value: Any, known: Callable[[str], bool]) -> dict[str, Any]:
    """The value under its field when it is absent or on its list, else its digest. A value
    that isn't a string is on no list."""
    if value is None or (isinstance(value, str) and known(value)):
        return {field: value}
    return _digest(field, value)


def _digest(field: str, value: Any) -> dict[str, Any]:
    """A value's sha256 and length, over its canonical JSON when it isn't a string."""
    text = value if isinstance(value, str) else canonical_json(value)
    return {
        f"{field}_sha256": hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
        f"{field}_length": len(text),
    }

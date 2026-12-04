"""The reorder episode's Negative-joker probe and its owner-only receipt.

Each probe moves the episode's one Negative joker with the public reorder action, then
keeps what only a native run can show about that move: the installed handler's digest,
the lock's digest, the game's own state just before the request, the request itself and
the game's answer. The receipt is written before the request is sent and again with the
answer, so a rejection, or a crash mid-request, still leaves the request on disk.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from balatro_horizons.evidence.collect.action_rows import require
from balatro_horizons.game.contract import NativeRejected
from balatro_horizons.game.state.cards import cards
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
# An engine message this long, or one with a path separator, is kept only as its sha256 and
# length, since either may carry a runtime path.
MESSAGE_LIMIT = 200
RECEIPT_MODE = 0o600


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
        request. An engine rejection is recorded, then raised again."""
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
        try:
            with audit.game.intercept_rpc_for_calibration(self._recording(entry)):
                audit.take({"type": "reorder", "area": "jokers", "ordered_ids": ordered})
        except NativeRejected as error:
            entry["result"] = {
                "status": "rejected",
                "code": error.code,
                "name": error.name,
                **_message(error.raw_message),
            }
            self._write()
            raise
        after = [card.get("key") for card in cards(audit.game.inspect_raw(), "jokers")]
        entry["result"] = {"status": "accepted", "order_before": keys, "order_after": after}
        self._write()
        expected = [keys[position] for position in positions]
        require(after == expected, "REORDER_PROBE_ORDER_NOT_APPLIED")
        checks.append(phase + ":negative_joker")

    def _recording(self, entry: dict[str, Any]) -> Callable:
        """A wrapper for the bridge's rpc during the probe's own move. It keeps the rearrange
        request in the entry, from an allowlist, and writes the receipt before sending it.
        Every call, the settling inspects included, passes through unchanged."""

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


def _message(text: str | None) -> dict[str, Any]:
    """The engine's message as it is, or only its sha256 and length when it is long or holds
    a path separator."""
    if text is None or (len(text) < MESSAGE_LIMIT and "/" not in text and "\\" not in text):
        return {"message": text}
    return {
        "message_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "message_length": len(text),
    }

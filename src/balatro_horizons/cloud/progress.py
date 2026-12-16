"""Private, position-scoped progress for a single running benchmark.

The controller chooses the storage location and owns the exact replies. A worker can
request only the next verified move of its position. No upstream path, credential,
game save, seed or raw observation travels with a checkpoint.
"""

import hashlib
import json
import re
import secrets
import time

from balatro_horizons.harness.transport.errors import CLAUDE_CODES, OPENAI_CODES
from balatro_horizons.storage.journal import digest

from .durable import durable_bytes
from .ledger import Replayed

HASH = re.compile("[0-9a-f]{64}")
REQUEST_ID = re.compile("[0-9a-f]{32}")
COUNTS = {"input_tokens", "token_margin", "token_limit", "request_bytes", "byte_limit"}


def require(ok):
    if not ok:
        raise ValueError("PROGRESS_MISMATCH")


def check_receipts(call):
    """Allow only numeric counters, fixed identifiers and sanitized provider errors."""
    require(isinstance(call, dict) and set(call) == {"id", "input", "errors", "request", "response"})
    require(REQUEST_ID.fullmatch(call["id"]))
    measurement = call["input"]
    require(isinstance(measurement, dict)
            and set(measurement) == COUNTS | {"method", "count_payload_hash"}
            and measurement["method"] == "provider_count_v1"
            and HASH.fullmatch(measurement["count_payload_hash"]))
    require(all(type(measurement[k]) is int and measurement[k] >= 0 for k in COUNTS))
    require(isinstance(call["errors"], list))
    for identifier, error in call["errors"]:
        require(REQUEST_ID.fullmatch(identifier) and isinstance(error, dict))
        require(error["usage"] == "unknown" and re.fullmatch("[A-Z0-9_]+", error["code"])
                and error["provider_code"] in OPENAI_CODES | CLAUDE_CODES | {None})
        extra = error.keys() - {"code", "provider_code", "usage"}
        require(not extra or (extra == {"received_bytes", "elapsed_seconds"}
                              and all(type(error[k]) in (int, float) for k in extra)))


class Position:
    """One live queue owns the hashes. An interrupted controller cannot authorize a replay."""

    def __init__(self, folder):
        self.folder = folder
        self.salt = secrets.token_hex(32)
        self.contract = self.frontier = None
        self.hashes = []
        self.cost = self.held = self.seconds = 0

    def append(self, frame):
        # Preserve response key order for the provider's within-decision conversation.
        data = json.dumps(frame, separators=(",", ":"), allow_nan=False).encode()
        path = self.folder / f"{len(self.hashes)}.json"
        require(not path.exists())
        durable_bytes(path, data, private=True)
        self.hashes.append(hashlib.sha256(data).hexdigest())
        self.frontier = None

    def read(self, index):
        data = (self.folder / f"{index}.json").read_bytes()
        require(hashlib.sha256(data).hexdigest() == self.hashes[index])
        return json.loads(data)


class Session:
    """A fresh cursor per assignment. The old proxy is fenced before the next claim."""

    def __init__(self, position):
        self.position = position
        self.cursor = 0
        self.active = self.live = False
        self.pending = []
        self.replayed = None
        self.started = None

    @property
    def replaying(self):
        return not self.live and (self.active or bool(self.position.hashes))

    def exchange(self, message, book):
        if not self.active:
            return self.begin(message)
        require(type(message.get("decision")) is int and message["decision"] == self.cursor)
        if self.live:
            return self.save(message, book)
        return self.observe(message)

    def begin(self, message):
        contract = message["contract"]
        require(set(message) == {"contract"} and HASH.fullmatch(contract))
        pos = self.position
        if pos.contract is None:
            pos.contract = contract
        require(pos.contract == contract)
        self.active = True
        if pos.hashes:
            self.replayed = Replayed(actions=len(pos.hashes), measured=pos.cost,
                                     held=pos.held, seconds=pos.seconds)
        return {"salt": pos.salt, "steps": len(pos.hashes)}

    def observe(self, message):
        state = message["state"]
        require(set(message) == {"decision", "state"} and HASH.fullmatch(state))
        pos = self.position
        if self.cursor < len(pos.hashes):
            frame = pos.read(self.cursor)
            require(frame["state"] == state and frame["contract"] == pos.contract)
            self.cursor += 1
            return {"move": frame}
        # Also bind an observation whose model call was still in flight at worker loss.
        require(not (pos.folder / f"{self.cursor}.json").exists())
        require(pos.frontier is None or pos.frontier == state)
        pos.frontier = state
        self.live = True
        if self.started is None:
            self.started = time.monotonic()
        return {"move": None}

    def measured(self, body, response):
        if self.live:
            self.pending.append((digest(body), response))

    def save(self, message, book):
        pos = self.position
        require(set(message) == {"decision", "request_id", "action", "calls"}
                and REQUEST_ID.fullmatch(message["request_id"]) and HASH.fullmatch(message["action"])
                and isinstance(message["calls"], list) and message["calls"]
                and len(message["calls"]) == len(self.pending))
        for call, (request, reply) in zip(message["calls"], self.pending, strict=True):
            check_receipts(call)
            require(call["request"] == request and call["response"] == digest(reply))
            call["response"] = reply
        frame = dict(message, state=pos.frontier, contract=pos.contract)
        totals = book.totals()
        pos.append(frame)
        # The book is cumulative over this assignment. Count previous assignments once.
        pos.cost = round(totals.measured_usd * 1e6) + (self.replayed.measured if self.replayed else 0)
        pos.held = round(totals.exposure_usd * 1e6) + (self.replayed.held if self.replayed else 0)
        pos.seconds = time.monotonic() - self.started + (self.replayed.seconds if self.replayed else 0)
        self.cursor += 1
        self.pending.clear()
        self.live = False
        return {"saved": self.cursor}

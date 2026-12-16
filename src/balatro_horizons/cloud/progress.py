"""Private, position-scoped progress for a single running benchmark.

The controller chooses the storage location and owns the exact replies. A worker can
request only the next verified move of its position. No upstream path, credential,
game save, seed or raw observation travels with a checkpoint.
"""

import hashlib
import json
import re
import secrets
import tempfile
import time

from balatro_horizons.harness.transport.errors import CLAUDE_CODES, OPENAI_CODES
from balatro_horizons.storage.journal import digest

from .durable import ensure_directory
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
    """One live queue owns the proofs and the file. Both die with the controller."""

    def __init__(self, folder):
        self.folder = folder
        self.salt = secrets.token_hex(32)
        self.contract = self.frontier = None
        self.frames = []
        self.stream = None
        self.cost = self.held = self.seconds = 0

    def append(self, frame):
        # Preserve response key order for the provider's within-decision conversation.
        data = json.dumps(frame, separators=(",", ":"), allow_nan=False).encode()
        if self.stream is None:
            ensure_directory(self.folder)
            # A single unnamed file keeps large replies out of RAM. A controller
            # crash closes its last descriptor, even if no cleanup code runs.
            self.stream = tempfile.TemporaryFile(dir=self.folder)
        start = self.stream.seek(0, 2)
        require(self.stream.write(data) == len(data))
        self.stream.flush()
        self.frames.append((start, len(data), hashlib.sha256(data).digest()))
        self.frontier = None

    def read(self, index):
        start, size, expected = self.frames[index]
        self.stream.seek(start)
        data = self.stream.read(size)
        require(hashlib.sha256(data).digest() == expected)
        return json.loads(data)

    def close(self):
        if self.stream is not None:
            self.stream.close()


class Session:
    """A fresh cursor per assignment. The old proxy is fenced before the next claim."""

    def __init__(self, position):
        self.position = position
        self.cursor = 0
        self.active = self.live = False
        self.pending = {}
        self.replayed = None
        self.started = self.restoring_since = None

    @property
    def replay_failed(self):
        """Only checked at link close. The worker never reached a verified live turn."""
        return self.restoring_since is not None and self.started is None

    @property
    def replaying(self):
        return not self.live and (self.active or self.position.contract is not None)

    def exchange(self, message, book):
        if not self.active:
            return self.begin(message)
        require(type(message.get("decision")) is int and message["decision"] == self.cursor)
        if self.live:
            return self.save(message, book)
        return self.observe(message)

    def begin(self, message):
        pos = self.position
        if pos.contract is not None and self.restoring_since is None:
            # Count even a refusal of the contract, before the very first move.
            self.restoring_since = time.monotonic()
        contract = message["contract"]
        require(set(message) == {"contract"} and HASH.fullmatch(contract))
        if pos.contract is None:
            pos.contract = contract
        require(pos.contract == contract)
        self.active = True
        return {"salt": pos.salt, "steps": len(pos.frames), "frontier": pos.frontier is not None}

    def observe(self, message):
        state = message["state"]
        require(set(message) == {"decision", "state"} and HASH.fullmatch(state))
        pos = self.position
        if self.cursor < len(pos.frames):
            frame = pos.read(self.cursor)
            require(frame["state"] == state and frame["contract"] == pos.contract)
            self.cursor += 1
            return {"move": frame}
        # Also bind an observation whose model call was still in flight at worker loss.
        require(pos.frontier is None or pos.frontier == state)
        pos.frontier = state
        self.live = True
        if self.started is None:
            self.started = time.monotonic()
            if pos.frames:
                self.replayed = Replayed(actions=len(pos.frames), measured=pos.cost,
                                         held=pos.held, seconds=pos.seconds,
                                         replay_seconds=self.started - self.restoring_since)
        return {"move": None}

    def received(self, attempt, body, response):
        if self.live:
            self.pending[attempt] = digest(body), response

    def match_calls(self, calls):
        """Account for every completed send, including a reply lost on its way back."""
        seen = []
        for call in calls:
            check_receipts(call)
            for failed, _ in call["errors"]:
                if failed in self.pending:
                    require(self.pending[failed][0] == call["request"])
                    seen.append(failed)
            request, reply = self.pending[call["id"]]
            require(call["request"] == request and call["response"] == digest(reply))
            seen.append(call["id"])
            call["response"] = reply
        # Missing, duplicated, reordered or unrelated attempts invalidate the frame.
        require(seen == list(self.pending))

    def save(self, message, book):
        pos = self.position
        require(set(message) == {"decision", "request_id", "action", "calls"}
                and REQUEST_ID.fullmatch(message["request_id"]) and HASH.fullmatch(message["action"])
                and isinstance(message["calls"], list) and message["calls"])
        self.match_calls(message["calls"])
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

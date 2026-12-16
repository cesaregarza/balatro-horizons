"""Resume a cloud position through the ordinary checked observation and decision loop.

Each replacement runs its own certified engine. Only the model transport is replaced
during replay. Reconstruct helpers, notes, valid actions and history with the frozen
policy, checking what the agent saw before using an old answer.
"""

import os

import httpx

from balatro_horizons.evidence.provenance import continuation_fingerprint
from balatro_horizons.game.contract import NativeFailure
from balatro_horizons.harness.money import reservation_usd
from balatro_horizons.harness.soul import SoulGame
from balatro_horizons.harness.transport.base import (
    PREFLIGHT_PATH,
    PROGRESS_PATH,
    PROXY_ORIGIN,
    PROXY_SOCKET,
    Transport,
)
from balatro_horizons.observations.projection import HandleIssuer
from balatro_horizons.storage.journal import digest


def require(ok):
    if not ok:
        raise NativeFailure("POSITION_REPLAY_MISMATCH")


def connect(runner):
    policy = runner.policy
    if (not os.getenv(PROXY_SOCKET) or not isinstance(policy, Transport)
            or not policy.endpoint.startswith(PROXY_ORIGIN + "/")
            or not hasattr(runner.game, "restart_engine") or runner.resume
            or runner.history_prefix or runner.game.evidence_kind != "NATIVE"
            or runner.config.environment.platform != "linux"):
        return None
    manifest = runner.store.manifest(runner.eid)
    if (manifest.get("evaluation_eligible") is not True or manifest.get("assistance")
            or manifest.get("parent_episode_id")):
        return None
    session = Progress(policy)
    study = runner.game.policy if isinstance(runner.game, SoulGame) else None
    contract = digest([runner.protocol, runner.game.lock, study, manifest["agent"]])
    welcome = session.exchange(contract=contract)
    if not welcome:  # A seeded job outside a shared, single-agent pool.
        return None
    policy.preflight_endpoint = PROXY_ORIGIN + PREFLIGHT_PATH
    runner.issuer = HandleIssuer(bytes.fromhex(welcome["salt"]))
    session.steps = welcome["steps"]
    # A call in flight may already have checked the observation after the last move.
    session.checked = session.steps + int(welcome["frontier"])
    if session.steps:
        runner.store.private_json(runner.eid, "replay-start.json",
                                  {"moves": session.steps, "contract": contract})
    return session


class Progress:
    def __init__(self, policy):
        self.policy = policy
        self.steps = 0
        self.move = None
        self.calls = []
        self.errors = []
        self.measurement = None

    def exchange(self, **message):
        # The transport's local Unix socket carries the per-game token only.
        try:
            reply = self.policy.client.post(
                PROXY_ORIGIN + PROGRESS_PATH, json=message,
                headers=self.policy.headers(os.environ[self.policy.key_name]),
            )
            if reply.status_code == 200:
                return reply.json()
        except (httpx.HTTPError, ValueError):
            pass
        raise NativeFailure("POSITION_CHECKPOINT_UNAVAILABLE")

    def observe(self, runner, decision, raw, terminal):
        state = digest([runner.observation.public_state_hash, continuation_fingerprint(raw),
                        runner.issuer.snapshot(), terminal])
        self.move = self.exchange(decision=decision, state=state)["move"]
        require((self.move is not None) == (decision < self.steps))
        if self.move is not None:
            require(not terminal and self.move["state"] == state)
        elif decision == self.steps and self.steps:
            runner.store.private_json(runner.eid, "replay-complete.json",
                                      {"moves": decision, "calls": runner.calls, "state": state})

    def record(self, kind, payload, request_id):
        """The proxy already has the paid replies. Send only hashes and local receipts."""
        if self.move is not None:
            return
        if kind == "provider_input_check":
            self.measurement = payload
        elif kind == "provider_request":
            self.request = digest(payload["body"])
        elif kind == "provider_error":
            self.errors.append([request_id, payload])
        elif kind == "provider_response":
            self.calls.append({"request": self.request, "response": digest(payload["body"]),
                               "input": self.measurement, "errors": self.errors, "id": request_id})
            self.measurement, self.errors = None, []

    def intent(self, runner, intent):
        action = digest([intent["payload"], runner.notebook.snapshot(), runner.calls])
        if self.move is not None:
            require(not self.move["calls"] and self.move["action"] == action)
        else:
            saved = self.exchange(decision=intent["observation_id"], action=action,
                                  calls=self.calls, request_id=intent["request_id"])
            require(saved["saved"] == runner.committed + 1)
            self.calls = []

    def answer(self, runner, body):
        """Recreate the public evidence without making a count, reservation or paid call."""
        require(self.move["calls"])
        call = self.move["calls"].pop(0)
        require(digest(body) == call["request"])
        decision = runner.observation.observation_id
        if call["input"] is not None:
            runner.log("provider_input_check", call["input"], observation_id=decision)
        reserve = reservation_usd(self.policy.model, runner.limits)
        for attempt, (request, error) in enumerate(call["errors"] + [[call["id"], None]], 1):
            runner._check_provider_budget()
            runner.calls += 1
            receipt = {"reserved_usd": reserve, "attempt": attempt}
            details = dict(actor="agent", request_id=request, observation_id=decision)
            runner.log("provider_reservation", receipt, **details)
            runner.log("provider_request", dict(receipt, body=body), **details)
            if error:
                runner.prior_cost += reserve
                runner.log("provider_error", error, request_id=request)
        response = call["response"]
        require(self.policy.usage_known(response))
        cost = self.policy.usage_cost(response, reserve)
        runner.prior_cost += cost
        runner.log("provider_response", {"body": response, "cost_usd": cost},
                   actor="agent", request_id=call["id"])
        self.policy.remember_response(response)
        return self.policy.parse(response)

"""Collect named evaluator fixtures through the public action adapter."""

from __future__ import annotations

import contextlib
import errno
import json
import uuid
from typing import Any, get_args

from pydantic import ValidationError

from balatro_horizons.actions.validation import InvalidAction, validate_action
from balatro_horizons.config import ROOT
from balatro_horizons.contracts import Action, ActionEnvelope, RemainingBudget
from balatro_horizons.evidence.collect.action_rows import buy_offer, require
from balatro_horizons.evidence.collect.action_table import (
    fixture,
    run_action_table,
    run_shop_table,
    win_rows,
)
from balatro_horizons.evidence.collect.reorder_probe import (
    CODES,
    NAMES,
    RECEIPT_WRITE_FAILED,
    ReorderProbe,
)
from balatro_horizons.evidence.provenance import (
    continuation_fingerprint,
    implementation_fingerprint,
)
from balatro_horizons.game.contract import (
    RPC_METHODS,
    EvaluatorSession,
    NativeFailure,
    NativeRejected,
)
from balatro_horizons.game.session import NativeGame
from balatro_horizons.game.state.legal import PACK_PHASES
from balatro_horizons.observations.projection import HandleIssuer, project_public
from balatro_horizons.storage.journal import Store, atomic_json, digest

# The failure record holds closed values only. A field is None when there is nothing to
# record, its value when that is on the field's list, and UNLISTED otherwise. Every list
# is a fixed set, matched whole.
FAILURE_RECORD = "failure.json"
UNLISTED = "UNLISTED"
STAGES = frozenset({
    "start", "validate", "intent", "native_action", "commit", "observe", "fixture_event",
    "native_fixture", "checkpoint", "expected", "terminal",
})
# The pinned game server's documented states, and the pack phases the legality rules know.
PHASES = frozenset({
    "MENU", "BLIND_SELECT", "SELECTING_HAND", "ROUND_EVAL", "SHOP", "GAME_OVER", *PACK_PHASES,
})
# The 14 public action types, and the cases of the game's fixture endpoint.
ACTIONS = frozenset({
    *(get_args(model.model_fields["type"].annotation)[0] for model in get_args(Action)),
    "easy_blind", "reorder_inventory", "shop", "another_pack", "credit", "invalid_consumables",
    "mask_jokers", "shuffle_masked_jokers", "win_setup",
})
# Checked in order, so an exception of two of these kinds is named for the first.
FAILURE_CLASSES = (
    NativeRejected, NativeFailure, InvalidAction, AssertionError, ValidationError, OSError,
)
FAILURE_CODES = frozenset({
    # The contract's codes and fallbacks, those the bridges' rpc raises, the Windows
    # session's, and the reorder probe's receipt failure.
    *CODES, RECEIPT_WRITE_FAILED,
    # The native session, the bridges' launch and checkpoint paths, the environment checks.
    "CHECKPOINT_ENVIRONMENT_MISMATCH", "CHECKPOINT_HASH_MISMATCH", "ENVIRONMENT_FILE_MISMATCH",
    "ENVIRONMENT_PLATFORM_MISMATCH", "EVALUATOR_ONLY", "FROZEN_PROFILE_MISMATCH",
    "INVALID_BORROWED_NATIVE_BRIDGE", "LINUX_BRIDGE_REQUIRES_ROOT", "LINUX_BRIDGE_TIMEOUT",
    "LINUX_CHECKPOINT_UNSAFE", "LINUX_ENVIRONMENT_FILE_UNSAFE", "LINUX_GAME_START_FAILED",
    "LINUX_GAME_STOP_UNCONFIRMED", "LINUX_LOCK_BUNDLE_INVALID", "LINUX_LOCK_EXISTS",
    "LINUX_LOCK_RUNTIME_INCOMPLETE", "LINUX_MACHINE_VARIABLE_MISSING", "LINUX_RUN_USER_MISSING",
    "LOADED_ENVIRONMENT_MISMATCH", "MOD_ENVIRONMENT_MISMATCH", "NATIVE_GAME_ALREADY_ACTIVE",
    "NATIVE_GAME_CLOSED", "NATIVE_PROCESS_IDENTITY_MISMATCH", "NATIVE_RUNTIME_NOT_INSTALLED",
    "NATIVE_SESSION_ENVIRONMENT_CHANGED", "NATIVE_SESSION_NOT_NEW", "NATIVE_SESSION_REQUIRED",
    "NATIVE_SESSION_UNAVAILABLE", "NATIVE_SETTLING_TIMEOUT", "NATIVE_STARTUP_HANDSHAKE_TIMEOUT",
    "RUNTIME_CALIBRATION_POLICY_MISMATCH", "RUNTIME_GAME_SPEED_MISMATCH",
    "RUNTIME_POLICY_MISMATCH", "SAVE_ISOLATION_FAILED", "STALE_NATIVE_OBJECT", "UNKNOWN_ACTION",
    "UNKNOWN_PUBLIC_HANDLE", "WINDOWS_BRIDGE_FAILED", "WINDOWS_BRIDGE_RESPONSE_INVALID",
    # The action validator.
    "ACQUISITION_NOT_AVAILABLE", "ACTION_NOT_AVAILABLE", "DECISION_NOTE_TOO_LARGE",
    "FORCED_CARD_REQUIRED", "INVALID_ACQUISITION_MODE", "INVALID_CARD_COUNT",
    "INVALID_CARD_SELECTION", "INVALID_PERMUTATION", "INVALID_TARGET_COUNT", "INVALID_TARGETS",
    "MEMORY_TOO_LARGE", "PACK_CHOICE_NOT_AVAILABLE", "REORDER_AREA_NOT_AVAILABLE",
    "SELL_NOT_AVAILABLE", "STALE_OBSERVATION", "UNAFFORDABLE", "UNKNOWN_BLIND", "UNKNOWN_OFFER",
    "USE_NOT_AVAILABLE", "VISIBLE_RESOURCE_INCONSISTENCY",
    # The store.
    "EPISODE_TERMINATED", "INVALID_IDENTIFIER", "INVALID_PRIVATE_NAME",
    "JOURNAL_INTEGRITY_FAILURE", "TORN_JOURNAL", "UNKNOWN_EPISODE",
    # The audited fixtures' own checks.
    "CASH_OUT_DID_NOT_RETURN_TO_SHOP", "CONSUMABLE_PURCHASE_NOT_VISIBLE",
    "CONSUMABLE_REORDER_NOT_REVERSED", "CREDIT_FIXTURE_MISMATCH", "DISCARD_COUNT_NOT_DECREMENTED",
    "EASY_BLIND_TARGET_MISMATCH", "HAND_REORDER_NOT_REVERSED", "JOKER_PURCHASE_NOT_VISIBLE",
    "JOKER_REORDER_NOT_REVERSED", "PACK_CHOICE_COUNT_NOT_DECREMENTED",
    "PACK_PURCHASE_DID_NOT_OPEN_TWO_CHOICES", "PACK_SELECTION_DID_NOT_RETURN_TO_SHOP",
    "PLAY_HAND_DID_NOT_ENTER_ROUND_EVAL", "REORDER_PROBE_EDITION_MISMATCH",
    "REORDER_PROBE_ENGINE_STATE_MISMATCH", "REORDER_PROBE_HANDLER_MISSING",
    "REORDER_PROBE_JOKER_COUNT_MISMATCH", "REORDER_PROBE_JOKER_MISMATCH",
    "REORDER_PROBE_ORDER_NOT_APPLIED", "REROLL_DID_NOT_PRESERVE_NEGATIVE_MONEY",
    "SHOP_INVENTORY_MISMATCH", "SKIP_BLIND_DID_NOT_ADVANCE", "SKIP_PACK_DID_NOT_ADVANCE",
    "SKIP_PACK_DID_NOT_RETURN_TO_SHOP", "WIN_FIXTURE_DID_NOT_WIN",
    # An OSError's errno, by its name.
    *errno.errorcode.values(),
})


def _listed(value: Any, allowed: frozenset[str]) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in allowed else UNLISTED


def _code(error: BaseException) -> Any:
    """The exception's own code, else its first argument. That argument may be any text, so
    only a code list ever lets it into the record."""
    if isinstance(error, (NativeFailure, NativeRejected, InvalidAction)):
        return error.code
    if isinstance(error, OSError) and error.errno is not None:
        return errno.errorcode.get(error.errno, UNLISTED)
    return error.args[0] if error.args else None


def _context_code(context: BaseException | None) -> str | None:
    return None if context is None else _listed(_code(context), FAILURE_CODES) or UNLISTED


def _native_game(environment: Any, seed: str) -> EvaluatorSession:
    return NativeGame(environment, seed, calibration=True)


class Audit:
    """Small evaluator-owned journal around one calibration session."""

    def __init__(self, config: Any, case: str, *, game_factory=None):
        self.config, self.case = config, case
        self.store = Store(ROOT / "data")
        panel_path = ROOT / "private/calibration-seeds.json"
        panel = json.loads(panel_path.read_text()) if panel_path.exists() else {}
        self.seed = panel.get(case) or uuid.uuid4().hex[:8].upper()
        self.eid = self.store.create(
            {
                "evidence_kind": "NATIVE",
                "agent": "evaluator_fixture",
                "config": config.public(),
                "evaluation_eligible": False,
                "fixture": case,
            },
            {"seed": self.seed, "config": config.model_dump()},
        )
        factory = game_factory or _native_game
        self.game_factory = factory
        self.game: EvaluatorSession | None = None
        self.obs = None
        # The failure record reads these: the operation under way, and the action type or
        # fixture case it is for.
        self.stage, self.action = "start", None
        self.finished = False
        self.result = None
        self.issuer = HandleIssuer()
        self.decision = 0
        self.actions: list[str] = []
        self.checkpoints: dict[str, int] = {}
        try:
            self.game = factory(config.environment, self.seed)
            self.observe()
            self.capture()
        except BaseException as error:
            # A start writes no terminal. The record and the close are each tried on their
            # own, and neither may replace the exception.
            self.finished = True
            self._record_failure(error)
            if self.game is not None:
                with contextlib.suppress(Exception):
                    self.game.close()
            raise
        print(json.dumps({"fixture": case, "episode_id": self.eid}), flush=True)

    def observe(self):
        self.stage = "observe"
        self.game.wait_ready()
        private_state = self.game.observe_private()
        self.private_state = private_state
        self.obs = project_public(
            private_state,
            episode_id=self.eid,
            observation_id=self.decision,
            issuer=self.issuer,
            memory="",
            remaining_budget=RemainingBudget(game_actions=1500, provider_calls=2000),
        )
        self.store.private_json(self.eid, f"raw-{self.decision}.json", private_state)
        self.store.append(
            self.eid, "observation", self.obs.model_dump(mode="json"), observation_id=self.decision
        )
        return self.obs

    def take(self, action: dict) -> str:
        self.stage, self.action = "validate", action.get("type")
        envelope = ActionEnvelope.model_validate(
            {"observation_id": self.decision, "action": action}
        )
        validate_action(envelope, self.obs)
        request_id = uuid.uuid4().hex
        payload = envelope.model_dump(mode="json")
        self.stage = "intent"
        self.store.append(
            self.eid,
            "action_intent",
            payload,
            actor="evaluator_fixture",
            observation_id=self.decision,
            request_id=request_id,
        )
        self.stage = "native_action"
        self.game.apply_public_action(envelope.action, self.issuer, request_id)
        self.stage = "commit"
        self.store.append(
            self.eid,
            "action_commit",
            payload,
            actor="evaluator_fixture",
            observation_id=self.decision,
            request_id=request_id,
        )
        self.actions.append(action["type"])
        self.decision += 1
        self.observe()
        print(
            json.dumps(
                {"action": action["type"], "phase": self.obs.phase, "decision": self.decision}
            ),
            flush=True,
        )
        self.stage = "expected"
        return request_id

    def fixture(self, case: str) -> None:
        self.stage, self.action = "fixture_event", case
        self.store.append(self.eid, "evaluator_fixture", {"case": case}, actor="evaluator_fixture")
        self.stage = "native_fixture"
        self.game.fixture(case)
        self.decision += 1
        self.observe()
        self.stage = "expected"

    def capture(self) -> None:
        self.stage = "checkpoint"
        checkpoint = {
            "implementation_hash": implementation_fingerprint(),
            "continuation_hash": continuation_fingerprint(self.private_state),
            "game": self.game.checkpoint(),
            "issuer": self.issuer.snapshot(),
            "observation": self.obs.model_dump(mode="json"),
            "memory": "",
            "committed": len(self.actions),
            "calls": 0,
            "cost": 0,
            "recent": [],
            "public_prefix_hash": self.store.events(self.eid)[-1]["hash"],
        }
        self.store.private_json(self.eid, f"checkpoint-{self.decision}.json", checkpoint)
        self.checkpoints[self.obs.phase] = self.decision
        self.stage = "expected"

    def finish(self, reason: str = "NATIVE_FIXTURE_COMPLETE", error: BaseException | None = None):
        """End the episode. Given the exception a failed case is about to re-raise, write the
        failure record first, and try the record, the terminal and the close each on its own:
        none of them may replace that exception, so no terminal is promised. A terminal that
        fails on a passing case is recorded the same way and re-raised as it is. A call once
        the episode has ended changes nothing."""
        if self.finished:
            return self.result
        self.finished = True
        if error is not None:
            self._record_failure(error)
            with contextlib.suppress(Exception):
                self._terminal(reason)
            with contextlib.suppress(Exception):
                self.game.close()
            return self.result
        try:
            self._terminal(reason)
        except BaseException as failure:
            # The store may have taken the terminal before its later work failed, so it is
            # never tried again. The close is tried on its own.
            self._record_failure(failure)
            with contextlib.suppress(Exception):
                self.game.close()
            raise
        self.game.close()
        return self.result

    def _terminal(self, reason: str) -> None:
        # The terminal ends the case, so no action is under way.
        self.stage, self.action = "terminal", None
        outcome = self.game.terminal_status() or "OPERATOR_ABORT"
        self.store.finish(
            self.eid,
            {
                "episode_id": self.eid,
                "evidence_kind": "NATIVE",
                "outcome": outcome,
                "reason": reason,
                "committed_actions": len(self.actions),
                "provider_calls": 0,
                "cost_usd": 0,
            },
        )
        self.result = {
            "episode_id": self.eid,
            "actions": self.actions,
            "checkpoints": self.checkpoints,
            "outcome": outcome,
        }

    def _record_failure(self, error: BaseException) -> None:
        """Write the owner-only failure record. A failure here is dropped, since the caller
        re-raises `error` unchanged, and no message, path or other text is ever read into
        the record: each field comes from a fixed list."""
        with contextlib.suppress(Exception):
            observation, context = self.obs, error.__context__
            inner = None if context is None else context.__context__
            native = isinstance(error, (NativeFailure, NativeRejected))
            record = {
                "schema_version": "1.0",
                "case": self.case,
                "episode_id": self.eid,
                "observation_id": None if observation is None else observation.observation_id,
                "phase": None if observation is None else _listed(observation.phase, PHASES),
                "action": _listed(self.action, ACTIONS),
                "stage": _listed(self.stage, STAGES),
                "failure_class": next(
                    (kind.__name__ for kind in FAILURE_CLASSES if isinstance(error, kind)),
                    "Other",
                ),
                "failure_code": _listed(_code(error), FAILURE_CODES),
                "upstream_name": _listed(error.name, NAMES) if native else None,
                # The request whose failure this is, when a bridge's rpc raised it. With
                # the two contexts below, it tells a lost reply from the status check or
                # the readiness poll that followed it.
                "rpc_method": _listed(error.method, RPC_METHODS) if native else None,
                # The immediate context and that context's own, each UNLISTED when it
                # carries no listed code. They narrow a failure, such as a status check
                # after a lost reply, but never name its cause.
                "context_code": _context_code(context),
                "inner_context_code": _context_code(inner),
            }
            self.store.private_json(self.eid, FAILURE_RECORD, record)
            (self.store.episode_path(self.eid, private=True) / FAILURE_RECORD).chmod(0o600)


def exercise_shop(config: Any, *, game_factory=None):
    """Run the complete action/expected-state table for shop coverage."""
    audit = Audit(config, "native_action_coverage", game_factory=game_factory)
    try:
        run_shop_table(audit)
        return audit.finish()
    except Exception as error:
        audit.finish("NATIVE_FIXTURE_FAILED", error)
        raise


def exercise_win(config: Any, *, game_factory=None):
    audit = Audit(config, "native_win_detection", game_factory=game_factory)
    try:
        fixture(audit, "win_setup")
        assert audit.game.terminal_status() is None
        run_action_table(audit, win_rows()[:1])
        fixture(audit, "easy_blind")
        run_action_table(audit, win_rows()[1:])
        return audit.finish()
    except Exception as error:
        audit.finish("NATIVE_FIXTURE_FAILED", error)
        raise


def _reorder_action(audit: Audit, area: str) -> tuple[dict, list[int], dict, dict]:
    cards = getattr(audit.obs.state, area)
    indices = list(range(len(cards)))
    indices[-2], indices[-1] = indices[-1], indices[-2]
    action = {"type": "reorder", "area": area, "ordered_ids": [cards[i].id for i in indices]}
    return action, indices, audit.obs.state.resources.model_dump(), audit.obs.state.progress.model_dump()


def _reorder_one(audit: Audit, area: str, checks: list[str], *, duplicate: bool = False) -> None:
    phase = audit.obs.phase
    action, indices, resources, progress = _reorder_action(audit, area)
    request_id = audit.take(action)
    assert audit.obs.phase == phase
    assert [card.id for card in getattr(audit.obs.state, area)] == action["ordered_ids"]
    assert audit.obs.state.resources.model_dump() == resources
    assert audit.obs.state.progress.model_dump() == progress
    checks.append(phase + ":" + area)
    if duplicate:
        expected = continuation_fingerprint(audit.private_state)
        audit.game.replay_request("rearrange", {area: indices}, request_id)
        audit.game.wait_ready()
        assert continuation_fingerprint(audit.game.observe_private()) == expected
        checks.append("duplicate_request_unchanged")


def exercise_reorder(config: Any, *, game_factory=None):
    """Check owned-card reorder boundaries and duplicate request idempotency. Two probes
    also move the Negative joker, at blind selection and with a Buffoon pack open, each
    kept in an owner-only receipt before its request and again with the game's answer."""
    audit = Audit(config, "native_reorder_boundaries", game_factory=game_factory)
    checks: list[str] = []
    report = ROOT / "reports/verification"
    try:
        fixture(audit, "reorder_inventory")
        audit.capture()
        assert audit.obs.phase == "BLIND_SELECT" and len(audit.obs.state.jokers) == 6
        probe = ReorderProbe(audit, report)
        probe.move_negative_joker("BLIND_SELECT", checks, front=True)
        _reorder_one(audit, "jokers", checks, duplicate=True)
        _reorder_one(audit, "consumables", checks)
        select = {
            "type": "select_blind",
            "blind_id": audit.obs.state.revealed_blinds[0].id,
        }
        audit.take(select)
        for area in ("hand", "jokers", "consumables"):
            _reorder_one(audit, area, checks)
        assert 0 <= float(audit.obs.state.resources.money) < 5
        audit.take({"type": "play_hand", "card_ids": [card.id for card in audit.obs.state.hand[:3]]})
        assert audit.obs.phase == "ROUND_EVAL"
        assert not any(row.kind == "interest" for row in audit.obs.state.settlement.rows)
        checks.append("zero_interest_cashout")
        _reorder_one(audit, "jokers", checks)
        _reorder_one(audit, "consumables", checks)
        audit.capture()
        audit.take({"type": "cash_out"})
        _reorder_one(audit, "jokers", checks)
        _reorder_one(audit, "consumables", checks)
        # The shop fixture funds the purchase and offers one pack, a Buffoon pack. It keeps
        # the six jokers.
        fixture(audit, "shop")
        audit.take(buy_offer(audit, "pack"))
        # The first probe left the Negative joker at the front, and each swap since moved
        # only the last two, so this probe moves it to the back.
        probe.move_negative_joker("SMODS_BOOSTER_OPENED", checks, front=False)
        audit.take({"type": "skip_pack"})
        require(audit.obs.phase == "SHOP", "SKIP_PACK_DID_NOT_RETURN_TO_SHOP")
        result = {
            **audit.finish(),
            "status": "passed",
            "checks": checks,
            "implementation_hash": implementation_fingerprint(),
            "environment_hash": digest(audit.game.lock),
        }
        atomic_json(report / f"native-reorder-{audit.eid}.json", result, immutable=True)
        atomic_json(report / "native-reorder.json", result)
        return result
    except Exception as error:
        audit.finish("NATIVE_REORDER_FAILED", error)
        raise


def completed_action_fixture(store: Store, episode_id: str, environment_hash: str) -> dict:
    """Recover a completed action fixture from journals, never terminal output."""
    manifest, summary = store.manifest(episode_id), store.summary(episode_id)
    if (
        manifest.get("fixture") != "native_action_coverage"
        or not summary
        or summary.get("reason") != "NATIVE_FIXTURE_COMPLETE"
    ):
        raise ValueError("ACTION_COLLECTION_NOT_COMPLETE")
    checkpoints = {}
    for path in store.episode_path(episode_id, True).glob("checkpoint-*.json"):
        checkpoint = json.loads(path.read_text())
        if digest(checkpoint["game"]["environment"]) != environment_hash:
            raise ValueError("ACTION_COLLECTION_ENVIRONMENT_CHANGED")
        observation = checkpoint["observation"]
        checkpoints[observation["phase"]] = observation["observation_id"]
    actions = [
        event["payload"]["action"]["type"]
        for event in store.events(episode_id)
        if event["type"] == "action_commit"
    ]
    return {
        "episode_id": episode_id,
        "outcome": summary["outcome"],
        "checkpoints": checkpoints,
        "actions": actions,
    }

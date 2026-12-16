"""Recover a cloud game's engine while the original decision and runner are still live.

The runner keeps its agent, journal, spend, notebook, handles and study check. Only the
native process is replaced. No request with an uncertain outcome is sent back to that
process. The replacement has to reproduce the state *before* the exact recorded move.
"""

from balatro_horizons.contracts import ActionEnvelope, RemainingBudget
from balatro_horizons.game.contract import NativeFailure, NativeRejected
from balatro_horizons.game.replay import restore_seed_prefix
from balatro_horizons.harness.context.freeze import restore_protocol, validate_continuation
from balatro_horizons.harness.launch_pair import ConfigurationStop
from balatro_horizons.harness.seeded import SeededStop
from balatro_horizons.harness.soul import SoulGame, SoulStop
from balatro_horizons.observations.projection import HandleIssuer, project_public
from balatro_horizons.storage.journal import digest


def recover(runner, error, move):
    """Only a lost transport at an already chosen move can enter this path."""
    game = runner.game
    if (error.name is not None or error.code not in {"RPC_TRANSPORT_UNKNOWN", "ACTION_STATUS_UNKNOWN"}
            or runner.resume or runner.history_prefix or not hasattr(game, "restart_engine")
            or game.evidence_kind != "NATIVE" or runner.config.environment.platform != "linux"):
        return False
    runner._check_play_stop()
    runner._record_native_error(error, "recovery")
    try:
        checkpoint, opening, receipt = verified_move(runner, move)
        restore_engine(runner, checkpoint, opening, move)
    except SoulStop as divergence:
        # Every inspected observation in this prefix already passed the check.
        # Retain the discrepancy privately and propagate the original failure.
        runner._soul_reason(divergence)
        return False
    except (KeyError, OSError, TypeError, ValueError, NativeFailure, NativeRejected,
            ConfigurationStop, SeededStop) as failure:
        runner._record_failure(failure)
        return False
    # Keep recovery out of the history the model can query. A receipt is never
    # evidence for another episode or a way to promote a workbench branch.
    runner.store.private_json(runner.eid, f"recovered-{move['observation_id']}.json", receipt)
    return True


def verified_move(runner, move):
    from balatro_horizons.evidence.recovery import recovery_checkpoint

    store, eid, config = runner.store, runner.eid, runner.config
    manifest = store.manifest(eid)
    if (manifest.get("evaluation_eligible") is not True or manifest.get("assistance")
            or manifest.get("parent_episode_id") or manifest.get("evidence_kind") != "NATIVE"
            or manifest.get("config_hash") != digest(config.model_dump())):
        raise ValueError("RECOVERY_NOT_LIVE_ROOT")
    events = store.events(eid)
    decision = move["observation_id"]
    if (move["type"] not in ("action_intent", "action_commit") or not move["request_id"]
            or decision + (move["type"] == "action_commit") != runner.committed
            or events[-1]["hash"] != move["hash"]):
        raise ValueError("RECOVERY_MOVE_CHANGED")
    opening = next((e["payload"] for e in events if e["type"] == "observation"), None)
    if not opening:
        raise ValueError("RECOVERY_OPENING_MISSING")
    del events
    checkpoint, receipt = recovery_checkpoint(store, config, eid, decision)
    if (receipt["mode"] != "seed_prefix" or len(checkpoint["game"]["steps"]) != decision
            or checkpoint["observation"] != runner.observation.model_dump(mode="json")
            or checkpoint["issuer"] != runner.issuer.snapshot()
            or checkpoint["agent_protocol"] != runner.protocol_reference
            or restore_protocol(store, checkpoint) != runner.protocol):
        raise ValueError("RECOVERY_CHECKPOINT_CHANGED")
    validate_continuation(runner.protocol, config, manifest["agent"])
    receipt.update(move_hash=move["hash"], decision=decision, committed=runner.committed,
                   calls=runner.calls, cost_usd=runner.cost)
    # The exclusive file also prevents a second replay if the next inspect fails
    # immediately after an already recovered action.
    store.private_json(eid, f"recovering-{decision}.json", receipt)
    return checkpoint, opening, receipt


class Replay:
    """Check every replay read at its original index, including repeated hash checks."""

    def __init__(self, runner, game):
        self.runner, self.game = runner, game
        self.lock = game.lock
        self.index = 0

    def wait_ready(self):
        self.game.wait_ready()

    def observe_private(self):
        raw = self.game.observe_private()
        if isinstance(self.runner.game, SoulGame):
            self.runner.game.check(raw, self.index)
        return raw

    def apply_public_action(self, action, issuer, request_id):
        self.runner._check_play_stop()
        self.game.apply_public_action(action, issuer, request_id)
        self.index += 1


def restore_engine(runner, checkpoint, opening, move):
    snapshot = checkpoint["game"]
    runner._check_play_stop()
    fresh = Replay(runner, runner.game.restart_engine(snapshot["seed"]))
    check_opening(fresh, snapshot, opening)
    issuer = restore_seed_prefix(fresh, snapshot)
    if issuer.snapshot() != checkpoint["issuer"]:
        raise ValueError("RECOVERY_HANDLES_CHANGED")
    action = ActionEnvelope.model_validate(move["payload"]).action
    fresh.apply_public_action(action, issuer, move["request_id"])


def check_opening(game, snapshot, opening):
    """The replay library checks the private opening and both hashes after each move."""
    game.wait_ready()
    initial = snapshot["initial_issuer"]
    issuer = HandleIssuer(bytes.fromhex(initial["salt"]))
    actual = project_public(
        game.observe_private(), episode_id=snapshot["episode_id"], observation_id=0,
        issuer=issuer, memory="", remaining_budget=RemainingBudget(game_actions=0, provider_calls=0),
    )
    if issuer.snapshot() != initial or actual.public_state_hash != opening["public_state_hash"]:
        raise ValueError("RECOVERY_OPENING_CHANGED")

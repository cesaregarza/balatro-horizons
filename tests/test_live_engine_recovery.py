"""Synthetic games and mock provider traffic only. Simulate loss on both sides of a move."""

import json
from shutil import copytree
from types import SimpleNamespace

import pytest
from seeded_support import engine_part

from balatro_horizons import service
from balatro_horizons.cli.batch import guard_game, guard_pair, guard_soul
from balatro_horizons.cloud.run_facts import coverage
from balatro_horizons.evidence import recovery
from balatro_horizons.game.contract import NativeFailure
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.launch_pair import config_pair
from balatro_horizons.harness.soul import POLICY

SEED = "PRIVATE-REPLAY-FIXTURE"


@pytest.fixture
def play(tmp_path, harness, monkeypatch):
    h = harness
    h.config.environment.platform = "linux"
    h.config.budgets.max_episode_cost_usd = 1.0
    root = tmp_path / "mock-release"
    copytree(service.ROOT / "configs/prompts", root / "configs/prompts")
    monkeypatch.setattr(service, "ROOT", root)
    lock = {"fixture": "native-shaped-fake"}
    monkeypatch.setattr(recovery, "read_lock", lambda _: lock)
    monkeypatch.setattr(recovery, "require_environment_certificate", lambda *_: {})
    owner = h.service()
    guard_pair(owner, config_pair(h.config))
    guard_game(owner, SEED, tmp_path / "boundary")
    guard_soul(owner, POLICY, "test-run")
    trial = SimpleNamespace(games=[], calls=h.calls, fail="after", fault=None, at=2)

    class Game(FakeGame):
        evidence_kind = "NATIVE"  # Exercise the production path on a test double.

        def __init__(self, environment, seed, *, calibration):
            assert not calibration and all(game.closed for game in trial.games)
            super().__init__(seed)
            self.environment, self.lock = environment, lock
            self.bridge = SimpleNamespace(instance_id=str(len(trial.games) + 1))
            self.second = bool(trial.games)
            self.closed, self.moves = False, []
            trial.games.append(self)

        def observe_private(self):
            raw = super().observe_private()
            engine = engine_part(self.phase, self.private_seed)
            if self.second:
                if trial.fault == "opening" and self.committed == 0:
                    raw["visible"]["resources"]["money"] = 999
                if trial.fault == "soul" and self.committed > trial.at:
                    engine["consumables"]["cards"] = [{"key": "c_soul"}]
                if trial.fault == "seed":
                    engine["bh"]["rng"]["seed"] = "WRONG"
                if self.committed == 1:
                    if trial.fault == "replay_soul":
                        engine["consumables"]["cards"] = [{"key": "c_soul"}]
                    if trial.fault == "unreadable":
                        del engine["consumables"]
                    if trial.fault == "private":
                        engine["bh"]["tags"] = ["changed"]
                    if trial.fault == "public":
                        raw["visible"]["resources"]["money"] = 999
            return dict(raw, raw_engine=engine)

        def checkpoint(self):
            if trial.fault == "missing" and self.committed == trial.at:
                raise ValueError("simulated save failure")
            return {"kind": "native", "environment": lock, "seed": self.private_seed}

        def apply_public_action(self, action, issuer, request_id):
            self.moves.append((request_id, action, len(h.calls)))
            if self.committed == trial.at:
                if not self.second and trial.fail == "unknown":
                    raise NativeFailure("ACTION_STATUS_UNKNOWN")
                if trial.fault == "lost_again" or (not self.second and trial.fail == "before"):
                    raise NativeFailure("RPC_TRANSPORT_UNKNOWN")
                if trial.fault == "rejected":
                    raise NativeFailure("BUSY", name="INFRASTRUCTURE")
                if trial.fault == "cancel":
                    owner.stop.set()
            super().apply_public_action(action, issuer, request_id)
            if trial.fail == "worker" and self.committed == trial.at + 1:
                raise NativeFailure("SYNTHETIC_WORKER_LOSS")
            if not self.second and trial.fail == "after" and self.committed == trial.at + 1:
                raise NativeFailure("RPC_TRANSPORT_UNKNOWN")

        def wait_ready(self):
            if self.committed == trial.at + 1 and (
                    (not self.second and trial.fail == "inspect")
                    or (self.second and trial.fault == "inspect_again")):
                raise NativeFailure("RPC_TRANSPORT_UNKNOWN")

        def close(self):
            if trial.fault == "stop" and not self.second:
                raise NativeFailure("LINUX_GAME_STOP_UNCONFIRMED")
            self.closed = True

    monkeypatch.setattr(service, "NativeGame", Game)

    def run():
        result = owner.execute(h.config, "luna", SEED)
        eid = result["episode_id"]
        trial.events = h.store.events(eid)
        trial.private = h.store.episode_path(eid, True)
        trial.coverage = coverage(h.store, eid, result, trial.events, "test-run", POLICY)
        return result

    trial.run = run
    return trial


@pytest.mark.parametrize(("edge", "decision"), [
    ("before", 0), ("after", 2), ("inspect", 1), ("unknown", 1),
])
def test_one_game_one_agent_one_charge_and_one_checked_history(play, edge, decision):
    play.fail, play.at = edge, decision
    result = play.run()
    assert result["outcome"] == "WIN", result["reason"]
    first, second = play.games
    assert first.closed and second.closed
    assert first.moves[-1] == second.moves[decision]
    assert [a for _, a, _ in first.moves] == [a for _, a, _ in second.moves[:decision + 1]]
    assert {calls for _, _, calls in second.moves[:decision + 1]} == {decision + 1}
    assert result["committed_actions"] == result["provider_calls"] == len(play.calls) == len(second.moves)
    assert result["cost_usd"] == pytest.approx(len(play.calls) * 0.00044)
    assert play.coverage.observations == len(second.moves) + 1
    for kind in ("action_intent", "action_commit"):
        assert sum(e["type"] == kind for e in play.events) == len(second.moves)
    proof = json.loads((play.private / f"recovered-{decision}.json").read_text())
    assert proof["calls"] == decision + 1
    assert proof["cost_usd"] == pytest.approx((decision + 1) * 0.00044)
    assert SEED not in str(play.events) + str(play.calls)


def test_second_loss_at_same_move_cannot_replay_it_again(play):
    play.fault = "inspect_again"
    result = play.run()
    assert result["outcome"] == "INFRASTRUCTURE_FAILURE"
    assert result["committed_actions"] == len(play.calls) == play.at + 1
    assert len(play.games) == 2 and play.coverage is None
    assert len(list(play.private.glob("recovered-*.json"))) == 1


def test_soul_offered_after_recovery_still_stops_before_next_decision(play):
    play.fault = "soul"
    assert play.run()["outcome"] == "SOUL_STOP"
    assert play.coverage is None and len(play.calls) == play.at + 1
    assert json.loads((play.private / "soul-trigger.json").read_text())["observation"] == play.at + 1


@pytest.mark.parametrize("fault", ["replay_soul", "unreadable"])
def test_study_stop_during_replay_uses_the_original_observation_number(play, fault):
    from balatro_horizons.harness.soul import OUTCOMES, SOUL_CHECK_UNREADABLE, SOUL_OFFERED

    play.fault = fault
    code = SOUL_OFFERED if fault == "replay_soul" else SOUL_CHECK_UNREADABLE
    assert play.run()["outcome"] == OUTCOMES[code]
    assert play.coverage is None and len(play.calls) == play.at + 1
    assert json.loads((play.private / "soul-trigger.json").read_text())["observation"] == 1
    assert len(play.games[1].moves) == 1
    assert not list(play.private.glob("recovered-*.json"))


@pytest.mark.parametrize("fault", ["opening", "private", "public", "seed", "missing", "lost_again",
                                   "stop", "rejected", "cancel"])
def test_no_more_decisions_after_an_unverified_recovery(play, fault):
    play.fault = fault
    result = play.run()
    assert result["outcome"] == ("OPERATOR_ABORT" if fault == "cancel" else "INFRASTRUCTURE_FAILURE")
    assert len(play.calls) == play.at + 1 and play.coverage is None
    assert result["committed_actions"] == play.at
    assert len(play.games) == (1 if fault in {"cancel", "missing", "rejected", "stop"} else 2)
    assert not list(play.private.glob("recovered-*.json"))

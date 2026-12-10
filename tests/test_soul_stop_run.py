"""`bh run --soul-check`: a game stops on The Soul before any decision on its observation.

The runs are offline, on the heuristic agent and the fake game, whose private observation
gains an engine part here: the fake game has none. The stop ends the game as SOUL_STOP or
SOUL_CHECK_UNREADABLE, never as a failure a batch would retry, with a private receipt.
"""

import importlib
import importlib.util
import json
import os
from types import SimpleNamespace

import pytest
from cloud_support import FakeClock, described, packed, store_members

from balatro_horizons.cli import main
from balatro_horizons.cloud import stores
from balatro_horizons.cloud.homecoming import finished_reason, typed_summary
from balatro_horizons.cloud.ledger import EpisodeSummary, SeededSummary
from balatro_horizons.config import ROOT
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.runtime import Runner
from balatro_horizons.storage.journal import Store

SMOKE = ROOT / "configs/smoke.yaml"
SENTINEL = "ZZSOULRUN"
SOUL = {"label": "The Soul", "key": "c_soul"}


def soul():
    assert importlib.util.find_spec("balatro_horizons.harness.soul"), "no Soul check"
    return importlib.import_module("balatro_horizons.harness.soul")


def bh(argv):
    try:
        return main([str(argument) for argument in argv])
    except SystemExit as stopped:
        raise AssertionError(f"bh refused its arguments: exit {stopped.code}") from None


class Engine:
    """The fake game's engine part: its phase as the state, an empty consumable area and,
    in the shop, its three areas. `soul_at` names the observations that offer The Soul,
    by index or as "terminal"; `state_at` overrides an observation's state."""

    def __init__(self):
        self.soul_at, self.state_at, self.seen = set(), {}, 0

    def part(self, game):
        index, self.seen = self.seen, self.seen + 1
        state = self.state_at.get(index, game.phase)
        areas = ("shop", "vouchers", "packs", "consumables") if state == "SHOP" else (
            "consumables",)
        part = {"state": state, "bh": {"rng": {"seed": SENTINEL}},
                **{name: {"cards": []} for name in areas}}
        if index in self.soul_at or ("terminal" in self.soul_at and game._terminal):
            part["consumables"] = {"cards": [SOUL]}
        return part


@pytest.fixture
def engine(monkeypatch):
    found, original = Engine(), FakeGame.observe_private

    def observe_private(self):
        return {**original(self), "raw_engine": found.part(self)}

    monkeypatch.setattr(FakeGame, "observe_private", observe_private)
    return found


@pytest.fixture
def decisions(monkeypatch):
    """Every decision the runner asks its agent for."""
    asked, original = [], Runner._decision

    def counted(self, observation):
        asked.append(observation.observation_id)
        return original(self, observation)

    monkeypatch.setattr(Runner, "_decision", counted)
    return asked


def run(tmp_path, *extra, check=True):
    argv = ["--data-dir", tmp_path / "store", "run", "--offline", "--agent", "heuristic",
            "--config", SMOKE, *extra]
    return bh([*argv, *(["--soul-check", "no-soul-v1"] if check else [])])


def ended(tmp_path):
    """The one episode's summary and its private folder."""
    store = Store(tmp_path / "store")
    (listed,) = store.list_episodes()
    eid = listed["episode_id"]
    return store.summary(eid), tmp_path / "store" / "private_runs" / eid


def test_a_clean_game_ends_as_it_would_with_no_receipt(tmp_path, engine, decisions):
    assert run(tmp_path) == 0
    summary, private = ended(tmp_path)
    assert summary["outcome"] == "WIN" and engine.seen == len(decisions) + 1
    assert not (private / "soul-trigger.json").exists()


def test_a_game_run_without_the_check_never_stops_on_the_soul(tmp_path, engine):
    engine.soul_at.add(0)
    assert run(tmp_path, check=False) == 0
    summary, private = ended(tmp_path)
    assert summary["outcome"] == "WIN" and not (private / "soul-trigger.json").exists()


def test_the_soul_on_the_first_observation_stops_before_any_decision(
        tmp_path, engine, decisions):
    engine.soul_at.add(0)
    assert run(tmp_path) == 0
    summary, private = ended(tmp_path)
    assert (summary["outcome"], summary["reason"]) == ("SOUL_STOP", "SOUL_OFFERED")
    assert decisions == [] and summary["committed_actions"] == 0
    receipt = json.loads((private / "soul-trigger.json").read_text())
    assert receipt == {"check": "soul-check-v1", "observation": 0, "state": "BLIND_SELECT",
                       "area": "consumables", "index": 0, "matched": "label+key"}
    assert not (private / "raw-0.json").exists()


def test_the_soul_on_the_terminal_observation_replaces_the_result(tmp_path, engine, decisions):
    engine.soul_at.add("terminal")
    assert run(tmp_path) == 0
    summary, private = ended(tmp_path)
    assert summary["outcome"] == "SOUL_STOP"
    # Every decision came before the terminal observation; none follows the stop.
    assert decisions == list(range(engine.seen - 1))
    assert json.loads((private / "soul-trigger.json").read_text())["state"] == "GAME_OVER"


def test_an_unreadable_observation_mid_game_stops_as_unreadable(tmp_path, engine, decisions):
    engine.state_at[2] = "HAND_PLAYED"
    assert run(tmp_path) == 0
    summary, private = ended(tmp_path)
    assert (summary["outcome"], summary["reason"]) == (
        "SOUL_CHECK_UNREADABLE", "SOUL_CHECK_UNREADABLE")
    assert decisions == [0, 1]
    assert json.loads((private / "soul-trigger.json").read_text())["problem"] == (
        "state_unchecked")


def test_a_receipt_that_can_t_be_written_leaves_the_stop_as_it_is_and_no_partial_file(
        tmp_path, engine, monkeypatch):
    original = os.replace

    def failing(source, target):
        if os.path.basename(target) == "soul-trigger.json":
            raise OSError("disk full")
        return original(source, target)

    monkeypatch.setattr(os, "replace", failing)
    engine.soul_at.add(0)
    assert run(tmp_path) == 0
    summary, private = ended(tmp_path)
    assert summary["outcome"] == "SOUL_STOP"
    assert not [path.name for path in private.iterdir() if "soul-trigger" in path.name]


def test_the_seed_check_runs_before_the_soul_check(tmp_path, engine, capsys):
    engine.soul_at.add(0)
    seeds = tmp_path / "seeds.json"
    seeds.write_text(json.dumps({"seeds": ["ZZOTHERSEED"]}))
    assert run(tmp_path, "--seed-file", seeds, "--slot", 0, "--boundary-file",
               tmp_path / "boundary") == 80
    assert ended(tmp_path)[0]["reason"] == "SEED_NOT_APPLIED"


def test_neither_stop_is_a_failure_a_batch_retries():
    from balatro_horizons.cli import failed_result

    for outcome in soul().OUTCOMES.values():
        assert outcome != "INFRASTRUCTURE_FAILURE" and not failed_result({"outcome": outcome})


def test_the_worker_s_policy_is_the_one_the_check_and_the_command_take():
    from balatro_horizons.cli.parser import build_parser
    from balatro_horizons.cloud.worker import episode

    policy = soul().POLICY
    assert getattr(episode, "SOUL_POLICY", None) == policy
    assert build_parser().parse_args(["run", "--soul-check", policy]).soul_check == policy


@pytest.mark.parametrize(("place", "outcome"), [
    ("soul", "SOUL_STOP"), ("unreadable", "SOUL_CHECK_UNREADABLE")])
def test_a_stopped_game_packs_imports_and_keeps_a_typed_summary(
        tmp_path, engine, place, outcome):
    if place == "soul":
        engine.soul_at.add(1)
    else:
        engine.state_at[1] = "HAND_PLAYED"
    assert run(tmp_path) == 0
    summary, _ = ended(tmp_path)
    eid, reason = summary["episode_id"], summary["reason"]
    archive = packed(store_members(tmp_path / "store", eid))
    copied = tmp_path / "copied.tar.gz"
    copied.write_bytes(archive)
    ledger = tmp_path / "ledger"
    assert stores.import_store(copied, ledger, "r1", SimpleNamespace(**described(archive)),
                               FakeClock(), private=True) == (
        "imported", EpisodeSummary(episode_id=eid, outcome=outcome, reason=reason))
    store = ledger / "stores" / "r1"
    typed = typed_summary(store, eid)
    assert typed == SeededSummary.model_validate(typed.model_dump())
    assert (typed.outcome, typed.actions) == (outcome, summary["committed_actions"])
    # The receipt came home with the private folder, and the public one holds none of it.
    assert (store / "private_runs" / eid / "soul-trigger.json").exists()
    public = store / "public_runs" / eid
    assert not [path for path in public.iterdir() if "soul" in path.name
                or b'"matched"' in path.read_bytes() or b'"problem"' in path.read_bytes()]
    record = SimpleNamespace(kind="play", classification="seeded", store_import="imported",
                             seeded_summary=typed_summary(store, eid))
    # A stop is not a game terminal: the run reads as an episode that didn't end in one.
    assert finished_reason(record) == "episode_incomplete"

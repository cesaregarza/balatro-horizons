"""`bh results report`'s counting: runs matched to plan slots by bound seed and condition,
one valid game per slot, Wilson and seed-bootstrap intervals, failure categories, cost,
seed-paired differences and the pinning block. Unplanned and surplus runs are listed and
counted nowhere else."""

import pytest
from results_support import CONDITIONS, MODEL, SEEDS, World

from balatro_horizons.evaluation.batches import cluster_interval
from balatro_horizons.results.plan import Condition
from balatro_horizons.results.report import Report

ONE = [CONDITIONS[0]]


def results(world):
    return Report(world.data, world.settings, world.plan).results()


def by_name(found, name):
    return next(row for row in found["conditions"] if row["name"] == name)


def test_wilson_and_the_bootstrap_match_known_cases_with_no_wins(tmp_path, monkeypatch):
    seeds = [f"ZZWILSON{index:02d}" for index in range(20)]
    world = World(tmp_path, monkeypatch, ONE, seeds=seeds)
    for seed in seeds:
        world.run(seed, outcome="GAME_LOSS")
    row = by_name(results(world), "guide")
    assert (row["wins"], row["valid"], row["win_rate"]) == (0, 20, 0.0)
    assert row["wilson_95"] == [0.0, 0.16113]
    # Every seed lost: the interval collapses, and the diagnostic says so.
    assert row["seed_bootstrap_95"] == [0.0, 0.0]
    assert row["seed_bootstrap_diagnostic"]["status"] == "degenerate"


@pytest.mark.parametrize(("wins", "wilson"), [(1, [0.045586, 0.699364]),
                                              (2, [0.150036, 0.849964]),
                                              (4, [0.5101, 1.0])])
def test_wilson_matches_known_cases_and_the_bootstrap_resamples_seeds(
        tmp_path, monkeypatch, wins, wilson):
    world = World(tmp_path, monkeypatch, ONE)
    for index, seed in enumerate(SEEDS):
        world.run(seed, outcome="WIN" if index < wins else "GAME_LOSS")
    row = by_name(results(world), "guide")
    assert row["wilson_95"] == wilson
    clusters = {world.label(seed): [int(index < wins)] for index, seed in enumerate(SEEDS)}
    assert row["seed_bootstrap_95"] == [round(value, 6) + 0.0
                                        for value in cluster_interval(clusters)]


def test_a_retry_fills_its_slot_once_and_an_attempt_after_the_last_replicate_is_surplus(
        tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, ONE, replicates=2)
    # The first attempt breaks down, so its retry fills replicate 1; replicate 2 is won;
    # a third game on the same seed comes after both closed.
    world.run(SEEDS[0], outcome="INFRASTRUCTURE_FAILURE", reason="LOCAL_CONTEXT_LIMIT",
              settled=0.2)
    world.run(SEEDS[0], outcome="GAME_LOSS", settled=0.1)
    world.run(SEEDS[0], outcome="WIN", settled=0.1)
    world.run(SEEDS[0], outcome="WIN", settled=0.3)
    row = by_name(results(world), "guide")
    assert (row["planned"], row["attempts"], row["valid"], row["wins"]) == (8, 3, 2, 1)
    assert row["surplus_attempts"] == 1
    assert row["categories"]["context_limit"] == 1 and row["categories"]["win"] == 1
    assert row["categories"]["game_loss"] == 1 and sum(row["categories"].values()) == 3
    assert row["coverage"] == 0.25 and row["missing_outcome_bounds"] == [0.125, 0.875]
    # A game's cost is its Droplet's settled cost and its measured model spend.
    assert row["cost_per_valid_game_usd"] == {"mean": 0.15, "median": 0.15, "max": 0.15,
                                              "games": 2}
    assert row["all_attempt_cost_usd"] == 0.9
    assert row["ante_reached"] == {"8": 2}


@pytest.mark.parametrize("wrong", ["model", "commit", "digest", "pair"])
def test_a_run_on_a_planned_seed_under_another_condition_is_unplanned(
        tmp_path, monkeypatch, wrong):
    world = World(tmp_path, monkeypatch, ONE)
    world.run(SEEDS[0])
    changed = {"model": {"model": "another-model"}, "commit": {"commit": "f0" * 20},
               "digest": {"digest": "e" * 64}, "pair": {"pair": ("RED", "WHITE")}}[wrong]
    stray = world.run(SEEDS[1], **changed)
    found = results(world)
    assert by_name(found, "guide")["attempts"] == 1
    assert found["unplanned_runs"] == [{"run_id": stray, "reason": "condition_not_in_plan"}]


def test_runs_before_the_plan_or_off_its_seeds_are_unplanned(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, ONE)
    early = world.run(SEEDS[0], minutes=-5)
    other = world.run("ZZNOTPLANNED")
    unread = world.run(SEEDS[1], facts=False)
    broken = world.run(SEEDS[2], facts=False)
    (world.ledger.root / "facts" / f"{broken}.json").write_text("{not json")
    undigested = world.run(SEEDS[3], digest="unknown")
    found = results(world)
    assert by_name(found, "guide")["attempts"] == 0
    assert found["unplanned_runs"] == [
        {"run_id": early, "reason": "started_before_plan"},
        {"run_id": other, "reason": "seed_not_in_plan"},
        {"run_id": unread, "reason": "facts_missing"},
        {"run_id": broken, "reason": "facts_missing"},
        {"run_id": undigested, "reason": "facts_missing"}]
    assert found["unreadable_facts"] == [broken]


def test_a_run_matching_two_conditions_is_unplanned(tmp_path, monkeypatch):
    twin = Condition(**{**CONDITIONS[0].model_dump(), "name": "twin"})
    world = World(tmp_path, monkeypatch, [CONDITIONS[0], twin])
    run_id = world.run(SEEDS[0])
    assert results(world)["unplanned_runs"] == [{"run_id": run_id,
                                                 "reason": "condition_ambiguous"}]


def test_a_served_model_other_than_the_requested_one_is_flagged(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0], served=MODEL)
    world.run(SEEDS[1], served="another-model-2")
    world.run(SEEDS[0], "heuristic", served="none")
    world.run(SEEDS[1], "heuristic", served="unknown")
    guide, heuristic = results(world)["pinning"]
    assert guide["served_models"] == {MODEL: 1, "another-model-2": 1}
    assert guide["served_model_differs"] is True
    assert (heuristic["requested_model"], heuristic["served_model_differs"]) == (None, False)
    assert guide["harness_commits"] == [world.conditions["guide"]["harness_commit"]]
    assert (guide["native_fingerprints"], guide["certificate_generations"]) == (
        ["b" * 64], ["first"])
    assert guide["protocol_versions"] == [{"version": "agent-protocol-v1",
                                           "source": "recorded", "runs": 2}]


def test_seed_paired_differences_count_the_discordant_pairs(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    for seed, guide, heuristic in zip(SEEDS, ("WIN", "WIN", "GAME_LOSS", "WIN"),
                                      ("GAME_LOSS", "WIN", "WIN", "GAME_LOSS"), strict=True):
        world.run(seed, outcome=guide)
        world.run(seed, "heuristic", outcome=heuristic)
    (paired,) = results(world)["paired_differences"]
    assert (paired["left"], paired["right"], paired["matched_pairs"]) == (
        "guide", "heuristic", 4)
    assert (paired["left_only_wins"], paired["right_only_wins"], paired["difference"]) == (
        2, 1, 0.25)


def test_the_results_have_no_score_and_name_their_schema(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0])
    found = results(world)
    assert found["schema"] == "public-results-v1"

    def keys(value):
        if isinstance(value, dict):
            for key, item in value.items():
                yield key
                yield from keys(item)
        elif isinstance(value, list):
            for item in value:
                yield from keys(item)

    assert not [key for key in keys(found) if "score" in key or "per_win" in key]


def test_a_run_whose_facts_hold_no_protocol_shows_the_declared_one(tmp_path, monkeypatch):
    from balatro_horizons.cloud.run_facts import RunFacts, facts_path

    world = World(tmp_path, monkeypatch, ONE)
    run_id = world.run(SEEDS[0])
    path = facts_path(world.ledger.root, run_id)
    facts = RunFacts.model_validate_json(path.read_text())
    path.unlink()
    path.write_text(facts.model_copy(update={"protocol_version": "unknown"}).model_dump_json())
    (pinned,) = results(world)["pinning"]
    assert pinned["protocol_versions"] == [{"version": "agent-protocol-v1",
                                            "source": "declared", "runs": 1}]


def test_the_declared_protocol_is_the_one_runs_freeze(tmp_path, capsys):
    import json

    from test_launch_pair_run import bh

    from balatro_horizons.config import ROOT
    from balatro_horizons.results.report import DECLARED_PROTOCOL
    from balatro_horizons.storage.journal import Store

    assert bh(["--data-dir", tmp_path, "run", "--offline", "--agent", "heuristic",
               "--config", ROOT / "configs/smoke.yaml"]) == 0
    store = Store(tmp_path)
    (listed,) = store.list_episodes()
    frozen = store.episode_path(listed["episode_id"], True) / "agent-protocol.json"
    assert json.loads(frozen.read_text())["version"] == DECLARED_PROTOCOL

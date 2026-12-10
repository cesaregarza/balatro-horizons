"""`bh results report`'s counting: runs matched to plan slots by bound seed and condition,
one valid game per slot, Wilson and seed-bootstrap intervals, failure categories, cost,
seed-paired differences and the pinning block. Unplanned and surplus runs are listed and
counted nowhere else."""

import csv
import io
import json

import pytest
from results_support import CONDITIONS, MODEL, SEEDS, World

from balatro_horizons.evaluation.batches import cluster_interval
from balatro_horizons.results import render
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
    assert row["measured_attempt_cost_usd"] == 0.9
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
    assert guide["protocol_versions"] == {"agent-protocol-v1": 2}


@pytest.mark.parametrize(("served", "differs"), [
    (MODEL, False), (f"{MODEL}-2000-01-01", False), (f"{MODEL}-20000101", False),
    ("mixed", False), ("unknown", False), (f"{MODEL}-0000-00-00", True),
    (f"{MODEL}-mini", True), ("different", True), ("none", True)],
    ids=["exact", "snapshot", "compact-snapshot", "mixed", "unknown", "not-a-date",
         "longer-name", "different", "no-response"])
def test_the_pinning_reads_the_served_model_by_the_facts_own_rule(
        tmp_path, monkeypatch, served, differs):
    world = World(tmp_path, monkeypatch, ONE)
    world.run(SEEDS[0], served=served)
    (pinned,) = results(world)["pinning"]
    assert (pinned["served_models"], pinned["served_model_differs"]) == ({served: 1}, differs)


MEASURED = {"mean": 0.4, "median": 0.5, "max": 0.5, "games": 3}
UNMEASURED = {"mean": 0.35, "median": 0.35, "max": 0.5, "games": 2}


@pytest.mark.parametrize(("spend", "record", "status", "per_game", "total"), [
    (None, None, "model_spend_missing", UNMEASURED, 0.7),
    (0.1, {"exposure_usd": 0.2}, "model_spend_partial", UNMEASURED, 0.7),
    (0.1, {"open_usd": 0.2}, "model_spend_partial", UNMEASURED, 0.7),
    (0.1, {"final": False}, "model_spend_partial", UNMEASURED, 0.7),
    (0.1, None, "measured", MEASURED, 1.2)],
    ids=["spend-missing", "exposure", "open-reservation", "not-final", "all-measured"])
def test_a_model_run_without_a_final_clean_spend_record_has_no_cost(
        tmp_path, monkeypatch, spend, record, status, per_game, total):
    """Zero spend counts only for a run that requested no model, and a spend record that
    isn't final or holds exposure or an open reservation is only a floor. Beside the run
    under test: a model run whose final spend is zero, one with measured spend, and a
    heuristic run."""
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0], settled=0.2, spend=0.0)
    world.run(SEEDS[1], settled=0.2, spend=0.3)
    world.run(SEEDS[2], settled=0.4, spend=spend, spend_record=record)
    world.run(SEEDS[0], "heuristic", settled=0.1)
    guide, heuristic = results(world)["conditions"]
    assert guide["cost_per_valid_game_usd"] == per_game
    assert guide["measured_attempt_cost_usd"] == total
    missing = status != "measured"
    status = {"measured": per_game["games"], "model_spend_missing": 0,
              "model_spend_partial": 0, "unsettled": 0} | (
        {status: 1} if missing else {})
    assert guide["valid_game_cost_status"] == guide["attempt_cost_status"] == status
    assert guide["valid_game_cost_coverage"] == guide["attempt_cost_coverage"] == (
        round(2 / 3, 6) if missing else 1.0)
    assert heuristic["cost_per_valid_game_usd"]["mean"] == 0.1
    assert heuristic["valid_game_cost_status"]["measured"] == 1


def test_a_condition_with_no_measured_attempt_has_a_blank_subtotal(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0], settled=0.2, spend=None)
    world.run(SEEDS[1], settled=0.2, spend=0.1, spend_record={"final": False})
    row = by_name(results(world), "guide")
    assert row["measured_attempt_cost_usd"] is None
    assert row["attempt_cost_coverage"] == 0.0
    text = render.table(render.condition_rows(results(world)), render.CONDITION_COLUMNS)
    (written,) = [found for found in csv.DictReader(io.StringIO(text))
                  if found["name"] == "guide"]
    assert written["measured_attempt_cost_usd"] == ""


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


def test_a_run_whose_facts_hold_no_protocol_shows_unknown(tmp_path, monkeypatch):
    from balatro_horizons.cloud.run_facts import RunFacts, facts_path

    world = World(tmp_path, monkeypatch, ONE)
    run_id = world.run(SEEDS[0])
    path = facts_path(world.ledger.root, run_id)
    facts = RunFacts.model_validate_json(path.read_text())
    path.unlink()
    path.write_text(facts.model_copy(update={"protocol_version": "unknown"}).model_dump_json())
    (pinned,) = results(world)["pinning"]
    assert pinned["protocol_versions"] == {"unknown": 1}


def replaced(document, key, value):
    return {**document, key: value}


def entry(kept, index, **fields):
    entries = list(kept["labels"])
    entries[index] = {**entries[index], **fields} if fields else "S01"
    return replaced(kept, "labels", entries)


# Each way a private file's fields can have the wrong type, as (map, salt) -> (map, salt).
MALFORMED = {
    "map-not-an-object": lambda kept, salted: ([kept], salted),
    "salt-file-not-an-object": lambda kept, salted: (kept, [salted]),
    "labels-not-a-list": lambda kept, salted: (replaced(kept, "labels", {"S01": "x"}), salted),
    "entry-not-an-object": lambda kept, salted: (entry(kept, 0), salted),
    "list-label": lambda kept, salted: (entry(kept, 0, label=["S01"]), salted),
    "list-seed": lambda kept, salted: (entry(kept, 0, seed=[kept["labels"][0]["seed"]]),
                                       salted),
    "number-seed": lambda kept, salted: (entry(kept, 0, seed=7), salted),
    "seed-outside-the-panel-format": lambda kept, salted: (entry(kept, 0, seed="not a seed!"),
                                                           salted),
    "salt-not-a-string": lambda kept, salted: (kept, replaced(salted, "salt", 7)),
    "salt-not-hex": lambda kept, salted: (kept, replaced(salted, "salt", "zz" * 32)),
}


def tamper(world, case):
    """Change the plan's private files, or the plan itself, as `case` names."""
    folder = world.root / "results" / world.plan["plan_id"]
    kept = json.loads((folder / "map.json").read_text())
    salted = json.loads((folder / "salt.json").read_text())
    entries, plan = kept["labels"], json.loads(json.dumps(world.plan))
    if case == "changed-map":
        entries[0]["seed"], entries[1]["seed"] = entries[1]["seed"], entries[0]["seed"]
    elif case == "changed-salt":
        salted["salt"] = ("00" if salted["salt"][:2] != "00" else "11") + salted["salt"][2:]
    elif case == "short-salt":
        salted["salt"] = salted["salt"][:32]
    elif case == "duplicate-label":
        entries[1]["label"] = entries[0]["label"]
    elif case == "duplicate-seed":
        entries[1]["seed"] = entries[0]["seed"]
    elif case == "missing-label":
        entries.pop()
    elif case == "format":
        plan["commitment"]["salt_bytes"] = 16
    elif case == "not-an-object":
        plan["commitment"] = "HMAC-SHA256"
    elif case == "non-ascii-value":
        plan["commitment"]["value"] = "é" * 64
    elif case == "upper-case-value":
        plan["commitment"]["value"] = plan["commitment"]["value"].upper()
    elif case == "map-other-plan":
        kept["plan_id"] = "f" * 32
    elif case == "salt-other-plan":
        salted["plan_id"] = "f" * 32
    elif case in MALFORMED:
        kept, salted = MALFORMED[case](kept, salted)
    (folder / "map.json").write_text(json.dumps(kept))
    (folder / "salt.json").write_text(json.dumps(salted))
    return plan


@pytest.mark.parametrize(("case", "code"), [
    ("changed-map", "RESULTS_COMMITMENT_MISMATCH"),
    ("changed-salt", "RESULTS_COMMITMENT_MISMATCH"),
    ("map-other-plan", "RESULTS_PLAN_FILES_OTHER_PLAN"),
    ("salt-other-plan", "RESULTS_PLAN_FILES_OTHER_PLAN"),
    *((case, "RESULTS_PLAN_FILES_MALFORMED") for case in MALFORMED),
    ("short-salt", "RESULTS_SALT_LENGTH_INVALID"),
    ("duplicate-label", "RESULTS_MAP_LABELS_REPEATED"),
    ("duplicate-seed", "RESULTS_MAP_SEEDS_REPEATED"),
    ("missing-label", "RESULTS_MAP_LABELS_NOT_THE_PLAN_S"),
    ("format", "RESULTS_COMMITMENT_FORMAT_INVALID"),
    ("not-an-object", "RESULTS_COMMITMENT_FORMAT_INVALID"),
    ("non-ascii-value", "RESULTS_COMMITMENT_VALUE_INVALID"),
    ("upper-case-value", "RESULTS_COMMITMENT_VALUE_INVALID"),
    ("valid", None)])
def test_the_report_refuses_private_files_its_commitment_wasn_t_made_over(
        tmp_path, monkeypatch, case, code):
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0])
    plan = tamper(world, case)
    if code is None:
        assert Report(world.data, world.settings, plan).results()["conditions"][0]["valid"] == 1
        return
    with pytest.raises(ValueError, match=f"^{code}$"):
        Report(world.data, world.settings, plan)

"""A plan whose panel declares a study policy counts its slots by their first closing attempt,
headlines the fixed panel's win-count range and lets only a covered game be an observed win
or loss. Without a policy the same runs report as they always did. Made-up seeds only."""

import csv
import io
import re

import pytest
from results_support import COMMIT, SEEDS, World

from balatro_horizons.results.plan import Condition
from balatro_horizons.results.render import write_report
from balatro_horizons.results.report import Report

POLICY = "no-soul-v1"
ARM = [Condition(name="guide", agent="heuristic", stake="GOLD", harness_commit=COMMIT)]
STUDY = [Condition(name=name, agent="player", config=f"configs/study1-{name}.yaml",
                   stake="GOLD", harness_commit=COMMIT, max_episode_cost_usd=1.0,
                   max_batch_cost_usd=2.0) for name in ("guide", "rules-only")]
PANEL = [{"seed": seed, "deck": "RED", "role": "primary"} for seed in SEEDS]
STATES = ("covered", "uncovered", "stopped", "incomplete", "unresolved", "open")
# The columns conditions.csv has under the policy, written out so a change shows here.
POLICY_COLUMNS = (
    "name", "planned", "covered", "uncovered", "stopped", "incomplete", "unresolved", "open",
    "attempts", "wins", "win_count_low", "win_count_high", "win_count_low_rate",
    "win_count_high_rate", "covered_games_win_rate", "covered_games_wilson_95_low", "covered_games_wilson_95_high",
    "seed_bootstrap_95_low", "seed_bootstrap_95_high", "seed_bootstrap_diagnostic", "coverage",
    "cost_mean_usd", "cost_median_usd", "cost_max_usd", "valid_game_cost_coverage",
    "valid_game_model_spend_missing", "valid_game_model_spend_partial", "valid_game_unsettled",
    "ante_reached", "surplus_attempts", "measured_attempt_cost_usd", "attempt_cost_coverage",
    "attempt_model_spend_missing", "attempt_model_spend_partial", "attempt_unsettled",
    "secondary_rounds_reached", "secondary_rounds_left_out", "secondary_ante_left_out")


def planned(tmp_path, monkeypatch, conditions=ARM, panel=PANEL, policy=POLICY, replicates=1):
    return World(tmp_path, monkeypatch, conditions, replicates, inputs=panel, policy=policy)


def one_slot(tmp_path, monkeypatch):
    """A plan of a single slot, so its report has a single state."""
    return planned(tmp_path, monkeypatch, panel=PANEL[:1])


def subdir(tmp_path, name):
    """A fresh directory for a second world in the same test."""
    path = tmp_path / str(name)
    path.mkdir()
    return path


def reported(world):
    return Report(world.data, world.settings, world.plan)


class Row(dict):
    """A report row whose missing key fails as an assertion, so a report without the policy's
    fields is a wrong answer and not a crash."""

    def __missing__(self, key):
        raise AssertionError(f"the report row has no {key!r}")


def arm(world, name="guide"):
    return Row(next(row for row in reported(world).results()["conditions"]
                    if row["name"] == name))


def slots(**counts):
    return {state: counts.get(state, 0) for state in STATES}


def only_slot(row):
    """The one state a one-slot report has."""
    (state,) = (state for state, count in row["slots"].items() if count)
    return state


def label(seed):
    """A seed's ID in a v2 plan: primaries are numbered in the panel's order."""
    return f"S{SEEDS.index(seed) + 1:02d}"


def listed(row):
    """Each slot the row lists as not covered: its state, run ID and evidence."""
    return {(item["label"], item["replicate"]): (item["state"], item["run_id"], item["evidence"])
            for item in row["unresolved_slots"]}


def lose(world, run_id, part):
    """Remove the run's private record or its bound seed, as a damaged private root would."""
    if part == "record":
        (world.root / "runs" / f"{run_id}.json").unlink()
    else:
        (world.root / "refs" / f"{world.refs[int(run_id[1:]) - 1]}.json").unlink()


def test_a_pre_play_failure_leaves_the_slot_open_for_a_later_marked_attempt(
        tmp_path, monkeypatch):
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="INFRASTRUCTURE_FAILURE", attempt="unplayed")
    world.run(SEEDS[0], outcome="WIN", marker=True)
    row = arm(world)
    assert (only_slot(row), row["wins"], row["surplus_attempts"]) == ("covered", 1, 0)


def test_a_game_stopped_for_its_unwritten_policy_record_leaves_the_slot_open(
        tmp_path, monkeypatch):
    # The runner ends it before its first observation, so nothing marks its boundary and
    # the attempt is judged unplayed; its reason is an infrastructure failure's, no stop.
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="INFRASTRUCTURE_FAILURE", reason="SOUL_POLICY_UNWRITTEN",
              attempt="unplayed")
    assert only_slot(arm(world)) == "open"
    world.run(SEEDS[0], outcome="WIN", marker=True)
    row = arm(world)
    assert (only_slot(row), row["wins"], row["surplus_attempts"]) == ("covered", 1, 0)


def test_a_slot_comes_from_the_launch_and_facts_of_another_config_never_cover_it(
        tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="WIN", marker=True, digest="e" * 64)
    world.run(SEEDS[1], outcome="WIN", marker=True, config="configs/other.yaml")
    row = arm(world)
    assert listed(row).get((label(SEEDS[0]), 1)) == ("uncovered", "r001", "facts_mismatch")
    assert row["covered"] == 0
    assert {"run_id": "r002", "reason": "condition_not_in_plan"} in (
        reported(world).results()["unplanned_runs"])


@pytest.mark.parametrize(("start_sent", "judged", "outcome", "state"), [
    (False, None, None, "covered"),
    (True, "unplayed", "INFRASTRUCTURE_FAILURE", "covered"),
    (True, "unplayed", None, "incomplete"),
    (True, None, "INFRASTRUCTURE_FAILURE", "incomplete"),
    (False, None, "SOUL_STOP", "stopped"),
], ids=["start never sent", "unplayed with a known outcome", "unplayed, outcome unknown",
        "not judged", "a stop never reopens"])
def test_only_durable_evidence_of_no_play_leaves_a_slot_open(
        tmp_path, monkeypatch, start_sent, judged, outcome, state):
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome=outcome, attempt=judged, start_sent=start_sent,
              reason="SOUL_OFFERED" if outcome == "SOUL_STOP" else None)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    assert only_slot(arm(world)) == state


def test_a_slot_s_evidence_names_missing_or_other_facts_before_its_stop_or_marker(
        tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="SOUL_STOP", reason="SOUL_OFFERED", facts=False)
    # Facts with no recorded digest are as good as missing.
    world.run(SEEDS[1], outcome="WIN", digest="unknown")
    world.run(SEEDS[2], outcome="SOUL_STOP", reason="SOUL_OFFERED", digest="e" * 64)
    world.run(SEEDS[3], outcome="INFRASTRUCTURE_FAILURE")
    rows = listed(arm(world))
    assert [rows.get((label(seed), 1)) for seed in SEEDS] == [
        ("stopped", "r001", "facts_missing"), ("uncovered", "r002", "facts_missing"),
        ("stopped", "r003", "facts_mismatch"), ("incomplete", "r004", "no_marker")]


def test_a_marked_game_that_ended_without_a_valid_result_reads_no_valid_result(
        tmp_path, monkeypatch):
    # The Soul check passed, then the game failed mid-play: the marker is there, so the
    # slot's evidence is the missing result, not a missing marker.
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="INFRASTRUCTURE_FAILURE", marker=True)
    assert listed(arm(world)) == {
        (label(SEEDS[0]), 1): ("incomplete", "r001", "no_valid_result")}


def test_no_facts_after_an_uncertain_delivery_hold_the_slot_and_a_later_win_is_surplus(
        tmp_path, monkeypatch):
    # No judgment, no summary and no facts: the start may have reached the worker.
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome=None, facts=False)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    row = arm(world)
    assert (only_slot(row), row["covered"], row["wins"], row["surplus_attempts"]) == (
        "incomplete", 0, 0, 1)
    assert listed(row) == {(label(SEEDS[0]), 1): ("incomplete", "r001", "facts_missing")}


def test_facts_that_arrive_later_never_change_a_published_report(tmp_path, monkeypatch):
    world = one_slot(tmp_path, monkeypatch)
    first = world.run(SEEDS[0], outcome="WIN", marker=True, facts=False)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    found = reported(world)
    published = write_report(tmp_path / "first", found.results(), found.outcomes(),
                             found.secrets)
    before = {path.name: path.read_bytes() for path in published.iterdir()}
    row = arm(world)
    assert listed(row) == {(label(SEEDS[0]), 1): ("uncovered", first, "facts_missing")}
    world.arrive(first)
    again = reported(world)
    with pytest.raises(ValueError, match="^RESULTS_OUTPUT_EXISTS$"):
        write_report(published, again.results(), again.outcomes(), again.secrets)
    assert {path.name: path.read_bytes() for path in published.iterdir()} == before
    # A report to a new output is a revision: the same first attempt closes the slot, and
    # the later WIN is still surplus.
    write_report(tmp_path / "revision", again.results(), again.outcomes(), again.secrets)
    row = arm(world)
    assert (only_slot(row), row["wins"], row["surplus_attempts"]) == ("covered", 1, 1)


@pytest.mark.parametrize(("part", "why"), [("record", "private_record_missing"),
                                           ("seed", "seed_unavailable")])
def test_a_run_that_can_t_be_placed_protects_every_slot_it_could_have_closed(
        tmp_path, monkeypatch, part, why):
    world = planned(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    lost = world.run(SEEDS[1], outcome="WIN", marker=True)
    lose(world, lost, part)
    world.run(SEEDS[2], outcome="GAME_LOSS", marker=True)
    row = arm(world)
    # S01's slot closed before the lost run, so its WIN stays covered; every other could
    # have been the lost run's, S03's loss, closed after it, included.
    assert row["slots"] == slots(covered=1, unresolved=3)
    assert (row["covered"], row["wins"]) == (1, 1) and (label(SEEDS[0]), 1) not in listed(row)
    assert row["win_count_range"] == {"low": 1, "high": 4, "planned": 4, "rates": [0.25, 1.0]}
    assert set(listed(row).values()) == {("unresolved", lost, "unassignable")}
    assert reported(world).results().get("unassignable_attempts") == [
        {"run_id": lost, "reason": why}]


def test_an_unreadable_private_record_protects_its_slot_from_a_later_covered_win(
        tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch, STUDY, panel=PANEL[:1])
    damaged = world.run(SEEDS[0], "guide", outcome="WIN", marker=True)
    (world.root / "runs" / f"{damaged}.json").write_text('{"seed_ref": ')
    world.run(SEEDS[0], "guide", outcome="WIN", marker=True)
    world.run(SEEDS[0], "rules-only", outcome="WIN", marker=True)
    try:
        found = reported(world)
        results = found.results()
    except ValueError:
        # The record's damage must never stop the report, nor reach its output.
        raise AssertionError("no report for a panel with an unreadable record") from None
    row = arm(world)
    assert (only_slot(row), row["covered"], row["wins"]) == ("unresolved", 0, 0)
    assert listed(row) == {(label(SEEDS[0]), 1): ("unresolved", damaged, "unassignable")}
    assert row["unresolved_slots"][0]["reason"] == "private_record_unreadable"
    assert results["unassignable_attempts"] == [
        {"run_id": damaged, "reason": "private_record_unreadable"}]
    (paired,) = results["paired_differences"]
    assert paired["matched_pairs"] == 0
    page = (write_report(tmp_path / "report", results, found.outcomes(), found.secrets)
            / "index.html").read_text()
    assert "Fixed-panel win counts" in page and "private_record_unreadable" in page


def test_a_run_fitting_two_conditions_protects_its_own_slot_in_each(tmp_path, monkeypatch):
    twins = [*ARM, Condition(name="white", agent="heuristic", stake="WHITE",
                             harness_commit=COMMIT)]
    world = planned(tmp_path, monkeypatch, conditions=twins)
    world.run(SEEDS[0], outcome="WIN", marker=True, pair=None)
    results = reported(world).results()
    for row in results["conditions"]:
        assert listed(Row(row)) == {
            (label(SEEDS[0]), 1): ("unresolved", "r001", "unassignable")}
        assert row["covered"] == 0
    assert results.get("unassignable_attempts") == [
        {"run_id": "r001", "reason": "condition_ambiguous"}]


def test_the_ledger_s_proof_of_another_launch_outranks_a_lost_record(tmp_path, monkeypatch):
    world = one_slot(tmp_path, monkeypatch)
    lost = world.run(SEEDS[0], outcome="WIN", marker=True, config="configs/other.yaml")
    lose(world, lost, "record")
    results = reported(world).results()
    assert results.get("unassignable_attempts") == []
    assert results["unplanned_runs"] == [{"run_id": lost, "reason": "condition_not_in_plan"}]
    assert only_slot(arm(world)) == "open"


@pytest.mark.parametrize("order", [("GAME_LOSS", "WIN"), ("WIN", "GAME_LOSS")])
def test_a_later_attempt_is_never_a_later_replicate_whichever_comes_first(
        tmp_path, monkeypatch, order):
    # A second replicate and a relaunch of the first look the same: neither is replicate 2.
    twins = [*ARM, Condition(name="white", agent="heuristic", stake="WHITE",
                             harness_commit=COMMIT)]
    world = planned(tmp_path, monkeypatch, conditions=twins, panel=PANEL[:1], replicates=2)
    first = world.run(SEEDS[0], outcome=order[0], marker=True)
    later = world.run(SEEDS[0], outcome=order[1], marker=True)
    for name in ("guide", "white"):
        for outcome in order:
            world.run(SEEDS[0], name, outcome=outcome, marker=True)
    row, results = arm(world), reported(world).results()
    assert row["slots"] == slots(covered=1, unresolved=1)
    assert (row["wins"], row["surplus_attempts"]) == (int(order[0] == "WIN"), 3)
    assert listed(row) == {(label(SEEDS[0]), 2): ("unresolved", later, "unbound_replicate")}
    (paired,) = results["paired_differences"]
    assert paired["matched_pairs"] == 1 and first != later


def test_a_known_first_replicate_beside_unbound_later_attempts(tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch, replicates=2)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    later = world.run(SEEDS[0], outcome="WIN", marker=True)
    world.run(SEEDS[1], outcome="GAME_LOSS", marker=True)
    row = arm(world)
    assert row["slots"] == slots(covered=2, unresolved=1, open=5)
    assert (row["covered"], row["wins"], row["surplus_attempts"]) == (2, 1, 1)
    assert row["win_count_range"] == {"low": 1, "high": 7, "planned": 8, "rates": [0.125, 0.875]}
    assert listed(row) == {(label(SEEDS[0]), 2): ("unresolved", later, "unbound_replicate")}
    codes = {(item["label"], item["replicate"]): item["outcome"]
             for item in reported(world).outcomes()}
    assert (codes[label(SEEDS[0]), 2], codes[label(SEEDS[1]), 2]) == ("unresolved", "missing")


def test_an_attempt_that_may_have_played_keeps_its_slot_whatever_follows(
        tmp_path, monkeypatch):
    found = {}
    for judged in (None, "played"):
        world = one_slot(subdir(tmp_path, judged), monkeypatch)
        world.run(SEEDS[0], outcome="INFRASTRUCTURE_FAILURE", attempt=judged)
        world.run(SEEDS[0], outcome="WIN", marker=True)
        row = arm(world)
        found[judged] = (only_slot(row), row["wins"], row["surplus_attempts"])
    assert found == {None: ("incomplete", 0, 1), "played": ("incomplete", 0, 1)}


def test_either_soul_stop_closes_the_slot_even_when_unplayed(tmp_path, monkeypatch):
    found = {}
    for outcome, reason in (("SOUL_STOP", "SOUL_OFFERED"),
                            ("SOUL_CHECK_UNREADABLE", "SOUL_CHECK_UNREADABLE")):
        world = one_slot(subdir(tmp_path, outcome), monkeypatch)
        world.run(SEEDS[0], outcome=outcome, reason=reason, attempt="unplayed")
        world.run(SEEDS[0], outcome="WIN", marker=True)
        row = arm(world)
        found[outcome] = (only_slot(row), row["wins"], row["surplus_attempts"])
    assert found == {"SOUL_STOP": ("stopped", 0, 1), "SOUL_CHECK_UNREADABLE": ("stopped", 0, 1)}


def test_a_valid_result_without_the_marker_is_uncovered_and_never_a_win(
        tmp_path, monkeypatch):
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="WIN")
    row = arm(world)
    assert (only_slot(row), row["covered"], row["wins"]) == ("uncovered", 0, 0)
    assert (row["win_count_range"]["low"], row["win_count_range"]["high"]) == (0, 1)


def mixed(tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    world.run(SEEDS[1], outcome="GAME_LOSS", marker=True)
    world.run(SEEDS[2], outcome="WIN")
    world.run(SEEDS[3], outcome="SOUL_STOP", reason="SOUL_OFFERED")
    return world


def test_the_range_and_the_counts_over_a_mixed_panel(tmp_path, monkeypatch):
    row = arm(mixed(tmp_path, monkeypatch))
    assert row["slots"] == slots(covered=2, uncovered=1, stopped=1)
    assert (row["covered"], row["wins"], row["coverage"]) == (2, 1, 0.5)
    assert row["win_count_range"] == {"low": 1, "high": 3, "planned": 4, "rates": [0.25, 0.75]}
    assert row["covered_games_win_rate"] == 0.5


def test_a_later_win_after_a_covered_loss_is_surplus_and_every_closed_state_counts(
        tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch)
    # S01's covered loss closes its slot, so the marked WIN after it is surplus, never a win.
    world.run(SEEDS[0], outcome="GAME_LOSS", marker=True)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    world.run(SEEDS[1], outcome="INFRASTRUCTURE_FAILURE", attempt=None)
    world.run(SEEDS[2], outcome="SOUL_STOP", reason="SOUL_OFFERED")
    world.run(SEEDS[3], outcome="WIN")
    row = arm(world)
    assert row["slots"] == slots(covered=1, incomplete=1, stopped=1, uncovered=1)
    assert (row["covered"], row["wins"], row["surplus_attempts"]) == (1, 0, 1)
    assert row["win_count_range"] == {"low": 0, "high": 3, "planned": 4, "rates": [0.0, 0.75]}
    assert row["covered_games_win_rate"] == 0.0


def test_a_policy_report_names_no_pass_rate_over_the_panel(tmp_path, monkeypatch):
    row = arm(mixed(tmp_path, monkeypatch))
    assert not {"valid", "win_rate", "wilson_95", "missing_outcome_bounds"} & set(row)


def test_a_planned_slot_never_attempted_is_open(tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch, replicates=2)
    for seed in SEEDS:
        world.run(seed, outcome="GAME_LOSS", marker=True)
    row = arm(world)
    assert row["slots"] == slots(covered=4, open=4)
    assert row["win_count_range"]["high"] == 4


def test_a_marked_protocol_failure_is_a_covered_loss(tmp_path, monkeypatch):
    world = one_slot(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="AGENT_PROTOCOL_FAILURE", marker=True)
    row = arm(world)
    assert (only_slot(row), row["covered"], row["wins"]) == ("covered", 1, 0)


def test_each_stopped_or_uncovered_slot_is_listed_with_its_attempt_and_evidence(
        tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch)
    offered = world.run(SEEDS[0], outcome="SOUL_STOP", reason="SOUL_OFFERED")
    unwritten = world.run(SEEDS[1], outcome="SOUL_STOP", reason="SOUL_RECEIPT_UNWRITTEN")
    unmarked = world.run(SEEDS[2], outcome="WIN")
    world.run(SEEDS[3], outcome="WIN", marker=True)
    rows = arm(world)["unresolved_slots"]
    measured = {"cost_usd": 0.1, "cost_status": "measured"}
    assert rows == [
        {"label": "S01", "replicate": 1, "state": "stopped", "run_id": offered,
         "reason": "SOUL_OFFERED", "evidence": "durable", **measured},
        {"label": "S02", "replicate": 1, "state": "stopped", "run_id": unwritten,
         "reason": "SOUL_RECEIPT_UNWRITTEN", "evidence": "receipt_unwritten", **measured},
        {"label": "S03", "replicate": 1, "state": "uncovered", "run_id": unmarked,
         "reason": "VERIFIED_ENGINE_TERMINAL", "evidence": "no_marker", **measured}]


def test_a_slot_pairs_only_where_both_conditions_are_covered(tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch, STUDY)
    for name in ("guide", "rules-only"):
        world.run(SEEDS[0], name, outcome="WIN", marker=True)
    world.run(SEEDS[1], "guide", outcome="WIN", marker=True)
    world.run(SEEDS[1], "rules-only", outcome="WIN")
    (paired,) = map(Row, reported(world).results()["paired_differences"])
    assert paired["matched_pairs"] == 1
    assert paired["unpaired"] == {"left": slots(covered=1, open=2),
                                  "right": slots(uncovered=1, open=2)}


def test_per_deck_rows_count_covered_games_and_every_slot_state(tmp_path, monkeypatch):
    panel = [{**item, "deck": "GHOST" if index < 2 else "RED"}
             for index, item in enumerate(PANEL)]
    world = planned(tmp_path, monkeypatch, panel=panel)
    world.run(SEEDS[0], outcome="WIN", marker=True)
    world.run(SEEDS[1], outcome="WIN")
    world.run(SEEDS[2], outcome="SOUL_STOP", reason="SOUL_OFFERED")
    decks = arm(world)["decks"]
    assert decks == {
        "GHOST": {"planned": 2, "attempts": 2, "covered": 1, "wins": 1,
                  **slots(covered=1, uncovered=1)},
        "RED": {"planned": 2, "attempts": 1, "covered": 0, "wins": 0,
                **slots(stopped=1, open=1)}}


def test_an_uncovered_slot_reads_uncovered_and_a_stopped_one_its_stop(tmp_path, monkeypatch):
    world = planned(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="WIN")
    world.run(SEEDS[1], outcome="SOUL_STOP", reason="SOUL_OFFERED")
    world.run(SEEDS[2], outcome="WIN", marker=True)
    codes = {row["label"]: row["outcome"] for row in reported(world).outcomes()}
    assert codes == {"S01": "uncovered", "S02": "soul_stop", "S03": "win", "S04": "missing"}


def test_the_outputs_headline_the_win_count_range_and_call_the_covered_rate_secondary(
        tmp_path, monkeypatch):
    found = reported(mixed(tmp_path, monkeypatch))
    out = write_report(tmp_path / "report", found.results(), found.outcomes(), found.secrets)
    header = next(csv.reader(io.StringIO((out / "conditions.csv").read_text())))
    assert tuple(header) == POLICY_COLUMNS
    page = (out / "index.html").read_text()
    assert [text in page for text in (
        "Fixed-panel win counts", "Slots not covered", "Attempts that can&#x27;t be placed",
        "a secondary rate", "left_unpaired")] == [True] * 5
    assert "<th>win_rate</th>" not in page and "win_rate" not in header


def test_the_per_deck_table_names_each_column_once(tmp_path, monkeypatch):
    found = reported(mixed(tmp_path, monkeypatch))
    page = (write_report(tmp_path / "report", found.results(), found.outcomes(),
                         found.secrets) / "index.html").read_text()
    head = page.split("<caption>Per-deck counts</caption><tr>", 1)[1].split("</tr>", 1)[0]
    assert re.findall(r"<th>(.*?)</th>", head) == [
        "condition", "deck", "planned", "attempts", "wins", *STATES]


def test_without_a_policy_the_marker_changes_nothing(tmp_path, monkeypatch):
    found = {}
    for marked in (True, False):
        world = planned(subdir(tmp_path, marked), monkeypatch, STUDY, policy=None)
        for seed, outcome in zip(SEEDS, ("WIN", "GAME_LOSS", "WIN", "SOUL_STOP"), strict=True):
            world.run(seed, "guide", outcome=outcome, marker=marked and outcome != "SOUL_STOP")
            world.run(seed, "rules-only", outcome="GAME_LOSS", marker=marked)
        results = reported(world).results()
        found[marked] = (results["conditions"], results["paired_differences"],
                         reported(world).outcomes())
    assert found[True] == found[False]
    guide = found[True][0][0]
    assert (guide["valid"], guide["wins"]) == (3, 2)
    assert "win_rate" in guide and "covered" not in guide

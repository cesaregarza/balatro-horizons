"""A Soul stop in the ledger, the run facts and the report: each stop is its own category,
never a valid game, and a report with none reads as it did before the stops existed."""

import json

import pytest
from results_support import SEEDS, World

from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.run_facts import RunFacts, facts_path
from balatro_horizons.results.categories import KNOWN_REASONS, category
from balatro_horizons.results.render import write_report
from balatro_horizons.results.report import Report

# Each stop, with its own reason and with the reason a receipt that isn't durable gives.
STOPS = [("SOUL_STOP", "SOUL_OFFERED", "soul_stop"),
         ("SOUL_CHECK_UNREADABLE", "SOUL_CHECK_UNREADABLE", "soul_check_unreadable"),
         ("SOUL_STOP", "SOUL_RECEIPT_UNWRITTEN", "soul_stop"),
         ("SOUL_CHECK_UNREADABLE", "SOUL_RECEIPT_UNWRITTEN", "soul_check_unreadable")]


def reported(world, tmp_path):
    found = Report(world.data, world.settings, world.plan)
    out = write_report(tmp_path / "report", found.results(), found.outcomes(), found.secrets)
    return found.results(), {path.name: path.read_bytes() for path in out.iterdir()}


@pytest.mark.parametrize(("outcome", "reason", "name"), STOPS)
def test_each_stop_is_its_own_category(outcome, reason, name):
    assert category(outcome, reason).value == name
    # The outcome decides even when the reason was lost.
    assert category(outcome, "unknown").value == name


@pytest.mark.parametrize(("outcome", "reason", "name"), STOPS)
def test_a_stopped_run_is_kept_by_the_ledger_and_its_facts_and_never_a_valid_game(
        tmp_path, monkeypatch, outcome, reason, name):
    # The run facts keep only a known reason; any other is stored as unknown.
    assert reason in KNOWN_REASONS
    world = World(tmp_path, monkeypatch)
    stopped = world.run(SEEDS[0], outcome=outcome, reason=reason)
    world.run(SEEDS[1], outcome="WIN")
    assert Ledger(world.data / "cloud").get(stopped).seeded_summary.outcome == outcome
    facts = RunFacts.model_validate_json(facts_path(world.ledger.root, stopped).read_text())
    assert facts.reason == reason
    results, files = reported(world, tmp_path)
    guide = next(row for row in results["conditions"] if row["name"] == "guide")
    assert (guide["attempts"], guide["valid"], guide["wins"]) == (2, 1, 1)
    assert guide["categories"][name] == 1
    # Both stop columns appear together, in every condition and on the page.
    assert all("soul_stop" in row["categories"] and "soul_check_unreadable" in row["categories"]
               for row in results["conditions"])
    page = next(data for file, data in files.items() if file.endswith(".html"))
    assert b"soul_stop" in page and b"soul_check_unreadable" in page
    # Nothing of the private receipt reaches a public output.
    for data in files.values():
        assert b"soul-trigger" not in data and b'"matched"' not in data
    assert not [path for path in (world.data / "cloud").rglob("*") if "soul" in path.name]


def test_a_report_without_a_stop_shows_no_stop_column(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="WIN")
    results, files = reported(world, tmp_path)
    for row in results["conditions"]:
        assert not {"soul_stop", "soul_check_unreadable"} & set(row["categories"])
    assert not [file for file, data in files.items() if b"soul" in data]


def test_a_slot_whose_only_attempt_stopped_reads_as_its_stop(tmp_path, monkeypatch):
    assert "SOUL_OFFERED" in KNOWN_REASONS
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[0], outcome="SOUL_STOP", reason="SOUL_OFFERED")
    found = Report(world.data, world.settings, world.plan)
    outcomes = json.dumps(found.outcomes())
    assert "soul_stop" in outcomes

import csv
import fcntl
import json
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient
from test_boundary import project

from balatro_horizons.api import create_app
from balatro_horizons.cli import main
from balatro_horizons.config import Limits, ModelConfig
from balatro_horizons.evaluation.batches import cluster_interval, plan_batch, summarize
from balatro_horizons.evaluation.reports import report_batch, scan
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.context.build import context
from balatro_horizons.harness.transport import DirectProvider, ProtocolFailure
from balatro_horizons.review.service import ReviewService
from balatro_horizons.service import RunService


def model(provider):
    return ModelConfig(
        provider=provider,
        model="gpt-5.6-test" if provider == "openai" else "claude-test",
        input_usd_per_million=1,
        output_usd_per_million=2,
        cached_input_usd_per_million=0.1 if provider == "openai" else None,
        cache_write_input_usd_per_million=1.25 if provider == "openai" else None,
        pricing_date="2026-09-14",
    )


def test_AT15_provider_parity():
    ctx = context(project(FakeGame().observe_private()))
    policies = [DirectProvider(model(provider), Limits()) for provider in ("openai", "anthropic")]
    try:
        a, b = [policy.request(ctx, []) for policy in policies]
        assert a["input"][1:] == b["messages"]
        assert a["input"][0]["content"][0]["text"] == b["system"]
        assert [(tool["name"], tool["parameters"]) for tool in a["tools"]] == [
            (tool["name"], tool["input_schema"]) for tool in b["tools"]
        ]
        assert a["parallel_tool_calls"] is False
        assert b["tool_choice"]["disable_parallel_tool_use"] is True
        assert "api_key" not in json.dumps(a) + json.dumps(b)
    finally:
        for policy in policies:
            policy.client.close()


def test_AT15_provider_rejects_multiple_operations():
    ctx = context(project(FakeGame().observe_private()))
    p = DirectProvider(model("openai"), Limits())
    p.request(ctx, [])
    with pytest.raises(ProtocolFailure, match="MULTIPLE_OPERATIONS"):
        p.parse(
            {
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "call_id": f"call_{index}",
                        "name": "calculate",
                        "arguments": '{"expression":"1+1"}',
                    }
                    for index in range(2)
                ],
            }
        )
    p.client.close()
    p = DirectProvider(model("anthropic"), Limits())
    p.request(ctx, [])
    assert p.parse(
        {
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool_abort",
                    "name": "abort_run",
                    "input": {"reason": "test"},
                }
            ],
        }
    )["kind"] == "abort"
    p.client.close()


def attempt(slot, outcome, date, cost=1, branch=False):
    eid = uuid.uuid4().hex
    return {
        "episode_id": eid,
        "manifest": {
            "slot_id": slot,
            "batch_id": "batch",
            "evaluation_eligible": True,
            "created_at": date,
            **({"parent_episode_id": "parent"} if branch else {}),
        },
        "summary": {"outcome": outcome, "cost_usd": cost},
    }


def test_AT19_mixed_status_coverage_and_all_attempt_cost():
    plan = {
        "batch_id": "batch",
        "slots": [
            {"slot_id": str(i), "seed_group": str(i), "agent": "a", "replicate": 0}
            for i in range(5)
        ],
    }
    attempts = [
        attempt("0", "INFRASTRUCTURE_FAILURE", "0"),
        attempt("0", "WIN", "1"),
        attempt("0", "GAME_LOSS", "2"),
        attempt("1", "AGENT_PROTOCOL_FAILURE", "3"),
        attempt("2", "BUDGET_EXHAUSTED", "4"),
        attempt("3", "OPERATOR_ABORT", "5"),
        attempt("4", "WIN", "6", branch=True),
    ]
    r = summarize(plan, attempts)["agents"]["a"]
    assert (r["planned"], r["valid"], r["wins"], r["unresolved"]) == (5, 3, 1, 2)
    assert r["missing_outcome_bounds"] == [0.2, 0.6] and r["win_rate"] == pytest.approx(1 / 3)
    assert r["all_attempt_cost_usd"] == 6
    assert summarize(plan, [])["agents"]["a"]["win_rate"] is None


def test_game_losses_and_non_game_endings_are_separate_in_the_denominator():
    outcomes = ["WIN", "GAME_LOSS", "BUDGET_EXHAUSTED", "AGENT_PROTOCOL_FAILURE", "AGENT_ABORT"]
    plan = {
        "batch_id": "batch",
        "slots": [
            {"slot_id": str(i), "seed_group": str(i), "agent": "a", "replicate": 0}
            for i in range(len(outcomes) + 1)
        ],
    }
    attempts = [attempt(str(i), outcome, str(i)) for i, outcome in enumerate(outcomes)]
    attempts.append(attempt(str(len(outcomes)), "INFRASTRUCTURE_FAILURE", "9"))
    r = summarize(plan, attempts)["agents"]["a"]
    assert (r["valid"], r["wins"], r["game_losses"], r["unresolved"]) == (5, 1, 1, 1)
    assert r["non_game_endings"] == {
        "BUDGET_EXHAUSTED": 1, "AGENT_PROTOCOL_FAILURE": 1, "AGENT_ABORT": 1,
    }
    assert r["wins"] + r["game_losses"] + sum(r["non_game_endings"].values()) == r["valid"]
    # The binary outcome definition is unchanged; the denominator is now labelled.
    assert r["win_rate"] == pytest.approx(1 / 5)


def test_report_table_has_game_loss_and_non_game_ending_columns(store, config, tmp_path):
    plan = plan_batch(store, config, {"seeds": ["S0", "S1"]}, ["heuristic"], replicates=1)
    RunService(store, ReviewService(store)).run_batch(config, plan["batch_id"], offline=True)
    report = report_batch(store, plan["batch_id"], tmp_path / "report")["agents"]["heuristic"]
    with (tmp_path / "report" / "report.csv").open() as stream:
        (row,) = csv.DictReader(stream)
    assert int(row["game_losses"]) == report["game_losses"]
    assert int(row["non_game_endings"]) == sum(report["non_game_endings"].values())
    assert int(row["wins"]) + int(row["game_losses"]) + int(row["non_game_endings"]) == int(row["valid"])


ACCOUNTING = ("attempts", "valid", "wins", "game_losses", "unresolved",
              "non_game_endings", "non_game_attempts")


def one_slot_plan(slots=1):
    return {
        "batch_id": "batch",
        "slots": [
            {"slot_id": str(i), "seed_group": str(i), "agent": "a", "replicate": 0}
            for i in range(slots)
        ],
    }


@pytest.mark.parametrize("outcome", [
    "INFRASTRUCTURE_FAILURE", "OPERATOR_ABORT", "INVALID_EVALUATION", "CAMPAIGN_INTERRUPTED",
])
def test_unresolved_non_game_terminals_are_counted_across_all_attempts(outcome):
    r = summarize(one_slot_plan(), [attempt("0", outcome, "0")])["agents"]["a"]
    assert {key: r.get(key) for key in ACCOUNTING} == {
        "attempts": 1, "valid": 0, "wins": 0, "game_losses": 0, "unresolved": 1,
        "non_game_endings": {}, "non_game_attempts": {outcome: 1},
    }


def test_failed_attempt_before_a_win_is_an_all_attempt_terminal_not_a_slot_ending():
    attempts = [attempt("0", "INFRASTRUCTURE_FAILURE", "0"), attempt("0", "WIN", "1"),
                attempt("0", "RUNNING_PLACEHOLDER", "2")]
    attempts[-1]["summary"] = None  # Still running: not a terminal.
    r = summarize(one_slot_plan(), attempts)["agents"]["a"]
    assert {key: r.get(key) for key in ACCOUNTING} == {
        "attempts": 3, "valid": 1, "wins": 1, "game_losses": 0, "unresolved": 0,
        "non_game_endings": {}, "non_game_attempts": {"INFRASTRUCTURE_FAILURE": 1},
    }


def test_report_csv_counts_non_game_terminals_from_all_attempts(store, tmp_path, monkeypatch):
    from balatro_horizons.evaluation import reports
    from balatro_horizons.storage.journal import atomic_json

    bid = "b" * 32
    plan = {**one_slot_plan(), "batch_id": bid}
    atomic_json(store.root / "batches" / bid / "plan.json", plan)
    aborted = attempt("0", "OPERATOR_ABORT", "0")
    aborted["manifest"]["batch_id"] = bid
    monkeypatch.setattr(reports, "batch_attempts", lambda *_: [aborted])
    monkeypatch.setattr(reports, "reconcile_stop", lambda *_: None)
    report_batch(store, bid, tmp_path / "report")
    with (tmp_path / "report" / "report.csv").open() as stream:
        (row,) = csv.DictReader(stream)
    assert (row.get("valid"), row.get("non_game_endings"), row.get("non_game_attempts")) == (
        "0", "0", "1",
    )


REPORT_EXPOSURE = {"kind": "batch_report", "outcome_seen": True, "model_identity_seen": True}


def three_journal_batch(store, config):
    """Plan two slots and record three readable journals that name the batch: a planned attempt
    the index lists, an indexed episode in a slot the plan lacks, and a planned attempt the index
    leaves out. Return the batch ID and each episode's last event index, in that order."""
    plan = plan_batch(store, config, {"seeds": ["S0", "S1"]}, ["heuristic"], replicates=1)
    first, second = plan["slots"]
    unplanned = {**first, "slot_id": uuid.uuid4().hex}
    last_event = {}
    for slot, notes in ((first, 1), (unplanned, 2), (second, 3)):
        eid = store.create({**slot, "batch_id": plan["batch_id"], "evidence_kind": "SYNTHETIC_TEST",
                            "evaluation_eligible": True, "config": config.public()})
        for note in range(notes):
            store.append(eid, "run_note", {"note": note})
        store.finish(eid, {"outcome": "WIN", "cost_usd": 0})
        last_event[eid] = notes  # The terminal event follows the notes.
    # The last episode stays on disk but leaves the index.
    with sqlite3.connect(store.db) as db:
        db.execute("DELETE FROM episodes WHERE id = ?", (eid,))
    return plan["batch_id"], last_event


def report_exposure(store, eid):
    """The episode's exposure rows, keeping the fields a report view records."""
    rows = ReviewService(store).exposure(eid)["records"]
    return [{key: row.get(key) for key in (*REPORT_EXPOSURE, "max_event_seen")} for row in rows]


def report_app(store, config, tmp_path):
    app = create_app(store.root, config)
    app.state.output_root = tmp_path  # Generated reports go under the test's directory.
    return app


def view_report(client, bid):
    token = client.get("/api/bootstrap").json()["operator_token"]
    return client.get(f"/api/batches/{bid}/report", headers={"X-BH-Operator": token})


def test_each_report_view_records_one_exposure_per_batch_episode(store, config, tmp_path):
    bid, last_event = three_journal_batch(store, config)
    indexed, _, unindexed = last_event
    with TestClient(report_app(store, config, tmp_path)) as client:
        for views in (1, 2):
            response = view_report(client, bid)
            assert response.status_code == 200
            agent = response.json()["agents"]["heuristic"]
            assert agent["attempts"] == 2
            assert {slot["episode_id"] for slot in agent["selected_slots"]} == {indexed, unindexed}
            assert {eid: report_exposure(store, eid) for eid in last_event} == {
                eid: [{**REPORT_EXPOSURE, "max_event_seen": last}] * views
                for eid, last in last_event.items()
            }


def test_cli_report_records_exposure_for_plan_attempts_only(store, config, tmp_path, capsys):
    bid, last_event = three_journal_batch(store, config)
    indexed, unplanned, unindexed = last_event
    argv = ["--data-dir", str(store.root), "report", "--batch-id", bid, "--output", str(tmp_path)]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["agents"]["heuristic"]["attempts"] == 2
    assert {eid: report_exposure(store, eid) for eid in last_event} == {
        indexed: [{**REPORT_EXPOSURE, "max_event_seen": 1}],
        unplanned: [],
        unindexed: [{**REPORT_EXPOSURE, "max_event_seen": 3}],
    }


def test_failed_report_view_records_no_exposure(store, config, tmp_path):
    bid = uuid.uuid4().hex  # This batch has no plan file.
    listed = [
        store.create({"batch_id": bid, "slot_id": uuid.uuid4().hex, "agent": "heuristic",
                      "evidence_kind": "SYNTHETIC_TEST", "evaluation_eligible": True})
        for _ in range(2)
    ]
    with TestClient(report_app(store, config, tmp_path)) as client:
        response = view_report(client, bid)
    assert (response.status_code, response.json()) == (404, {"error": "NOT_FOUND"})
    assert [report_exposure(store, eid) for eid in listed] == [[], []]


def test_report_view_fails_on_unreadable_indexed_only_journal(store, config, tmp_path):
    bid, last_event = three_journal_batch(store, config)
    _, unplanned, _ = last_event
    # A last line cut off before its newline: no reader can verify this journal.
    with (store.episode_path(unplanned) / "events.jsonl").open("a") as stream:
        stream.write('{"schema_version": "1.0"')
    with TestClient(report_app(store, config, tmp_path)) as client:
        response = view_report(client, bid)
    assert (response.status_code, response.json()) == (400, {"error": "TORN_JOURNAL"})
    # The view reads the episode outside the plan after both plan attempts, so a row
    # appended before every read finished would show up here.
    assert {eid: report_exposure(store, eid) for eid in last_event} == dict.fromkeys(last_event, [])


def test_report_view_reads_indexed_only_journal_under_writer_lock(store, config, tmp_path):
    bid, last_event = three_journal_batch(store, config)
    _, unplanned, _ = last_event
    app = report_app(store, config, tmp_path)
    events, held = app.state.store.events, []

    def probed_events(eid):
        if eid == unplanned:
            # flock locks belong to an open file, so a second open in this process can't
            # take the writer lock while the view holds it.
            with (store.episode_path(eid) / ".writer.lock").open("a") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(True)
                else:
                    held.append(False)  # Closing the file releases the probe's lock.
        return events(eid)

    app.state.store.events = probed_events
    with TestClient(app) as client:
        assert view_report(client, bid).status_code == 200
    assert held == [True]


def test_AT20_bootstrap_uses_seed_clusters():
    from balatro_horizons.evaluation.batches import cluster_diagnostic
    assert cluster_interval({"a": [1, 1, 1], "b": [0, 0, 0]}) == [0.0, 1.0]
    assert cluster_interval({"a": [1, 1]}) is None
    assert cluster_interval({"a": [1, 0], "b": [1, 0]}) == [0.5, 0.5]
    assert cluster_diagnostic({"a": [0], "b": [0]})["status"] == "degenerate"
    assert cluster_diagnostic({"a": [1], "b": [1]})["status"] == "degenerate"
    assert cluster_diagnostic({"a": [1], "b": [0]})["status"] == "varying_seed_means"
    assert cluster_diagnostic({"a": [1]})["status"] == "insufficient_seed_clusters"


def test_AT21_export_injected_private_values_rejected():
    for value in [
        {"note": "/root/private/save"},
        {"data": "sk-proj-abcdefghijk123456"},
        {"seed": "secret-game-seed"},
    ]:
        with pytest.raises(ValueError):
            scan(value, ["secret-game-seed"])
    scan({"note": "<script>alert(1)</script>"})  # JSON/text consumers must escape, never execute.


def test_export_allows_public_links_but_rejects_embedded_private_paths():
    scan({"reference": "[Rules](https://example.org/rules) and http://example.org/help"})
    for value in (
        "C:/Users/example/save.dat",
        r"D:\BalatroHorizonsRuntime\private.json",
        "file:///C:/Users/example/save.dat",
        "https://example.org/?file=C:/Users/example/save.dat",
        "embedded sk-" + "synthetic-fixture-" * 4,
        "https://example.org/rules?seed=secret-game-seed",
    ):
        with pytest.raises(ValueError, match="EXPORT_PRIVACY_SCAN_FAILED"):
            scan({"reference": value}, ["secret-game-seed"])

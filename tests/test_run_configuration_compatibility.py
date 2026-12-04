"""Frozen-input inheritance at the current source; no historical code execution."""

import json

from test_budget_continuation import stopped
from test_restore_unfinished import finish, interrupted, request_for

from balatro_horizons.config import Config
from balatro_horizons.evidence.certification import read_checkpoint
from balatro_horizons.harness.context import freeze
from balatro_horizons.service_restore import restore_preview, start_restore
from balatro_horizons.workbench.budget_continuation import budget_preview


def create_parent(h, *, budget=False):
    h.config.environment.deck, h.config.environment.stake = "PLASMA", "ORANGE"
    return stopped(h)[0] if budget else interrupted(h)


def test_current_restore_and_branch_keep_original_inputs_and_parent_bytes(harness):
    h = harness
    parent = create_parent(h)
    original = {path: path.read_bytes() for path in h.store.episode_path(parent, True).rglob("*")
                if path.is_file() and path.name != "spending.json"}
    journal = h.store.episode_path(parent) / "events.jsonl"
    original[journal] = journal.read_bytes()
    protocol_path = h.store.episode_path(parent, True) / "agent-protocol.json"
    frozen = json.loads(original[protocol_path])
    assert "run_configuration" in frozen
    initial_prefix = h.calls[0]["input"][0]
    calls, games = len(h.calls), len(h.games)
    h.config.environment.deck, h.config.environment.stake = "RED", "WHITE"
    plan = restore_preview(h.service(), parent, paid_enabled=True)["plan"]
    assert plan["source_compatibility"] == "same_source"
    assert len(h.calls) == calls and len(h.games) == games and len(h.store.list_episodes()) == 1
    service = h.service()
    child = start_restore(service, parent, request_for(plan), paid_enabled=True)
    finish(service)
    assert h.store.summary(child)["outcome"] == "WIN"
    saved = Config.model_validate(h.store.manifest(child, True)["config"])
    assert (saved.environment.deck, saved.environment.stake) == ("PLASMA", "ORANGE")
    branch = service.branch(saved, child, 0, "agent_continue")
    finish(service)
    assert h.store.summary(branch)["outcome"] == "WIN"
    for eid in (child, branch):
        assert (h.store.episode_path(eid, True) / "agent-protocol.json").read_bytes() == original[protocol_path]
        checkpoint = read_checkpoint(h.store, eid, 0)
        assert freeze.restore_protocol(h.store, checkpoint) == frozen
        assert checkpoint.get("source_compatibility") is None
    assert all(call["input"][0] == initial_prefix for call in h.calls)
    assert "Run configuration:" in initial_prefix["content"][0]["text"]
    assert {path: path.read_bytes() for path in original} == original
    h.native.assert_not_called()


def test_current_budget_child_preserves_pair(harness):
    h = harness
    parent = create_parent(h, budget=True)
    path = h.store.episode_path(parent, True) / "agent-protocol.json"
    original = path.read_bytes()
    before = json.loads(original)
    initial_prefix = h.calls[0]["input"][0]
    service = h.service()
    plan = budget_preview(service, parent, paid_enabled=True)["plan"]
    assert plan["source_compatibility"] == "same_source"
    child = service.continue_budget(
        parent, None, additional_cost=10, expected_head=plan["parent_terminal_hash"],
        expected_plan_hash=plan["plan_hash"], accept_compatible_update=True,
    )
    finish(service)
    assert h.store.summary(child)["outcome"] == "WIN"
    assert path.read_bytes() == original
    after = json.loads((h.store.episode_path(child, True) / "agent-protocol.json").read_text())
    assert "run_configuration" in after
    assert after.get("run_configuration") == before.get("run_configuration")
    assert after["rules_kernel"] == before["rules_kernel"]
    assert all(call["input"][0] == initial_prefix for call in h.calls)
    h.native.assert_not_called()

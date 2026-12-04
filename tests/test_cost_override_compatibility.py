"""A budget child from a compatible source; never execute historical code or native games."""

import json

import pytest
from test_budget_continuation import stopped
from test_restore_unfinished import finish

from balatro_horizons.config import ROOT
from balatro_horizons.evidence import compatibility
from balatro_horizons.evidence.certification import read_checkpoint
from balatro_horizons.evidence.provenance import fingerprint_sources, source_files
from balatro_horizons.harness import decision, runtime
from balatro_horizons.harness.context import freeze
from balatro_horizons.storage.journal import atomic_json, digest
from balatro_horizons.workbench.budget_continuation import budget_preview

PREFIX = "src/balatro_horizons/"


def test_budget_child_from_compatible_source_requires_acceptance_and_keeps_protocol(harness, monkeypatch):
    h = harness
    # Equivalent executor with a different full identity; native/gameplay is mocked.
    sources = source_files(ROOT)
    sources[PREFIX + "service.py"] += b"\n# synthetic historical funding fixture\n"
    old_hash = fingerprint_sources(sources)
    with monkeypatch.context() as old:
        for module in (freeze, runtime, decision):
            old.setattr(module, "implementation_fingerprint", lambda: old_hash)
        parent, _, _, _ = stopped(h)
    monkeypatch.setattr(compatibility, "certified_revision", lambda *_: "1" * 40)
    monkeypatch.setattr(compatibility, "revision_sources", lambda *args: ("1" * 40, sources))
    path = h.store.episode_path(parent, True) / "agent-protocol.json"
    original = path.read_bytes()
    service = h.service()
    response = budget_preview(service, parent, paid_enabled=True)
    assert response["available"], response
    plan = response["plan"]
    assert plan["source_compatibility"] == "compatible_update"
    arguments = {"expected_head": plan["parent_terminal_hash"], "additional_cost": 10,
                 "expected_plan_hash": plan["plan_hash"]}
    calls = len(h.calls)
    with pytest.raises(ValueError, match="RESTORE_COMPATIBILITY_NOT_ACCEPTED"):
        service.continue_budget(parent, None, **arguments)
    assert len(h.store.list_episodes()) == 1 and len(h.calls) == calls
    child = service.continue_budget(parent, None, accept_compatible_update=True, **arguments)
    finish(service)
    assert h.store.summary(child)["outcome"] == "WIN"
    assert path.read_bytes() == original
    proof = json.loads((h.store.episode_path(child, True) / "source-compatibility.json").read_text())
    assert proof["source_revisions"] == {old_hash: "1" * 40}
    checkpoint = read_checkpoint(h.store, child, plan["decision"])
    restored = freeze.restore_protocol(h.store, checkpoint)
    assert restored["implementation_hash"] == old_hash
    assert restored["episode_limits"]["max_episode_cost_usd"] == plan["new_cap_usd"]
    assert proof["budget_protocol_hash"] == digest(restored)
    # Even an internally rehashed child checkpoint cannot change the approved cap.
    restored["episode_limits"]["max_episode_cost_usd"] += 1
    atomic_json(h.store.episode_path(child, True) / "agent-protocol.json", restored)
    checkpoint["agent_protocol"]["hash"] = digest(restored)
    with pytest.raises(ValueError, match="AGENT_PROTOCOL_IMPLEMENTATION_CHANGED"):
        freeze.restore_protocol(h.store, checkpoint)
    h.native.assert_not_called()

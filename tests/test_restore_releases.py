"""Compare actual immutable release source without executing historical code."""

import json

import pytest
from test_budget_continuation import stopped
from test_restore_unfinished import interrupted, request_for

from balatro_horizons.config import ROOT
from balatro_horizons.evidence import compatibility
from balatro_horizons.evidence.provenance import (
    fingerprint_sources,
    native_component_manifest,
    native_implementation_fingerprint,
    source_files,
)
from balatro_horizons.evidence.reuse import revision_sources
from balatro_horizons.harness import decision, runtime
from balatro_horizons.harness.context import freeze
from balatro_horizons.service_restore import restore_preview, start_restore
from balatro_horizons.workbench.budget_continuation import budget_preview

PRE_RECOVERY = "5ad42191e760388e4ebb953bb13c2ebb84a48dae"
SINGLE_RESTORE = "2d31ce02b94df8f465b13724226acdc9bb11ee60"
RESTORE_RELEASE = "bb26f797b69ba42a32f6e0787e8d94b26ae9fadd"
CERTIFIED = "68fe9fa25844eb23836292ab89de0cb594d4a1f2"
# The certified release's full fingerprint, which its runs recorded.
CERTIFIED_SOURCE = "a0f8e2cc5bef01e771c72fc102c3bdaf775792f2a132c7ef8c966ee9545f753a"
INCOMPATIBLE = {"available": False, "reason": "RESTORE_SOURCE_INCOMPATIBLE", "plan": None}


@pytest.fixture
def certified_release(monkeypatch):
    commit, historical = revision_sources(ROOT, CERTIFIED)
    assert fingerprint_sources(historical) == CERTIFIED_SOURCE
    assert native_component_manifest(historical) != native_component_manifest(source_files(ROOT))
    monkeypatch.setattr(compatibility, "certified_revision", lambda *args: commit)


def test_visible_speed_change_requires_a_new_native_fingerprint():
    _, previous = revision_sources(ROOT, RESTORE_RELEASE)
    previous_hash = native_implementation_fingerprint(previous)
    assert previous_hash == "a5662e2530340108571af4e1238f7a691b75dd0b75f9cb2deafd496e11ced3c0"
    assert native_implementation_fingerprint(source_files(ROOT)) != previous_hash


@pytest.mark.parametrize("revision", [PRE_RECOVERY, SINGLE_RESTORE, RESTORE_RELEASE])
@pytest.mark.parametrize("game_kind", ["native", "synthetic"])
def test_old_speed_profile_cannot_migrate_into_current_runtime(monkeypatch, revision, game_kind):
    commit, historical = revision_sources(ROOT, revision)
    source_hash = fingerprint_sources(historical)
    monkeypatch.setattr(compatibility, "certified_revision", lambda *args: commit)
    with pytest.raises(ValueError, match="RESTORE_SOURCE_INCOMPATIBLE"):
        compatibility.prepare_compatibility(
            {source_hash}, {"implementation_hash": source_hash}, game_kind=game_kind,
        )


def test_unreviewed_older_execution_contract_refuses(monkeypatch):
    revision, historical = revision_sources(ROOT, "487d3b0d1ef7ada22d425583fb49870ca654d2ca")
    source_hash = fingerprint_sources(historical)
    monkeypatch.setattr(compatibility, "certified_revision", lambda *args: revision)
    with pytest.raises(ValueError, match="RESTORE_SOURCE_INCOMPATIBLE"):
        compatibility.prepare_compatibility(
            {source_hash}, {"implementation_hash": source_hash}, game_kind="native",
        )


@pytest.mark.parametrize("game_kind", ["native", "synthetic"])
def test_runs_from_the_certified_release_restore_only_with_that_release(
    certified_release, game_kind,
):
    # Runs recorded before the Linux bridge restore only with the release that recorded them.
    with pytest.raises(ValueError, match="^RESTORE_SOURCE_INCOMPATIBLE$"):
        compatibility.prepare_compatibility(
            {CERTIFIED_SOURCE}, {"implementation_hash": CERTIFIED_SOURCE}, game_kind=game_kind,
        )


def parent_at_certified_release(h, monkeypatch, *, budget=False):
    # The run records the certified release's fingerprint, as that release's runs did.
    # Only the recorded hash changes; no historical code runs.
    with monkeypatch.context() as recorded:
        for module in (freeze, runtime, decision):
            recorded.setattr(module, "implementation_fingerprint", lambda: CERTIFIED_SOURCE)
        return stopped(h)[0] if budget else interrupted(h)


def original_episode_bytes(store, parent):
    return {path: path.read_bytes()
            for private in (False, True)
            for path in store.episode_path(parent, private).rglob("*") if path.is_file()}


def recorded_sources(original):
    # Restore reads these hashes: the frozen protocol's and each checkpoint's.
    return {json.loads(data)["implementation_hash"] for path, data in original.items()
            if path.name == "agent-protocol.json" or path.name.startswith("checkpoint-")}


def assert_no_continuation(h, parent, original, calls, games, clients):
    assert (len(h.calls), len(h.games), len(h.clients)) == (calls, games, clients)
    assert len(h.store.list_episodes()) == 1
    assert {path: path.read_bytes() for path in original} == original
    added = original_episode_bytes(h.store, parent).keys() - original.keys()
    assert added <= {
        h.store.episode_path(parent, True) / "restore-admission.lock",
        h.store.episode_path(parent, True) / "budget-admission.lock",
    }
    assert all(path.read_bytes() == b"" for path in added)
    h.native.assert_not_called()


def test_a_certified_release_run_refuses_restore_and_branch_without_side_effects(
    harness, certified_release, monkeypatch,
):
    h = harness
    parent = parent_at_certified_release(h, monkeypatch)
    original = original_episode_bytes(h.store, parent)
    assert recorded_sources(original) == {CERTIFIED_SOURCE}
    calls, games, clients = len(h.calls), len(h.games), len(h.clients)
    preview = restore_preview(h.service(), parent, paid_enabled=True)
    assert preview == {"episode_id": parent, **INCOMPATIBLE}
    request = request_for({"parent_head": h.store.summary(parent)["journal_head"],
                           "plan_hash": "0" * 64})
    with pytest.raises(ValueError, match="^RESTORE_SOURCE_INCOMPATIBLE$"):
        start_restore(h.service(), parent, request, paid_enabled=True)
    with pytest.raises(ValueError, match="^CHECKPOINT_IMPLEMENTATION_CHANGED$"):
        h.service().branch(h.config, parent, 0, "agent_continue")
    assert_no_continuation(h, parent, original, calls, games, clients)


def test_a_certified_release_run_refuses_a_budget_child_without_side_effects(
    harness, certified_release, monkeypatch,
):
    # The budget path needs a cost-exhausted parent, so this run stops at its cap.
    h = harness
    parent = parent_at_certified_release(h, monkeypatch, budget=True)
    original = original_episode_bytes(h.store, parent)
    assert recorded_sources(original) == {CERTIFIED_SOURCE}
    calls, games, clients = len(h.calls), len(h.games), len(h.clients)
    service = h.service()
    preview = budget_preview(service, parent, paid_enabled=True)
    assert preview == {"episode_id": parent, **INCOMPATIBLE}
    with pytest.raises(ValueError, match="^RESTORE_SOURCE_INCOMPATIBLE$"):
        service.continue_budget(
            parent, 10, expected_head=h.store.summary(parent)["journal_head"],
            accept_compatible_update=True,
        )
    assert_no_continuation(h, parent, original, calls, games, clients)

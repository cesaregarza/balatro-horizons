"""Runs recorded before the named terminals restore only across that exact change."""

import pytest

from balatro_horizons.config import ROOT
from balatro_horizons.evidence import compatibility
from balatro_horizons.evidence.execution_identity import execution_manifest
from balatro_horizons.evidence.identity_migrations import (
    MODEL_TABLE_REFUSED,
    MODEL_TABLE_SOURCES,
    MODEL_TABLE_UPGRADES,
    NATIVE_GATE_SOURCE,
    NATIVE_GATE_UPGRADES,
    upgrade_historical_manifest,
)
from balatro_horizons.evidence.provenance import fingerprint_sources, native_component_manifest
from balatro_horizons.evidence.reuse import revision_sources
from balatro_horizons.storage.journal import digest

CERTIFIED = "68fe9fa25844eb23836292ab89de0cb594d4a1f2"
MAIN = "6b95c0c18d262512829a9e0c6fb4e82bd46defcd"
BASE = "239953fe15b44d00052eb7c754edcb6351af9645"
APPROVED_TARGET = "9b7ff86055178641166d029658580402957dd357"
PREFIX = "src/balatro_horizons/"
# Each listed source's full fingerprint over Git's LF bytes.
FINGERPRINTS = {
    CERTIFIED: NATIVE_GATE_SOURCE,
    MAIN: MODEL_TABLE_SOURCES[1],
    BASE: "4f4c28265027af4225e653795aa66cb234b5c1b5934035da6fb4220fc93c235a",
}
MODULES = ["harness/runtime_diagnostics.py", "harness/terminals.py", "service_execution.py"]


@pytest.fixture(params=list(FINGERPRINTS))
def deployed(request, monkeypatch):
    _, sources = revision_sources(ROOT, request.param)
    assert fingerprint_sources(sources) == FINGERPRINTS[request.param]
    monkeypatch.setattr(compatibility, "certified_revision", lambda *_: request.param)
    return request.param, sources


@pytest.fixture
def approved_target(monkeypatch):
    commit, sources = revision_sources(ROOT, APPROVED_TARGET)
    assert commit == APPROVED_TARGET
    # Evaluate the immutable reviewed target without executing historical code.
    monkeypatch.setattr(compatibility, "source_files", lambda _: sources)
    return sources


def changes(before, after):
    return {
        name.removeprefix(PREFIX): (before.get(name), after.get(name))
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name)
    }


def admission(source, model, game_kind="native"):
    protocol = {"implementation_hash": source, "model": model}
    try:
        receipt = compatibility.prepare_compatibility({source}, protocol, game_kind=game_kind)
        compatibility.validate_compatibility(receipt)
    except ValueError as error:
        return str(error)
    return "admitted"


@pytest.fixture(scope="module")
def reviewed_delta():
    """Each changed module's version at the base and at the reviewed target."""
    _, base = revision_sources(ROOT, BASE)
    _, target = revision_sources(ROOT, APPROVED_TARGET)
    return changes(execution_manifest(base), execution_manifest(target))


def test_all_three_sources_are_listed(reviewed_delta):
    assert sorted(reviewed_delta) == MODULES
    unreviewed = digest("unreviewed behavioral edit")
    for commit, source in FINGERPRINTS.items():
        assert fingerprint_sources(revision_sources(ROOT, commit)[1]) == source
        for path, (previous, accepted) in reviewed_delta.items():
            name = PREFIX + path
            assert upgrade_historical_manifest({name: previous}, source)[name] == accepted, commit
            # A version that was never reviewed adopts nothing, even at a listed source.
            assert upgrade_historical_manifest({name: unreviewed}, source)[name] == unreviewed
    for path, (previous, _) in reviewed_delta.items():
        name = PREFIX + path
        assert upgrade_historical_manifest({name: previous}, "unlisted")[name] == previous


@pytest.mark.parametrize("provider", ["anthropic", "openai", "baseline"])
@pytest.mark.parametrize("game_kind", ["native", "synthetic"])
def test_named_terminals_are_the_only_execution_delta_left(
    deployed, approved_target, reviewed_delta, provider, game_kind,
):
    _, sources = deployed
    source = fingerprint_sources(sources)
    after = execution_manifest(approved_target)
    # The earlier groups bring each source to the base's modules; this group adds the rest.
    earlier = {}
    if source in MODEL_TABLE_SOURCES:
        earlier.update(MODEL_TABLE_UPGRADES)
    if source == NATIVE_GATE_SOURCE:
        earlier.update(NATIVE_GATE_UPGRADES)
    assert changes(execution_manifest(sources), after) == {**earlier, **reviewed_delta}
    assert native_component_manifest(sources) == native_component_manifest(approved_target)
    model = None if provider == "baseline" else {"provider": provider}
    assert admission(source, model, game_kind) == "admitted"
    assert execution_manifest(sources, historical=True) == after


@pytest.mark.parametrize("path", MODULES)
@pytest.mark.parametrize("mutation", ["revert", "extra_statement", "missing"])
def test_unreviewed_target_cannot_inherit_named_terminal_approval(
    deployed, approved_target, monkeypatch, path, mutation,
):
    _, sources = deployed
    source = fingerprint_sources(sources)
    assert admission(source, None) == "admitted"
    current = dict(approved_target)
    name = PREFIX + path
    if mutation == "revert":
        current[name] = sources[name]
    elif mutation == "missing":
        current.pop(name)
    else:
        current[name] += b"\nUNREVIEWED_TERMINAL_CHANGE = True\n"
    monkeypatch.setattr(compatibility, "source_files", lambda _: current)
    assert admission(source, None) == "RESTORE_SOURCE_INCOMPATIBLE"


def test_unknown_historical_fingerprint_cannot_use_named_terminal_mapping(
    deployed, approved_target, monkeypatch,
):
    commit, sources = deployed
    altered = {**sources, PREFIX + "config.py": sources[PREFIX + "config.py"] + b"\n# unlisted\n"}
    source = fingerprint_sources(altered)
    monkeypatch.setattr(compatibility, "revision_sources", lambda *_: (commit, altered))
    assert admission(source, None) == "RESTORE_SOURCE_INCOMPATIBLE"


@pytest.mark.parametrize("commit", [CERTIFIED, MAIN])
@pytest.mark.parametrize("game_kind", ["native", "synthetic"])
def test_refused_frozen_model_still_refuses_at_both_model_table_sources(
    approved_target, monkeypatch, commit, game_kind,
):
    monkeypatch.setattr(compatibility, "certified_revision", lambda *_: commit)
    assert MODEL_TABLE_REFUSED
    for provider, model in MODEL_TABLE_REFUSED:
        frozen = {"provider": provider, "model": model}
        assert admission(FINGERPRINTS[commit], frozen, game_kind) == "RESTORE_MODEL_REQUEST_CHANGED"

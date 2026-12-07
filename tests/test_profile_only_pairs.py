"""Synthetic control-flow tests for the profile-only pairs audit; not native evidence."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cloud_support import PAIRS_LOCK, PAIRS_NATIVE, good_audit, profile_hash, three_process_audit

from balatro_horizons.cli import main
from balatro_horizons.config import Config
from balatro_horizons.evidence import stages
from balatro_horizons.evidence.collect import orchestrator, runtime
from balatro_horizons.evidence.profile_pairs import validate_pair_audit
from balatro_horizons.evidence.stages import PROFILE_ONLY_PAIRS
from balatro_horizons.storage.journal import digest

LOCK, NATIVE = PAIRS_LOCK, PAIRS_NATIVE
LOCK_HASH = digest(LOCK)
PAIRS_FILE = "reports/verification/runtime-audit-pairs.json"


class Game:
    def __init__(self, world, environment):
        self.world, self.deck, self.stake = world, environment.deck, environment.stake
        self.lock = LOCK

    def inspect_raw(self):
        deck = self.world.answers.get((self.deck, self.stake), self.deck)
        profile = self.world.profile(self.world.process, self.deck, self.stake)
        return {"deck": deck, "stake": self.stake, "state": "BLIND_SELECT",
                "bh": {"ready": True, "busy": False, "profile": profile}}

    def observe_private(self):
        return {"visible": {"phase": "BLIND_SELECT", "available_action_types": ["select_blind"]}}

    def rules(self):
        return {"rules": {"k": {"name": f"{self.deck}-{self.stake}"}}}

    def wait_ready(self):
        pass

    def close(self):
        pass


class World:
    """Fresh-process fake: `profile(process, deck, stake)` and `answers[(deck, stake)]` = observed deck."""

    def __init__(self, profile=lambda process, deck, stake: {"p": deck + stake}, answers=None):
        self.profile, self.answers, self.process = profile, answers or {}, 0

    def __call__(self, environment, *, reason):
        self.process += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def new_game(self, environment, seed):
        return Game(self, environment)


def linux(**update):
    return Config().model_copy(update={"environment": Config().environment.model_copy(
        update={"platform": "linux", **update})})


def configs(platform="linux"):
    return [SimpleNamespace(environment=linux(deck="RED", stake=stake, platform=platform).environment)
            for stake in ("WHITE", "GOLD")]


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    monkeypatch.setattr(runtime, "native_implementation_fingerprint", lambda: NATIVE)
    monkeypatch.setattr(orchestrator, "native_implementation_fingerprint", lambda: NATIVE)
    monkeypatch.setattr(orchestrator, "lock_digest", lambda _root: LOCK_HASH)
    return tmp_path


def collect(world, functional):
    return orchestrator.collect_profiles_and_functionals(configs(), world, functional)


def never(_session):
    raise AssertionError("functional collection must not be reached")


def pairs_audit(root):
    return json.loads((root / PAIRS_FILE).read_text())


def test_unstable_profile_writes_the_audit_then_exits_and_the_validator_refuses(root):
    world = World(lambda process, deck, stake: {"p": process if deck == "BLUE" else deck + stake})
    with pytest.raises(SystemExit):
        collect(world, never)
    audit = pairs_audit(root)
    assert audit["profile_stable"] == {"BLUE/GOLD": False} and audit["fresh_processes"] == 2
    with pytest.raises(ValueError, match="PROFILE_DRIFT"):
        validate_pair_audit(audit, LOCK_HASH, NATIVE)


def test_a_wrong_observed_deck_writes_no_passing_audit_and_skips_functional_collection(root):
    with pytest.raises(ValueError, match="NATIVE_CONFIGURATION_MISMATCH"):
        collect(World(answers={("BLUE", "GOLD"): "RED"}), never)
    assert not (root / PAIRS_FILE).exists()


def test_red_evidence_is_unchanged_when_the_extra_pairs_are_measured(root, monkeypatch):
    audited, audit_session = [], runtime.audit_session
    monkeypatch.setattr(runtime, "audit_session", lambda configs, *args, **kwargs: (
        audited.append([(c.environment.deck, c.environment.stake) for c in configs])
        or audit_session(configs, *args, **kwargs)))
    _, functional = collect(World(), lambda session: "functional")
    assert functional == "functional"
    assert audited == [[("RED", "WHITE"), ("RED", "GOLD")]] * 2
    for stake in ("WHITE", "GOLD"):
        audit = json.loads((root / f"reports/verification/runtime-audit-{stake}.json").read_text())
        assert audit["profile_hashes"] == [digest({"p": "RED" + stake})] * 2
    assert json.loads((root / "private/rules.json").read_text())["aliases"] == {"red-gold": "k"}
    assert validate_pair_audit(pairs_audit(root), LOCK_HASH, NATIVE) == {
        "BLUE/GOLD": digest({"p": "BLUEGOLD"})}


def edit(path, value):
    def apply(audit):
        target = audit
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value
    return apply


REFUSALS = {
    "not a dict": ("PROFILE_PAIRS_MISMATCH", lambda audit: ["x"]),
    "extra key": ("PROFILE_PAIRS_MISMATCH", edit(["extra"], 1)),
    "other kind": ("PROFILE_PAIRS_MISMATCH", edit(["kind"], "other")),
    "other pairs": ("PROFILE_PAIRS_MISMATCH", edit(["pairs"], [["RED", "WHITE"]])),
    "other checks": ("PROFILE_PAIRS_MISMATCH", edit(["cases", 0, "checks"], ["selected_configuration"])),
    "bad hash": ("PROFILE_PAIRS_MISMATCH", edit(["cases", 0, "profile_hash"], "ABC")),
    "three processes": ("PROFILE_DRIFT", lambda audit: three_process_audit()),
    "extra stable key": ("PROFILE_PAIRS_MISMATCH", edit(["profile_stable", "RED/GOLD"], True)),
    "one process": ("PROFILE_DRIFT", lambda audit: audit.update(fresh_processes=1, cases=audit["cases"][:1])),
    "missing row": ("PROFILE_DRIFT", lambda audit: audit["cases"].pop() and None),
    "duplicate row": ("PROFILE_DRIFT", edit(["cases", 1, "process"], 1)),
    "observed deck": ("PROFILE_DRIFT", edit(["cases", 0, "observed_deck"], "RED")),
    "phase": ("PROFILE_DRIFT", edit(["cases", 1, "phase"], "SHOP")),
    "processes disagree": ("PROFILE_DRIFT", edit(["cases", 1, "profile_hash"], profile_hash("b"))),
    "unstable flag": ("PROFILE_DRIFT", edit(["profile_stable", "BLUE/GOLD"], False)),
    "stale lock": ("STALE_PROFILE_EVIDENCE", edit(["environment_hash"], "0" * 64)),
    "stale native": ("STALE_PROFILE_EVIDENCE", edit(["native_implementation_hash"], "other")),
}


def test_the_good_audit_returns_each_listed_profile():
    assert validate_pair_audit(good_audit(), LOCK_HASH, NATIVE) == {"BLUE/GOLD": profile_hash("a")}


@pytest.mark.parametrize(("code", "mutate"), REFUSALS.values(), ids=REFUSALS)
def test_validator_refuses_each_mutation_with_its_code(code, mutate):
    audit = good_audit()
    audit = mutate(audit) or audit
    with pytest.raises(ValueError, match=code):
        validate_pair_audit(audit, LOCK_HASH, NATIVE)


def resume_callers(root):
    smoke = linux()
    return {
        "functional": lambda: orchestrator.collect(from_stage="functional collection", session_factory=World(),
                                                   root=root),
        "actions": lambda: orchestrator._resume_actions(root, smoke, smoke, World(), "episode"),
        "certification": lambda: orchestrator._resume_certification(root, smoke, World()),
    }


@pytest.mark.parametrize("problem", ["missing", "stale lock", "unstable flag", "other pairs", "stale native"])
@pytest.mark.parametrize("caller", ["functional", "actions", "certification"])
def test_resume_refuses_before_any_session_opens(root, monkeypatch, caller, problem):
    monkeypatch.setattr(orchestrator, "implementation_fingerprint", lambda: "source")
    monkeypatch.setattr(orchestrator, "load_config", lambda path: linux())
    for stake in ("WHITE", "GOLD"):
        (root / "reports/verification").mkdir(parents=True, exist_ok=True)
        (root / f"reports/verification/runtime-audit-{stake}.json").write_text(
            json.dumps({"environment_hash": LOCK_HASH, "profile_stable": True}))
    audit = good_audit()
    if problem == "stale native":
        monkeypatch.setattr(orchestrator, "native_implementation_fingerprint", lambda: "changed")
    elif problem != "missing":
        REFUSALS[problem][1](audit)
    if problem != "missing":
        (root / PAIRS_FILE).write_text(json.dumps(audit))
    caller = resume_callers(root)[caller]
    monkeypatch.setattr(World, "__call__", lambda *a, **k: pytest.fail("a session was opened"))
    with pytest.raises(ValueError, match="PRIOR_PROFILE_COLLECTION_INVALID"):
        caller()


def test_a_windows_resume_with_red_audits_alone_reaches_the_functional_stage(root, monkeypatch):
    monkeypatch.setattr(orchestrator, "implementation_fingerprint", lambda: "source")
    monkeypatch.setattr(orchestrator, "load_config", lambda path: linux(platform="windows"))
    (root / "reports/verification").mkdir(parents=True)
    for stake in ("WHITE", "GOLD"):
        (root / f"reports/verification/runtime-audit-{stake}.json").write_text(
            json.dumps({"environment_hash": LOCK_HASH, "profile_stable": True}))
    monkeypatch.setattr(orchestrator, "_collect_functional_stage", Mock(side_effect=KeyError("reached")))
    with pytest.raises(KeyError, match="reached"):
        orchestrator.collect(from_stage="functional collection", session_factory=World(), root=root)
    assert not (root / PAIRS_FILE).exists()


def test_the_linux_plan_row_counts_the_extra_pairs_and_the_cold_total(capsys):
    row = stages.plan(platform="linux")["stages"][0]
    assert (row["launches"], row["game_resets"]) == (2, 2 * (2 + len(PROFILE_ONLY_PAIRS))) == (2, 6)
    assert "runtime-audit-pairs.json" in row["artifact"]
    assert stages.plan(platform="linux")["expected_game_resets"] == 24
    assert main(["evidence", "plan", "--platform", "linux"]) == 0
    assert json.loads(capsys.readouterr().out) == stages.plan(platform="linux")

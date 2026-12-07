"""Synthetic control-flow tests for the profile-only pairs audit; not native evidence."""

import json
from types import SimpleNamespace

import pytest

from balatro_horizons.config import Config
from balatro_horizons.evidence import stages
from balatro_horizons.evidence.collect import orchestrator, runtime
from balatro_horizons.evidence.configurations import CHECKS
from balatro_horizons.evidence.profile_pairs import KIND, validate_pair_audit
from balatro_horizons.evidence.stages import PROFILE_ONLY_PAIRS
from balatro_horizons.storage.journal import digest

LOCK, NATIVE = {"lock": "synthetic"}, "n" * 8
LOCK_HASH = digest(LOCK)
PAIRS_FILE = "reports/verification/runtime-audit-pairs.json"


def profile_hash(tag):
    return digest({"profile": tag})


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


def configs():
    return [SimpleNamespace(environment=Config().environment.model_copy(update={"deck": "RED", "stake": stake}))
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


def test_red_evidence_is_unchanged_when_the_extra_pairs_are_measured(root):
    _, functional = collect(World(), lambda session: "functional")
    assert functional == "functional"
    for stake in ("WHITE", "GOLD"):
        audit = json.loads((root / f"reports/verification/runtime-audit-{stake}.json").read_text())
        assert audit["profile_hashes"] == [digest({"p": "RED" + stake})] * 2
    assert json.loads((root / "private/rules.json").read_text())["aliases"] == {"red-gold": "k"}
    assert validate_pair_audit(pairs_audit(root), LOCK_HASH, NATIVE) == {
        "BLUE/GOLD": digest({"p": "BLUEGOLD"})}


def good_audit():
    row = {"deck": "BLUE", "stake": "GOLD", "observed_deck": "BLUE", "observed_stake": "GOLD",
           "phase": "BLIND_SELECT", "checks": CHECKS, "profile_hash": profile_hash("a")}
    return {"schema_version": 1, "kind": KIND, "fresh_processes": 2, "environment_hash": LOCK_HASH,
            "native_implementation_hash": NATIVE, "pairs": [["BLUE", "GOLD"]],
            "cases": [{"process": 1, **row}, {"process": 2, **row}], "profile_stable": {"BLUE/GOLD": True}}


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
    smoke = SimpleNamespace(environment=None)
    return {
        "functional": lambda: orchestrator.collect(from_stage="functional collection", session_factory=World(),
                                                   root=root),
        "actions": lambda: orchestrator._resume_actions(root, None, smoke, World(), "episode"),
        "certification": lambda: orchestrator._resume_certification(root, smoke, World()),
    }


@pytest.mark.parametrize("problem", ["missing", "stale lock", "unstable flag", "other pairs", "stale native"])
@pytest.mark.parametrize("caller", ["functional", "actions", "certification"])
def test_resume_refuses_before_any_session_opens(root, monkeypatch, caller, problem):
    monkeypatch.setattr(orchestrator, "implementation_fingerprint", lambda: "source")
    monkeypatch.setattr(orchestrator, "load_config", lambda path: Config())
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


def test_the_plan_row_counts_the_extra_pairs_and_the_cold_total():
    row = stages.plan()["stages"][0]
    assert (row["launches"], row["game_resets"]) == (2, 2 * (2 + len(PROFILE_ONLY_PAIRS))) == (2, 6)
    assert "runtime-audit-pairs.json" in row["artifact"]
    assert stages.plan()["expected_game_resets"] == 24

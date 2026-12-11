"""The study policy's coverage: a fresh checked game's attestation, and the public marker
homecoming writes from it only when it names what the controller launched.

The runs are offline, on the heuristic agent and the fake game with an engine part, as in
test_soul_stop_run. A checked game records its policy before its first observation, or
ends there; with the controller's run ID, one the check read clean to a valid result is
attested, and its summary holds the attestation's digest once the write completed. A game
that stopped, ran unwrapped or without a run ID, or whose attestation didn't complete, gives
no marker, and a checked game cut short is never restored.
"""

import json
import os
import pathlib
import shutil
import stat
from types import SimpleNamespace

import pytest
from cloud_support import FakeClock, described, packed, store_members
from seeded_support import engine_part, seed_file
from test_soul_stop_run import SENTINEL, SOUL, Engine, opened_path, run

from balatro_horizons.cloud import stores
from balatro_horizons.cloud.run_facts import load_facts, read_facts, record_facts
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.money import BudgetExhausted
from balatro_horizons.harness.runtime import Runner
from balatro_horizons.results.categories import Category, category
from balatro_horizons.storage.journal import Store, digest
from balatro_horizons.workbench.restoration import prepare_restore

POLICY = "no-soul-v1"
RUN = "r1"
# The two private records, by the names the harness gives them.
STUDY_RECORD, ATTESTATION = "soul-policy.json", "soul-coverage.json"


@pytest.fixture
def engine(monkeypatch):
    """test_soul_stop_run's engine part, on every private observation of the fake game."""
    found, original = Engine(), FakeGame.observe_private
    monkeypatch.setattr(FakeGame, "observe_private",
                        lambda game: {**original(game), "raw_engine": found.part(game)})
    return found


def studied(tmp_path, *extra, run_id=RUN, check=True, code=0):
    """Run one game into tmp_path/store, checked under `run_id` unless it is None or the
    game is unchecked; its episode ID and both its folders."""
    named = ["--soul-run-id", run_id] if run_id is not None and check else []
    assert run(tmp_path, *extra, *named, check=check) == code
    store = tmp_path / "store"
    (listed,) = Store(store).list_episodes()
    eid = listed["episode_id"]
    return eid, store / "public_runs" / eid, store / "private_runs" / eid


def observations(store, eid):
    return sum(event["type"] == "observation" for event in Store(store).events(eid))


def fail_write(monkeypatch, name, step):
    """Make the private `name` fail at its create, with an error that is or isn't an
    OSError, at its own sync once its whole text is written, or at its folder's sync, which
    every later sync of the folder then meets too."""
    opening, syncing = pathlib.Path.open, os.fsync

    def open_(path, *arguments, **options):
        if path.name == name and step == "create":
            raise OSError("no space")
        if path.name == name and step == "other":
            raise RuntimeError("not an OSError")
        return opening(path, *arguments, **options)

    def fsync(descriptor):
        named, folder = opened_path(descriptor), stat.S_ISDIR(os.fstat(descriptor).st_mode)
        if step == "file" and not folder and named.endswith("/" + name):
            raise OSError("sync failed")
        if step == "folder" and folder and "private_runs" in named and (
                pathlib.Path(named) / name).exists():
            raise OSError("sync failed")
        return syncing(descriptor)

    monkeypatch.setattr(pathlib.Path, "open", open_)
    monkeypatch.setattr(os, "fsync", fsync)


def test_a_clean_checked_game_records_its_policy_and_is_attested(tmp_path, engine):
    eid, _, private = studied(tmp_path)
    assert json.loads((private / STUDY_RECORD).read_text()) == {
        "check": "soul-check-v1", "policy": POLICY}
    assert json.loads((private / ATTESTATION).read_text()) == {
        "schema": "soul-coverage-v1", "check": "soul-check-v1", "policy": POLICY,
        "run_id": RUN, "episode_id": eid,
        "observations": observations(tmp_path / "store", eid)}
    # The completion: the digest of exactly what was written.
    assert Store(tmp_path / "store").summary(eid).get("soul_coverage") == digest(
        json.loads((private / ATTESTATION).read_text()))


def test_without_a_run_id_the_game_is_checked_but_never_attested(tmp_path, engine):
    eid, _, private = studied(tmp_path, run_id=None)
    assert (private / STUDY_RECORD).exists() and not (private / ATTESTATION).exists()
    assert "soul_coverage" not in Store(tmp_path / "store").summary(eid)


def test_an_unwrapped_game_leaves_neither_record(tmp_path, engine):
    eid, _, private = studied(tmp_path, check=False)
    assert not (private / STUDY_RECORD).exists() and not (private / ATTESTATION).exists()
    assert "soul_coverage" not in Store(tmp_path / "store").summary(eid)


@pytest.mark.parametrize("at", [0, 2, "terminal"])
def test_a_stopped_game_is_never_attested(tmp_path, engine, at):
    engine.soul_at.add(at)
    eid, _, private = studied(tmp_path)
    assert Store(tmp_path / "store").summary(eid)["outcome"] == "SOUL_STOP"
    assert not (private / ATTESTATION).exists()


def test_a_run_id_without_the_check_is_refused(tmp_path, engine, capsys):
    assert run(tmp_path, "--soul-run-id", RUN, check=False) == 1
    assert json.loads(capsys.readouterr().err) == {"error": "SOUL_RUN_ID_NEEDS_CHECK"}


@pytest.mark.parametrize("step", ["create", "other", "file", "folder"])
def test_an_attestation_that_can_t_be_written_leaves_the_result_and_no_coverage(
        tmp_path, engine, monkeypatch, step):
    fail_write(monkeypatch, ATTESTATION, step)
    eid, _, private = studied(tmp_path)
    summary = Store(tmp_path / "store").summary(eid)
    # Never a failure a batch retries: a retry would be a later attempt.
    assert summary["outcome"] == "WIN" and "soul_coverage" not in summary
    if step in ("create", "other"):
        assert not (private / ATTESTATION).exists()
        return
    # A sync failed after the whole attestation was on disk. It stays where it is, nothing
    # cleans it up, and it still matches the launch; without the completion it gives no
    # marker. The import itself syncs as usual.
    assert json.loads((private / ATTESTATION).read_text())["episode_id"] == eid
    monkeypatch.undo()
    assert marker(tmp_path, eid) is None


@pytest.mark.parametrize("step", ["create", "other", "file", "folder"])
def test_a_policy_record_that_can_t_be_written_ends_the_game_before_it_plays(
        tmp_path, engine, monkeypatch, step):
    fail_write(monkeypatch, STUDY_RECORD, step)
    boundary = tmp_path / "boundary"
    eid, _, private = studied(tmp_path, "--seed-file", seed_file(tmp_path, [SENTINEL]),
                              "--slot", 0, "--boundary-file", boundary, code=1)
    store = Store(tmp_path / "store")
    summary = store.summary(eid)
    assert (summary["outcome"], summary["reason"]) == (
        "INFRASTRUCTURE_FAILURE", "SOUL_POLICY_UNWRITTEN")
    assert category(summary["outcome"], summary["reason"]) == Category.SETUP
    # Nothing was observed, checkpointed, decided, asked of a provider or done, so the
    # seed's boundary was never marked and the attempt is unplayed.
    assert [event["type"] for event in store.events(eid)] == ["episode_start", "terminal"]
    assert engine.seen == 0 and not boundary.exists()
    assert (summary["committed_actions"], summary["provider_calls"], summary["cost_usd"]) == (
        0, 0, 0)
    assert not (private / ATTESTATION).exists()
    # A restore is refused before any game starts: by the record a failed sync left behind,
    # or else because no observation was ever made to restore from.
    refusal = ("RESTORE_STUDY_UNSUPPORTED" if step in ("file", "folder")
               else "RESTORE_CHECKPOINT_MISSING")
    with pytest.raises(ValueError, match=f"^{refusal}$"):
        prepare_restore(store, eid, paid_enabled=False)


def interrupted(monkeypatch, at):
    """End the game at observation `at` with an error, as a failed worker would."""
    original = Runner._decision

    def deciding(self, observation):
        if observation.observation_id == at:
            raise RuntimeError("worker lost")
        return original(self, observation)

    monkeypatch.setattr(Runner, "_decision", deciding)


@pytest.mark.parametrize("check", [True, False])
def test_a_checked_game_cut_short_is_never_restored(tmp_path, engine, monkeypatch, check):
    interrupted(monkeypatch, 2)
    # A failed game exits 1, as any infrastructure failure does.
    eid, _, private = studied(tmp_path, check=check, code=1)
    store = Store(tmp_path / "store")
    assert store.summary(eid)["outcome"] == "INFRASTRUCTURE_FAILURE"
    assert not (private / ATTESTATION).exists()
    if check:
        with pytest.raises(ValueError, match="^RESTORE_STUDY_UNSUPPORTED$"):
            prepare_restore(store, eid, paid_enabled=False)
    else:
        # An unchecked game restores as before.
        prepare_restore(store, eid, paid_enabled=False)


def imported(tmp_path, eid, run_id=RUN):
    """Pack the episode as the worker does and import it as `run_id`'s private store."""
    archive = packed(store_members(tmp_path / "store", eid))
    copied = tmp_path / f"{run_id}.tar.gz"
    copied.write_bytes(archive)
    ledger = tmp_path / "ledger"
    outcome = stores.import_store(copied, ledger, run_id, SimpleNamespace(**described(archive)),
                                  FakeClock(), private=True)
    assert outcome[0] == "imported"
    return ledger, ledger / "stores" / run_id


def facts(store, eid, run_id, policy=None):
    """The run's facts, read for a record that carries `policy`."""
    try:
        return read_facts(store, eid, run_id, None, policy)
    except TypeError:
        raise AssertionError("the facts take no study policy") from None


def marker(tmp_path, eid, run_id=RUN, policy=POLICY):
    """The public marker the facts of `eid`, imported as `run_id`, carry, as a dict."""
    _, store = imported(tmp_path, eid, run_id)
    found = getattr(facts(store, eid, run_id, policy), "soul_check", None)
    return None if found is None else found.model_dump()


def test_homecoming_marks_a_game_whose_attestation_names_the_launch(tmp_path, engine):
    eid, _, _ = studied(tmp_path)
    assert marker(tmp_path, eid) == {
        "check": "soul-check-v1", "policy": POLICY,
        "observations": observations(tmp_path / "store", eid)}


def test_the_marker_holds_no_seed_or_private_path_and_is_absent_without_a_policy(
        tmp_path, engine):
    eid, _, _ = studied(tmp_path)
    ledger, store = imported(tmp_path, eid)
    try:
        record_facts(ledger, store, eid, RUN, (SENTINEL, "0" * 32), None, POLICY)
    except TypeError:
        raise AssertionError("the facts take no study policy") from None
    written = (ledger / "facts" / f"{RUN}.json").read_bytes()
    assert getattr(load_facts(ledger, RUN), "soul_check", None) is not None
    assert SENTINEL.encode() not in written and b"private" not in written
    assert b"soul_check" not in facts(store, eid, RUN).model_dump_json().encode()


def test_the_policy_requested_but_the_wrapper_left_off_gives_no_marker(tmp_path, engine):
    # The ledger asked for the policy; the worker ran the game unwrapped to a terminal.
    eid, _, _ = studied(tmp_path, check=False)
    assert marker(tmp_path, eid) is None


@pytest.mark.parametrize("case", ["no policy launched", "another run of the batch",
                                  "no run id", "stopped"])
def test_an_attestation_that_doesn_t_fit_the_launch_gives_no_marker(tmp_path, engine, case):
    if case == "stopped":
        engine.soul_at.add("terminal")
    eid, _, _ = studied(tmp_path, run_id=None if case == "no run id" else RUN)
    if case == "no policy launched":
        assert marker(tmp_path, eid, policy=None) is None
    elif case == "another run of the batch":
        # The store comes home as r2, a later attempt; its attestation names r1.
        assert marker(tmp_path, eid, run_id="r2") is None
    else:
        assert marker(tmp_path, eid) is None


def rewrite(path, change):
    """Rewrite a written store file, as a store tampered with on the worker would be."""
    path.chmod(0o600)
    path.write_text(json.dumps(change(json.loads(path.read_text()))))


@pytest.mark.parametrize("change", [
    lambda found: {**found, "schema": "soul-coverage-v2"},
    lambda found: {**found, "observations": found["observations"] - 1},
    lambda found: {**found, "observations": True},
    lambda found: {**found, "extra": 1},
], ids=["schema", "count", "count as bool", "extra key"])
def test_an_altered_attestation_gives_no_marker(tmp_path, engine, change):
    eid, _, private = studied(tmp_path)
    rewrite(private / ATTESTATION, change)
    assert marker(tmp_path, eid) is None


def test_an_attestation_copied_from_another_episode_gives_no_marker(tmp_path, engine):
    source, _, _ = studied(tmp_path)
    shutil.move(tmp_path / "store", tmp_path / "first")
    eid, _, private = studied(tmp_path, check=False)
    shutil.copy(tmp_path / "first" / "private_runs" / source / ATTESTATION, private)
    assert marker(tmp_path, eid) is None and source != eid


def test_a_restored_episode_never_carries_the_marker(tmp_path, engine):
    eid, public, _ = studied(tmp_path)
    rewrite(public / "manifest.json", lambda found: {**found, "parent_episode_id": "0" * 32})
    assert marker(tmp_path, eid) is None


class Offering:
    """A game whose first observation reads clean and whose second offers The Soul."""

    def __init__(self):
        self.seen = 0

    def observe_private(self):
        self.seen += 1
        part = engine_part("SHOP", SENTINEL)
        if self.seen == 2:
            part["consumables"] = {"cards": [SOUL]}
        return {"raw_engine": part}


def test_the_check_s_game_attests_nothing_once_it_stopped():
    from balatro_horizons.harness import soul

    try:
        game = soul.SoulGame(Offering(), POLICY, RUN)
    except TypeError:
        raise AssertionError("the check's game takes no policy or run ID") from None
    game.observe_private()
    assert game.attestation("e1")["observations"] == 1
    with pytest.raises(soul.SoulStop):
        game.observe_private()
    assert game.attestation("e1") is None


def ending(monkeypatch, outcome, at=2):
    """End the game at observation `at`, once the check has read it, as the agent's failure
    or abort, or the action budget, would."""
    original = Runner._decision

    def deciding(self, observation):
        if observation.observation_id != at:
            return original(self, observation)
        if outcome == "BUDGET_EXHAUSTED":
            raise BudgetExhausted("GAME_ACTION_LIMIT")
        return None, outcome

    monkeypatch.setattr(Runner, "_decision", deciding)


@pytest.mark.parametrize("outcome", ["AGENT_PROTOCOL_FAILURE", "AGENT_ABORT",
                                     "BUDGET_EXHAUSTED"])
def test_a_valid_result_the_check_read_to_is_attested(tmp_path, engine, monkeypatch, outcome):
    ending(monkeypatch, outcome)
    eid, _, private = studied(tmp_path)
    assert Store(tmp_path / "store").summary(eid)["outcome"] == outcome
    # Observations 0 to 2, the one the game ended at included, each read by the check.
    journal = observations(tmp_path / "store", eid)
    assert journal == engine.seen == 3
    assert (private / ATTESTATION).exists()
    assert json.loads((private / ATTESTATION).read_text())["observations"] == journal


def test_a_budget_spent_before_any_observation_is_never_attested(tmp_path, engine, monkeypatch):
    def spent(self, decision):
        raise BudgetExhausted("GAME_ACTION_LIMIT")

    monkeypatch.setattr(Runner, "_observe_decision", spent)
    eid, _, private = studied(tmp_path)
    assert Store(tmp_path / "store").summary(eid)["outcome"] == "BUDGET_EXHAUSTED"
    assert observations(tmp_path / "store", eid) == engine.seen == 0
    assert (private / STUDY_RECORD).exists() and not (private / ATTESTATION).exists()


def test_the_attested_results_are_the_results_valid_games():
    from balatro_horizons.evaluation.batches import VALID
    from balatro_horizons.harness import terminals

    assert getattr(terminals, "VALID_GAME_OUTCOMES", None) == VALID

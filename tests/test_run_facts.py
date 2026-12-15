"""A seeded run's import records its facts in a file of their own beside the ledger: its
reason when it is a known code, the model the provider served, the digest of the public
config it froze, its knowledge condition and its protocol version. The file is created whole
or not at all and never rewritten, a failed write never fails the import, and the ledger's
row stays as an earlier release reads it."""

import json
import logging
import os
import tempfile

import pytest
from cloud_support import packed, store_members
from seeded_support import SEEDS, private_record
from test_cloud_seeded_privacy import finish, seeded_running

from balatro_horizons.cloud import run_facts
from balatro_horizons.cloud.ledger import ModelRun
from balatro_horizons.cloud.run_facts import RunFacts, load_facts, trusted, write_facts
from balatro_horizons.config import Config
from balatro_horizons.harness.baselines import Baseline
from balatro_horizons.harness.context.freeze import freeze_protocol
from balatro_horizons.storage.journal import Store, digest

EPISODE = "e7" * 16
CONFIG = {"benchmark": {"objective": "native_run_win", "target_ante": 8},
          "skills": "balatro-guide-v1", "deck": "PLASMA", "stake": "GOLD"}


def archive(reason="LOCAL_CONTEXT_LIMIT", outcome="INFRASTRUCTURE_FAILURE",
            models=("fixture-model-1",), config=CONFIG, version="agent-protocol-v1",
            attested=None, completed=True):
    """One episode's files as the worker packs them, with a frozen config, a protocol and
    one provider response per model, and with an `attested` count, the check's attestation
    for r1 with that count and, when `completed`, its digest in the summary, or that string
    in its place."""
    with tempfile.TemporaryDirectory() as directory:
        store = Store(directory)
        manifest = {"evidence_kind": "SYNTHETIC_TEST"} | ({} if config is None else
                                                          {"config": config})
        store.create(manifest, {"seed": "stand-in"}, eid=EPISODE)
        if version is not None:
            store.private_json(EPISODE, "agent-protocol.json", {"version": version})
        store.append(EPISODE, "observation", {"observation_id": 1})
        completion = {}
        if attested is not None:
            attestation = {
                "schema": "soul-coverage-v1", "check": "soul-check-v1", "policy": "no-soul-v1",
                "run_id": "r1", "episode_id": EPISODE, "observations": attested}
            store.private_json(EPISODE, "soul-coverage.json", attestation)
            if completed:
                completion = {"soul_coverage": digest(attestation) if completed is True
                              else completed}
        for model in models:
            store.append(EPISODE, "provider_response", {"body": {"model": model}},
                         actor="agent")
        store.finish(EPISODE, {"episode_id": EPISODE, "outcome": outcome, "reason": reason,
                               **completion})
        return packed(store_members(directory, EPISODE))


REQUESTED = "fixture-model-1"


def imported(tmp_path, data, requested=REQUESTED):
    """The run imported with `data`, as a run whose record requested `requested` (none for a
    heuristic run). Either may be a function of the seed reference, called once it's bound."""
    cloud, root, controller = seeded_running(tmp_path)
    ref = private_record(root, "r1").seed_ref
    data, requested = (value(ref) if callable(value) else value for value in (data, requested))
    if requested is not None:
        game = cloud.game("r1")
        game.model_run = ModelRun(agent="luna6", model=requested, max_episode_cost_usd=1.0,
                                  max_batch_cost_usd=5.0)
        cloud.ledger.save_game(game)
    finish(cloud, controller, data)
    controller.supervise()
    return cloud, root, cloud.game("r1")


def test_a_seeded_import_writes_the_run_s_facts_beside_the_ledger(tmp_path):
    cloud, root, record = imported(tmp_path, archive())
    assert record.store_import == "imported"
    path = cloud.root / "facts" / "r1.json"
    assert json.loads(path.read_text()) == {
        "run_id": "r1", "reason": "LOCAL_CONTEXT_LIMIT", "served_model": "fixture-model-1",
        "config_digest": digest(CONFIG), "knowledge_condition": "balatro-guide-v1",
        "protocol_version": "agent-protocol-v1"}
    assert load_facts(cloud.root, "r1") == RunFacts.model_validate_json(path.read_text())
    text = path.read_text()
    for private in (SEEDS[0], private_record(root, "r1").seed_ref, EPISODE, str(root)):
        assert private not in text
    # The game's record keeps the typed summary's fields, and no more.
    row = json.loads((cloud.root / "games" / "r1.json").read_text())["seeded_summary"]
    assert set(row) == {"outcome", "ante", "rounds", "actions"}
    assert sorted(os.listdir(path.parent)) == ["r1.json"]


@pytest.mark.parametrize(("requested", "models", "served"), [
    ("a-1", (), "none"),
    ("a-1", ("a-1", "a-1"), "a-1"),
    ("a-1", ("a-1-2000-01-01",), "a-1-2000-01-01"),
    ("a-1", ("a-1-20000101",), "a-1-20000101"),
    ("a-1", ("a-1", "a-1-2000-01-01"), "mixed"),
    ("a-1", ("b-2",), "different"),
    ("a-1", ("a-1", "b-2"), "different"),
    ("a-1", ("a-1-20001399",), "different"),
    ("a-1", ("a-1-2000-13-01",), "different"),
    ("a-1", ("a-1x",), "different"),
    # Real dates in a form that isn't a snapshot suffix.
    ("a-1", ("a-1x20000101",), "different"),
    ("a-1", ("a-1-2000-0101",), "different"),
    # An untrusted ID outweighs a response that names none, in either order.
    ("a-1", ("b-2", "not an id!"), "different"),
    ("a-1", ("not an id!", "b-2"), "different"),
    (None, ("a-1",), "different"),
], ids=["no-response", "requested", "dashed-snapshot", "compact-snapshot", "two-trusted",
        "untrusted", "one-untrusted", "not-a-date", "no-such-month", "longer-name",
        "other-separator", "half-dashed", "untrusted-then-nameless", "nameless-then-untrusted",
        "heuristic"])
def test_the_facts_keep_a_served_id_only_in_a_trusted_form(tmp_path, requested, models,
                                                            served):
    cloud, _, _ = imported(tmp_path, archive(models=models), requested)
    text = (cloud.root / "facts" / "r1.json").read_text()
    assert json.loads(text)["served_model"] == served
    # An untrusted ID's own text is nowhere in the file.
    for model in models:
        if trusted(requested, model) == "different":
            assert model not in text


@pytest.mark.parametrize(("version", "kept"), [
    ("agent-protocol-v1", "agent-protocol-v1"),
    ("agent-protocol-v9", "different"),
    ("Not A Version!", "different"),
    (7, "unknown"),
    (None, "unknown"),
], ids=["known", "foreign", "not-version-shaped", "not-a-string", "absent"])
def test_the_facts_keep_only_a_protocol_version_the_harness_writes(tmp_path, version, kept):
    cloud, _, _ = imported(tmp_path, archive(version=version))
    text = (cloud.root / "facts" / "r1.json").read_text()
    assert json.loads(text)["protocol_version"] == kept
    if kept == "different":
        assert version not in text


def test_the_known_protocol_versions_are_the_one_the_harness_freezes():
    frozen = freeze_protocol(Config(), Baseline("heuristic"), {})
    assert run_facts.PROTOCOL_VERSIONS == {frozen["version"]}


def response(payload):
    return {"type": "provider_response", "payload": payload}


@pytest.mark.parametrize("events", [
    [response({"body": {"model": "a-1"}}), response({"body": {}})],
    [response({"body": {"model": "a-1"}}), response({"body": {"model": "not an id"}})],
    [response({"body": {"model": "a-1"}}), response(["not", "a", "dict"])],
    [response({"body": "not a dict"})],
], ids=["one-without-id", "one-bad-id", "payload-not-dict", "body-not-dict"])
def test_a_response_without_a_valid_model_id_makes_the_served_model_unknown(events):
    assert run_facts.served([{"type": "observation", "payload": {}}, *events],
                            "a-1") == "unknown"


def test_the_facts_folder_is_synced_once_the_name_is_linked(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(run_facts, "sync_directory", lambda directory: synced.append(
        (directory, sorted(os.listdir(directory)))))
    write_facts(tmp_path, RunFacts(run_id="r1", reason="AGENT_ABORT"))
    assert synced == [(tmp_path / "facts", ["r1.json"])]


def test_the_knowledge_condition_is_one_a_config_can_name_or_unknown():
    assert run_facts.KNOWLEDGE == {"balatro-guide-v1", "none"}
    for condition in (*run_facts.KNOWLEDGE, "unknown"):
        assert RunFacts(run_id="r1", knowledge_condition=condition).knowledge_condition == (
            condition)
    with pytest.raises(ValueError, match="RUN_FACTS_KNOWLEDGE_UNKNOWN"):
        RunFacts(run_id="r1", knowledge_condition="some-other-guide")


def test_a_proxy_refusal_is_kept_as_the_reason(tmp_path):
    cloud, _, _ = imported(tmp_path, archive(reason="MODEL_REQUEST_UNSUPPORTED"))
    assert load_facts(cloud.root, "r1").reason == "MODEL_REQUEST_UNSUPPORTED"


@pytest.mark.parametrize("reason", ["SOMETHING_NEW_ENTIRELY", "not a code"])
def test_a_reason_outside_the_known_codes_is_stored_as_unknown_and_never_as_given(
        tmp_path, reason):
    cloud, _, _ = imported(tmp_path, archive(reason=reason))
    assert load_facts(cloud.root, "r1").reason == "unknown"
    assert reason not in (cloud.root / "facts" / "r1.json").read_text()


def test_what_the_run_didn_t_record_reads_unknown(tmp_path):
    cloud, _, _ = imported(tmp_path, archive(config=None, version=None,
                                              models=("not a model id!",)))
    facts = load_facts(cloud.root, "r1")
    assert (facts.config_digest, facts.knowledge_condition, facts.protocol_version,
            facts.served_model) == ("unknown",) * 4


def test_a_run_imported_before_facts_has_none_and_reads_unknown(tmp_path):
    assert load_facts(tmp_path, "r1") is None
    assert RunFacts(run_id="r1").model_dump() == {
        "run_id": "r1", "reason": "unknown", "served_model": "unknown",
        "config_digest": "unknown", "knowledge_condition": "unknown",
        "protocol_version": "unknown"}
    with pytest.raises(ValueError):
        RunFacts(run_id="r1", reason="NOT_A_KNOWN_CODE")


@pytest.mark.parametrize("failing", ["link", "write", "read"])
def test_a_failed_facts_write_keeps_the_import_and_names_the_warning(
        tmp_path, monkeypatch, caplog, failing):
    def failed(*arguments, **options):
        raise OSError("stand-in")

    # A crash once the temporary file exists, before its bytes, or at the link.
    stand_in = {"link": (run_facts.os, "link"), "write": (run_facts, "canonical_json"),
                "read": (run_facts, "read_facts")}[failing]
    monkeypatch.setattr(*stand_in, failed)
    with caplog.at_level(logging.WARNING, logger=run_facts.__name__):
        cloud, _, record = imported(tmp_path, archive())
    assert record.store_import == "imported" and record.seeded_summary.outcome == (
        "INFRASTRUCTURE_FAILURE")
    assert "RUN_FACTS_UNWRITTEN r1" in caplog.text
    facts = cloud.root / "facts"
    # Nothing at the final name, and no temporary file left behind.
    assert not facts.exists() or os.listdir(facts) == []


@pytest.mark.parametrize("planted", ["seed", "seed-lower", "seed-ref"])
def test_facts_that_hold_the_run_s_seed_or_its_reference_are_never_written(
        tmp_path, caplog, planted):
    def model(ref):
        planting = {"seed": SEEDS[0], "seed-lower": SEEDS[0].lower(), "seed-ref": ref}[planted]
        return f"fixture-{planting}"

    # A requested model holding it is the one form the served ID is kept in.
    with caplog.at_level(logging.WARNING, logger=run_facts.__name__):
        cloud, root, record = imported(tmp_path, lambda ref: archive(models=(model(ref),)),
                                       model)
    assert record.store_import == "imported" and record.seeded_summary is not None
    assert load_facts(cloud.root, "r1") is None
    assert not (cloud.root / "facts").exists() or os.listdir(cloud.root / "facts") == []
    assert "RUN_FACTS_UNWRITTEN r1" in caplog.text


def test_an_unreadable_seed_binding_writes_no_facts_and_logs_neither_seed_nor_ref(
        tmp_path, monkeypatch, caplog):
    from balatro_horizons.cloud import homecoming

    def unreadable(root, ref):
        raise ValueError(f"{root}/refs/{ref}.json {SEEDS[0]}")

    monkeypatch.setattr(homecoming, "bound_seed", unreadable)
    with caplog.at_level(logging.DEBUG):
        cloud, root, record = imported(tmp_path, archive())
    assert record.store_import == "imported" and record.seeded_summary is not None
    assert record.seeded_summary.model_dump(exclude_none=True) == {}
    assert load_facts(cloud.root, "r1") is None
    assert "RUN_FACTS_UNWRITTEN r1" in caplog.text
    ref = private_record(root, "r1").seed_ref
    assert SEEDS[0] not in caplog.text and ref not in caplog.text


def test_a_facts_file_is_never_rewritten(tmp_path):
    write_facts(tmp_path, RunFacts(run_id="r1", reason="AGENT_ABORT"))
    before = (tmp_path / "facts" / "r1.json").read_bytes()
    write_facts(tmp_path, RunFacts(run_id="r1", reason="GAME_ACTION_LIMIT"))
    assert (tmp_path / "facts" / "r1.json").read_bytes() == before
    assert os.listdir(tmp_path / "facts") == ["r1.json"]


def test_an_ordinary_import_writes_no_facts(tmp_path):
    from cloud_support import EPISODE_ARCHIVE, Cloud
    from seeded_support import settings_of

    cloud = Cloud(tmp_path / "data" / "cloud", settings=settings_of(infrastructure_budget_usd=1.0))
    controller = cloud.controller(channel=None)
    assert controller.launch("r1")["outcome"] == "launched"
    controller.tick()
    record, game = cloud.ledger.get("r1"), cloud.game("r1")
    game.grace_from = cloud.clock()
    cloud.ledger.save_game(game)
    record.move("running", game.grace_from)
    cloud.ledger.save(record)
    finish(cloud, controller, EPISODE_ARCHIVE)
    controller.supervise()
    assert cloud.game("r1").store_import == "imported"
    assert not (cloud.root / "facts").exists()


def launched_under(cloud, policy):
    """Give r1's game the study policy, as its launch would have."""
    game = cloud.game("r1")
    try:
        game.soul_check = policy
    except ValueError:
        raise AssertionError("a game's record takes no study policy") from None
    cloud.ledger.save_game(game)


@pytest.mark.parametrize(("policy", "outcome", "count", "marked"), [
    ("no-soul-v1", "WIN", 1, True),
    # An agent's failure is a valid game, so the loss it is can be covered.
    ("no-soul-v1", "AGENT_PROTOCOL_FAILURE", 1, True),
    pytest.param(None, "WIN", 1, False, id="no policy launched"),
    # One observation, so a count of True would equal the journal's 1.
    pytest.param("no-soul-v1", "WIN", True, False, id="count as bool"),
    # An attestation beside a stop, as one copied in would be, marks nothing.
    pytest.param("no-soul-v1", "SOUL_STOP", 1, False, id="stopped")])
def test_homecoming_marks_an_attested_game_only_when_its_record_carries_the_policy(
        tmp_path, policy, outcome, count, marked):
    cloud, root, controller = seeded_running(tmp_path)
    launched_under(cloud, policy)
    finish(cloud, controller, archive(reason="VERIFIED_ENGINE_TERMINAL", outcome=outcome,
                                      attested=count))
    controller.supervise()
    found = json.loads((cloud.root / "facts" / "r1.json").read_text())
    expected = {"check": "soul-check-v1", "policy": "no-soul-v1", "observations": 1}
    assert found.get("soul_check") == (expected if marked else None)


@pytest.mark.parametrize("completed", [False, digest({"observations": 1})],
                         ids=["no completion", "another attestation's completion"])
def test_homecoming_marks_nothing_without_the_attestation_s_own_completion(
        tmp_path, completed):
    # The attestation matches the launch; only the runner's completion is missing or wrong.
    cloud, root, controller = seeded_running(tmp_path)
    launched_under(cloud, "no-soul-v1")
    finish(cloud, controller, archive(reason="VERIFIED_ENGINE_TERMINAL", outcome="WIN",
                                      attested=1, completed=completed))
    controller.supervise()
    found = json.loads((cloud.root / "facts" / "r1.json").read_text())
    assert found.get("soul_check") is None and found["reason"] == "VERIFIED_ENGINE_TERMINAL"

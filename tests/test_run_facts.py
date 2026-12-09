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
from balatro_horizons.cloud.run_facts import RunFacts, load_facts, write_facts
from balatro_horizons.storage.journal import Store, digest

EPISODE = "e7" * 16
CONFIG = {"benchmark": {"objective": "native_run_win", "target_ante": 8},
          "skills": "balatro-guide-v1", "deck": "PLASMA", "stake": "GOLD"}


def archive(reason="LOCAL_CONTEXT_LIMIT", outcome="INFRASTRUCTURE_FAILURE",
            models=("fixture-model-1",), config=CONFIG, version="agent-protocol-v1"):
    """One episode's files as the worker packs them, with a frozen config, a protocol and
    one provider response per model."""
    with tempfile.TemporaryDirectory() as directory:
        store = Store(directory)
        manifest = {"evidence_kind": "SYNTHETIC_TEST"} | ({} if config is None else
                                                          {"config": config})
        store.create(manifest, {"seed": "stand-in"}, eid=EPISODE)
        if version is not None:
            store.private_json(EPISODE, "agent-protocol.json", {"version": version})
        store.append(EPISODE, "observation", {"observation_id": 1})
        for model in models:
            store.append(EPISODE, "provider_response", {"body": {"model": model}},
                         actor="agent")
        store.finish(EPISODE, {"episode_id": EPISODE, "outcome": outcome, "reason": reason})
        return packed(store_members(directory, EPISODE))


def imported(tmp_path, data):
    """The run imported with `data`, or with what `data(seed_ref)` gives once it's bound."""
    cloud, root, controller = seeded_running(tmp_path)
    if callable(data):
        data = data(private_record(root, "r1").seed_ref)
    finish(cloud, controller, data)
    controller.supervise()
    return cloud, root, cloud.ledger.get("r1")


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
    # The ledger's row keeps the fields an earlier release reads, and no more.
    row = json.loads((cloud.root / "runs" / "r1.json").read_text())["seeded_summary"]
    assert set(row) == {"outcome", "ante", "rounds", "actions"}
    assert sorted(os.listdir(path.parent)) == ["r1.json"]


@pytest.mark.parametrize(("models", "served"), [((), "none"), (("a-1", "a-1"), "a-1"),
                                                (("a-1", "b-2"), "mixed")],
                         ids=["no-response", "one-model", "two-models"])
def test_the_served_model_is_the_one_every_response_named(tmp_path, models, served):
    cloud, _, _ = imported(tmp_path, archive(models=models))
    facts = load_facts(cloud.root, "r1")
    assert facts is not None, "no facts written"
    assert facts.served_model == served


def response(payload):
    return {"type": "provider_response", "payload": payload}


@pytest.mark.parametrize("events", [
    [response({"body": {"model": "a-1"}}), response({"body": {}})],
    [response({"body": {"model": "a-1"}}), response({"body": {"model": "not an id"}})],
    [response({"body": {"model": "a-1"}}), response(["not", "a", "dict"])],
    [response({"body": "not a dict"})],
], ids=["one-without-id", "one-bad-id", "payload-not-dict", "body-not-dict"])
def test_a_response_without_a_valid_model_id_makes_the_served_model_unknown(events):
    assert run_facts.served([{"type": "observation", "payload": {}}, *events]) == "unknown"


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
    def served(ref):
        model = {"seed": SEEDS[0], "seed-lower": SEEDS[0].lower(), "seed-ref": ref}[planted]
        return archive(models=(f"fixture-{model}",))

    with caplog.at_level(logging.WARNING, logger=run_facts.__name__):
        cloud, root, record = imported(tmp_path, served)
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
    record = cloud.ledger.get("r1")
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)
    finish(cloud, controller, EPISODE_ARCHIVE)
    controller.supervise()
    assert cloud.ledger.get("r1").store_import == "imported"
    assert not (cloud.root / "facts").exists()

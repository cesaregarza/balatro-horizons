"""The study view and the dashboard's Study tab: the view counts exactly as the report does and
is published whole or not at all, and the dashboard serves only its typed projection, with
live fields, without ever opening the private root. Made-up seeds only."""

import ast
import csv
import io
import json
import os
import re
import statistics
import sys
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from cloud_support import cloud_settings
from fastapi.testclient import TestClient
from results_support import COMMIT, SEEDS, Clean, World
from test_launch_pair_run import bh

from balatro_horizons.api import create_app, routes_study
from balatro_horizons.cloud import durable
from balatro_horizons.cloud.ledger import (
    GAME_FIELDS,
    GameRecord,
    ModelSpend,
    RunRecord,
    WorkerStatus,
    legacy_game,
)
from balatro_horizons.config import ROOT, Config
from balatro_horizons.results.plan import Condition, make_plan
from balatro_horizons.results.report import HEADLINE_KEYS, Report, report, view
from balatro_horizons.results.view import envelope_path, publish, read_envelope

POLICY = "no-soul-v1"
STUDY = [Condition(name=name, agent="player", config=f"configs/study1-{name}.yaml",
                   stake="GOLD", harness_commit=COMMIT, max_episode_cost_usd=1.0,
                   max_batch_cost_usd=2.0) for name in ("guide", "rules-only")]
PANEL = [{"seed": seed, "deck": "RED", "role": "primary"} for seed in SEEDS]
NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
EVERY = 300
SENTINEL = "sentinel-text-that-must-never-appear"


def studied(tmp_path, monkeypatch, replicates=1):
    return World(tmp_path, monkeypatch, STUDY, replicates, inputs=PANEL, policy=POLICY)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Every slot state across two conditions, a surplus win and an unplaceable attempt."""
    world = studied(tmp_path, monkeypatch)
    world.run(SEEDS[0], "guide", "WIN", marker=True)                          # covered
    world.run(SEEDS[0], "guide", "WIN", marker=True)                          # surplus
    world.run(SEEDS[1], "guide", "WIN")                                       # uncovered
    world.run(SEEDS[2], "guide", "SOUL_STOP", reason="SOUL_OFFERED")          # stopped
    world.run(SEEDS[0], "rules-only", "INFRASTRUCTURE_FAILURE")               # incomplete
    world.run(SEEDS[1], "rules-only", "GAME_LOSS", marker=True)               # covered
    lost = world.run(SEEDS[2], "rules-only", "WIN", marker=True)              # unplaceable
    (world.root / "runs" / f"{lost}.json").unlink()
    return world


def written(world, now=NOW):
    return view(world.data, world.settings, world.plan["plan_id"], now, EVERY)


def envelope(world):
    return read_envelope(world.data, world.plan["plan_id"])


def run_ids(world):
    return [f"r{index:03d}" for index in range(1, world.count + 1)]


def by_slot(projection):
    return {(slot.condition, slot.label, slot.replicate): slot for slot in projection.slots}


# The writer.

def test_the_view_counts_exactly_as_the_report_does(world, tmp_path):
    out = report(world.data, world.settings, world.plan["plan_id"], tmp_path / "out")
    written(world)
    projection = envelope(world).projection
    reported = json.loads((out / "results.json").read_text())["conditions"]
    for mine, theirs in zip(projection.conditions, reported, strict=True):
        found = mine.model_dump()
        assert {key: found[key] for key in HEADLINE_KEYS if key != "win_count_range"} == {
            key: theirs[key] for key in HEADLINE_KEYS if key != "win_count_range"}
        assert (found["win_count_range"]["low"], found["win_count_range"]["high"]) == (
            theirs["win_count_range"]["low"], theirs["win_count_range"]["high"])
        assert found["rounds_reached"] == theirs["secondary"]["rounds_reached"]
        states = [slot.state for slot in projection.slots if slot.condition == mine.name]
        assert {state: states.count(state) for state in found["slots"]} == found["slots"]
    codes = {(row["condition"], row["label"], int(row["replicate"])): row["outcome"]
             for row in csv.DictReader(io.StringIO((out / "seeds.csv").read_text()))}
    assert {key: slot.outcome for key, slot in by_slot(projection).items()} == codes
    assert {(slot.condition, slot.state) for slot in projection.slots} >= {
        ("guide", "covered"), ("guide", "uncovered"), ("guide", "stopped"), ("guide", "open"),
        ("rules-only", "incomplete"), ("rules-only", "covered"), ("rules-only", "unresolved")}


def test_spend_prices_measured_attempts_surplus_included_and_groups_by_model(
        tmp_path, monkeypatch):
    world = studied(tmp_path, monkeypatch)
    world.run(SEEDS[0], "guide", "WIN", marker=True, settled=0.1, spend=0.3)       # ordinary
    world.run(SEEDS[0], "guide", "GAME_LOSS", marker=True, settled=0.2, spend=0.6)  # surplus
    world.run(SEEDS[1], "guide", "WIN", marker=True, settled=0.1, spend=0.5,
              spend_record={"final": False})                                    # unmeasured
    # Settled without a start: priced like any attempt, so the chart's unit is the priced
    # attempt, not the played game.
    world.run(SEEDS[2], "guide", None, start_sent=False, settled=0.02, spend=0.0)
    # A smaller priced sample under the other condition, pooled with guide's in a shared group.
    world.run(SEEDS[3], "rules-only", "GAME_LOSS", marker=True, settled=0.1, spend=0.1)
    written(world)
    projection = envelope(world).projection
    guide = next(item for item in projection.conditions if item.name == "guide")
    paid = [0.4, 0.8, 0.02]
    expected = {"attempts": 4, "priced": 3, "total_usd": sum(paid),
                "mean_usd": statistics.fmean(paid), "median_usd": 0.4, "min_usd": 0.02,
                "max_usd": 0.8, "stdev_usd": statistics.pstdev(paid), "model_usd": 0.9,
                "infrastructure_usd": 0.32, "actions": 80, "model_usd_per_action": 0.9 / 80}
    # The report rounds to six places (compare.number).
    assert guide.spend.model_dump() == pytest.approx(expected, abs=1e-6)
    # The caption's value is the reporter's own sum over the same priced attempts.
    assert guide.measured_attempt_cost_usd == pytest.approx(guide.spend.total_usd)
    found = Report(world.data, world.settings, world.plan)
    groups = {}
    for condition in world.plan["conditions"]:
        key = condition["model"], found.settings(condition)["reasoning_effort"]
        groups.setdefault(key, []).append(condition["name"])
    assert [(item.model, item.reasoning_effort, item.conditions)
            for item in projection.models] == [(*key, names) for key, names in groups.items()]
    # A group's spend is over all its attempts pooled, never a sum or mean of its conditions'.
    together = next(item for item in projection.models if "guide" in item.conditions)
    pooled = paid + ([0.2] if "rules-only" in together.conditions else [])
    assert (together.spend.priced, together.spend.mean_usd, together.spend.stdev_usd) == (
        len(pooled), pytest.approx(statistics.fmean(pooled), abs=1e-6),
        pytest.approx(statistics.pstdev(pooled), abs=1e-6))


def test_spend_takes_the_workers_settled_cost_and_the_games_model_spend(
        tmp_path, monkeypatch):
    world = studied(tmp_path, monkeypatch)
    world.run(SEEDS[0], "guide", "WIN", marker=True, settled=0.1, spend=0.3)
    split(world, "r001", "w-sentinel")
    worker = world.ledger.get("w-sentinel")
    worker.settled_usd = 0.25
    world.ledger.save(worker)
    written(world)
    guide = next(item for item in envelope(world).projection.conditions if item.name == "guide")
    assert (guide.spend.priced, guide.spend.infrastructure_usd, guide.spend.model_usd,
            guide.spend.total_usd, guide.spend.actions) == (
        1, pytest.approx(0.25), pytest.approx(0.3), pytest.approx(0.55), 40)


@pytest.mark.parametrize(("model", "effort"), [
    ("Provider Model (preview) é" + "x" * 300, "extra high"), ("m", "7")])
def test_any_model_and_effort_the_config_admits_publishes_and_reads_back(world, model, effort):
    found = Report(world.data, world.settings, world.plan)
    projection, links = found.view(NOW, EVERY)
    projection["models"][0] |= {"model": model, "reasoning_effort": effort}
    publish(world.data, projection, links, found.secrets)
    shown = envelope(world).projection.models[0]
    assert (shown.model, shown.reasoning_effort) == (model, effort)


def test_each_slot_lists_its_attempts_and_the_crosswalk_keys_each_by_the_full_slot(world):
    written(world)
    found = envelope(world)
    first = by_slot(found.projection)["guide", "S01", 1]
    assert [(item.attempt, item.category, item.ante, item.rounds, item.closed, item.surplus)
            for item in first.attempts] == [(1, "win", 8, 3, True, False),
                                             (2, "win", 8, 3, False, True)]
    assert (first.deck, first.role) == ("RED", "primary")
    assert by_slot(found.projection)["guide", "S04", 1].attempts == []
    assert {link.key: link.run_id for link in found.crosswalk.links} == {
        ("guide", "S01", 1, 1): "r001", ("guide", "S01", 1, 2): "r002",
        ("guide", "S02", 1, 1): "r003", ("guide", "S03", 1, 1): "r004",
        ("rules-only", "S01", 1, 1): "r005", ("rules-only", "S02", 1, 1): "r006"}
    # The unplaceable attempt is the plan's unknown bucket: counted once, under no condition.
    assert found.projection.unassignable_attempts == 1
    assert "r007" not in {link.run_id for link in found.crosswalk.links}
    # Live fields are added per read, never stored.
    assert '"live"' not in envelope_path(world.data, world.plan["plan_id"]).read_text()


def test_a_plan_without_a_study_policy_has_no_view(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, STUDY, 1, inputs=PANEL)
    with pytest.raises(ValueError, match="RESULTS_VIEW_NEEDS_STUDY_POLICY"):
        written(world)


@pytest.mark.parametrize(("planted", "code"), [
    ("seed", "RESULTS_VIEW_PRIVACY_SCAN_FAILED"), ("ref", "RESULTS_VIEW_PRIVACY_SCAN_FAILED"),
    ("salt", "RESULTS_VIEW_PRIVACY_SCAN_FAILED"), ("repeated", "RESULTS_VIEW_KEY_REPEATED")])
def test_a_view_holding_a_seed_ref_or_salt_or_a_repeated_key_is_refused_and_writes_nothing(
        world, planted, code):
    before = written(world).read_bytes()
    found = Report(world.data, world.settings, world.plan)
    projection, links = found.view(NOW + timedelta(minutes=5), EVERY)
    # Each where its shape fits a typed field: the salt is 64 hex digits, like a commitment.
    if planted == "salt":
        projection["commitment"] = projection["commitment"] | {"value": found.salt.hex()}
    elif planted == "repeated":
        links.append(links[0] | {"run_id": "r099"})
    else:
        links[0]["run_id"] = {"seed": SEEDS[3], "ref": world.refs[0]}[planted].lower()
    with pytest.raises(ValueError, match=code):
        publish(world.data, projection, links, found.secrets)
    assert envelope_path(world.data, world.plan["plan_id"]).read_bytes() == before


def test_an_interrupted_write_leaves_the_old_envelope_whole_and_a_restart_converges(
        world, monkeypatch):
    before = written(world).read_bytes()
    real = os.replace

    def interrupted(source, target):
        raise OSError("power lost before the rename")

    world.run(SEEDS[3], "guide", "GAME_LOSS", marker=True)
    monkeypatch.setattr(durable.os, "replace", interrupted)
    with pytest.raises(OSError):
        written(world, NOW + timedelta(minutes=5))
    path = envelope_path(world.data, world.plan["plan_id"])
    assert path.read_bytes() == before and envelope(world).projection.computed_at == NOW
    monkeypatch.setattr(durable.os, "replace", real)
    written(world, NOW + timedelta(minutes=10))
    written(world, NOW + timedelta(minutes=10))
    restarted = envelope(world)
    assert by_slot(restarted.projection)["guide", "S04", 1].state == "covered"
    assert [entry.name for entry in path.parent.iterdir() if entry.name.startswith("study")
            and not entry.name.endswith(".tmp")] == ["study.json"]


def test_a_reader_during_publication_sees_the_old_or_the_new_envelope_whole(
        world, monkeypatch):
    written(world)
    old = envelope(world).generation
    seen, real = [], os.replace

    def replacing(source, target):
        seen.append(envelope(world).generation)
        real(source, target)
        seen.append(envelope(world).generation)

    monkeypatch.setattr(durable.os, "replace", replacing)
    written(world, NOW + timedelta(minutes=5))
    assert seen[0] == old and seen[1] != old and len(seen) == 2


def test_the_command_publishes_the_view_with_its_cadence(world, tmp_path, capsys):
    config = tmp_path / "cloud.yaml"
    config.write_text(yaml.safe_dump(json.loads(world.settings.model_dump_json())))
    arguments = ["--data-dir", world.data, "results", "view", world.plan["plan_id"],
                 "--every", "120", "--cloud-config", config]
    assert bh(arguments) == 0
    path = envelope_path(world.data, world.plan["plan_id"])
    assert json.loads(capsys.readouterr().out)["view"] == str(path)
    assert envelope(world).projection.every_seconds == 120
    assert oct(path.stat().st_mode & 0o777) == oct(0o600)


def test_a_failed_sync_after_the_rename_is_refused_and_leaves_the_new_envelope_whole(
        world, tmp_path, capsys, monkeypatch):
    config = tmp_path / "cloud.yaml"
    config.write_text(yaml.safe_dump(json.loads(world.settings.model_dump_json())))
    arguments = ["--data-dir", world.data, "results", "view", world.plan["plan_id"],
                 "--every", "120", "--cloud-config", config]
    written(world)
    old = envelope(world)
    real = durable.sync_directory

    def unsynced(directory):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(durable, "sync_directory", unsynced)
    assert bh(arguments) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "RESULTS_VIEW_NOT_SYNCED"}
    # In place and whole: one new generation throughout, which read_envelope checks.
    unconfirmed = envelope(world)
    assert unconfirmed.generation != old.generation
    assert unconfirmed.projection.every_seconds == 120
    monkeypatch.setattr(durable, "sync_directory", real)
    assert bh(arguments) == 0
    capsys.readouterr()
    final = envelope(world)
    assert final.generation not in (old.generation, unconfirmed.generation)
    assert final.projection.generation == final.crosswalk.generation == final.generation
    assert [entry.name for entry in envelope_path(world.data, world.plan["plan_id"]).parent
            .iterdir() if entry.name.startswith("study")] == ["study.json"]


# The dashboard.

def settings_file(tmp_path):
    """The dashboard's settings: no seeded root, as the Pi's dashboard is bound."""
    path = tmp_path / "dashboard-cloud.yaml"
    path.write_text(json.dumps(cloud_settings().model_dump(mode="json")))
    return path


def dashboard(world, tmp_path, **options):
    return TestClient(create_app(world.data, Config(), cloud_config=settings_file(tmp_path),
                                 **options))


def get(client, path):
    token = client.get("/api/bootstrap").json()["operator_token"]
    return client.get(path, headers={"X-BH-Operator": token})


def served(world, tmp_path, monkeypatch, moment=NOW + timedelta(minutes=1), plan_id=None):
    monkeypatch.setattr(routes_study, "utc_now", lambda: moment)
    with dashboard(world, tmp_path) as client:
        response = get(client, f"/api/study/{plan_id or world.plan['plan_id']}")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def slot_of(body, condition, label, replicate=1):
    return next(slot for slot in body["slots"] if (slot["condition"], slot["label"],
                                                   slot["replicate"]) == (condition, label,
                                                                          replicate))


def planted(world):
    """Sentinels in the ledger: a worker's IDs, its reason and its evidence, and a teardown
    reason, on a run the view places."""
    record = world.ledger.get("r001")
    record.teardown_reason = SENTINEL + "-teardown"
    record.worker_status = WorkerStatus(
        stage="play", state="running", actions=12, beats=7, game_id="sentinel-game",
        worker_id="sentinel-worker", reason=SENTINEL + "-reason",
        evidence={"stage_log": SENTINEL + "-evidence"}, started_at={"play": NOW})
    world.ledger.save(record)


def forbidden(world):
    found = Report(world.data, world.settings, world.plan)
    return (*run_ids(world), *SEEDS, *world.refs, found.salt.hex(), SENTINEL, "sentinel-game",
            "sentinel-worker", str(world.data), str(world.root), "run_id", "crosswalk")


@pytest.fixture
def opened():
    """Every path opened while the list is active, from an audit hook; hooks can't be
    removed, so this one records only while a test holds it."""
    record = []
    opened.active = record

    def hook(event, arguments):
        if event == "open" and opened.active is not None and arguments:
            opened.active.append(str(arguments[0]))

    if not getattr(opened, "installed", False):
        sys.addaudithook(hook)
        opened.installed = True
    yield record
    opened.active = None


opened.active = None


def test_both_routes_need_the_token_serve_only_the_view_and_never_open_the_private_root(
        world, tmp_path, monkeypatch, opened):
    written(world)
    planted(world)
    (world.root / "sentinel.json").write_text(json.dumps({"seed": SENTINEL}))
    monkeypatch.setattr(routes_study, "utc_now", lambda: NOW)
    paths = ("/api/study", f"/api/study/{world.plan['plan_id']}")
    # Only what serving opens: the writer above read the private root, as it must.
    opened.clear()
    with dashboard(world, tmp_path) as client:
        assert [client.get(path).status_code for path in paths] == [403, 403]
        responses = [get(client, path) for path in paths]
    root = str(world.root.resolve())
    assert opened and [path for path in opened if os.path.abspath(path).startswith(root)] == []
    for response in responses:
        assert response.status_code == 200
        for secret in forbidden(world):
            assert secret.lower() not in response.text.lower(), secret
    body = responses[1].json()
    assert set(body) == {"plan_id", "commitment", "computed_at", "every_seconds",
                         "age_seconds", "stale", "live_read_at", "study_policy", "models",
                         "conditions", "slots", "unassignable_attempts"}
    assert set(slot_of(body, "guide", "S01")["attempts"][0]["live"]["worker"]) == {
        "stage", "state", "actions", "beats", "started_at"}


def test_retired_study_stays_out_of_scores_across_republication(world, tmp_path):
    written(world)
    plan = world.plan["plan_id"]
    path = world.data / "cloud" / "score-archive.json"
    path.write_text(json.dumps({"pools": [], "studies": [plan]}))
    written(world, now=NOW + timedelta(minutes=2))
    with dashboard(world, tmp_path) as client:
        assert get(client, "/api/study").json() == []
        assert get(client, f"/api/study/{plan}").status_code == 404
    assert envelope(world)


def test_nothing_under_api_imports_the_code_that_reads_seeds():
    banned = {"balatro_horizons.cloud.seeded", "balatro_horizons.results.report",
              "balatro_horizons.results.plan"}
    for path in sorted((ROOT / "src/balatro_horizons/api").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                assert node.module not in banned and not {"seeded", "private_root"} & names, path
            elif isinstance(node, ast.Import):
                assert not {alias.name for alias in node.names} & banned, path


def test_no_mounted_route_serves_the_envelope(world, tmp_path, monkeypatch):
    written(world)
    monkeypatch.setattr(routes_study, "utc_now", lambda: NOW)
    plan_id = world.plan["plan_id"]
    generation = envelope(world).generation
    with dashboard(world, tmp_path, view_only=True) as client:
        token = client.get("/api/bootstrap").json()["operator_token"]
        paths = client.app.openapi()["paths"]
        assert paths, "no route was listed"
        for route, methods in [*paths.items(), ("/", {"get": {}})]:
            url = re.sub(r"\{[^}]+\}", "0", route.replace("{plan_id}", plan_id))
            for method in methods:
                response = client.request(method.upper(), url, json={},
                                          headers={"X-BH-Operator": token})
                assert "crosswalk" not in response.text, (route, method)
                assert generation not in response.text, (route, method)
        for name in (f"/results/{plan_id}/study.json", f"/data/results/{plan_id}/study.json"):
            assert generation not in client.get(name).text


def test_live_fields_enrich_placed_rows_and_never_change_a_count(
        world, tmp_path, monkeypatch):
    written(world)
    record = world.ledger.get("r001")
    # A stale ledger row: still running, though the snapshot placed its win.
    record.move("running", NOW)
    record.worker_status = WorkerStatus(stage="play", state="running", actions=12, beats=7,
                                        started_at={"play": NOW})
    record.model_spend = None
    world.ledger.save(record)
    record = world.ledger.get("r003")
    record.model_spend = ModelSpend(cap_usd=1.0, measured_usd=0.4, exposure_usd=0.1,
                                    open_usd=0.05, paid_calls=3, count_calls=0, final=False)
    world.ledger.save(record)
    before = served(world, tmp_path, monkeypatch)
    live = slot_of(before, "guide", "S02")["attempts"][0]["live"]
    assert (live["model_spend_usd"], live["model_exposure_usd"], live["model_cap_usd"],
            live["infrastructure_usd"]) == (0.4, pytest.approx(0.15), 1.0, 0.1)
    attempt = slot_of(before, "guide", "S01")["attempts"][0]
    assert attempt["live"]["worker"] == {"stage": "play", "state": "running", "actions": 12,
                                         "beats": 7, "started_at": "2030-01-01T12:00:00Z"}
    assert attempt["live"]["run_state"] == "running"
    assert (attempt["closed"], attempt["category"], slot_of(before, "guide", "S01")["state"]) == (
        True, "win", "covered")
    assert before["conditions"] == [item.model_dump(mode="json") for item in
                                    envelope(world).projection.conditions]
    # A placed run the ledger no longer holds reads as unavailable, and its row stays.
    (world.data / "cloud" / "runs" / "r003.json").unlink()
    after = served(world, tmp_path, monkeypatch)
    assert slot_of(after, "guide", "S02")["attempts"][0]["live"] == {
        "available": False, "run_state": None, "worker": None, "model_spend_usd": None,
        "model_exposure_usd": None, "model_cap_usd": None, "infrastructure_usd": None}
    assert after["conditions"] == before["conditions"]


def split(world, run_id, worker_id):
    """The run rewritten in the shape workers record: a worker of its own ID holding one
    game, the game keeping the run's ID, as its private record and facts are keyed."""
    record = world.ledger.get(run_id)
    game = legacy_game(record).model_copy(update={"worker_id": worker_id,
                                                  "result": "succeeded"})
    world.ledger.save_game(game)
    world.ledger.save(record.model_copy(update={"run_id": worker_id, "games": [run_id]} | {
        name: RunRecord.model_fields[name].default for name in GAME_FIELDS}))
    (world.ledger.root / "runs" / f"{run_id}.json").unlink()
    return game


def test_a_worker_and_its_game_join_beside_a_run_in_the_shape_before_workers(
        world, tmp_path, monkeypatch):
    game = split(world, "r001", "w-sentinel")
    game.worker_status = WorkerStatus(stage="play", state="running", actions=12, beats=7,
                                      started_at={"play": NOW})
    game.model_spend = ModelSpend(cap_usd=1.0, measured_usd=0.4, exposure_usd=0.1,
                                  open_usd=0.05, paid_calls=3, count_calls=0, final=False)
    world.ledger.save_game(game)
    worker = world.ledger.get("w-sentinel")
    worker.settled_usd = 0.3
    world.ledger.save(worker)
    written(world)
    # The crosswalk names the game, never the worker.
    links = {link.key: link.run_id for link in envelope(world).crosswalk.links}
    assert links[("guide", "S01", 1, 1)] == "r001" and "w-sentinel" not in links.values()
    body = served(world, tmp_path, monkeypatch)
    # Game fields from the game, the machine's state and cost from its worker.
    assert slot_of(body, "guide", "S01")["attempts"][0]["live"] == {
        "available": True, "run_state": "torn_down",
        "worker": {"stage": "play", "state": "running", "actions": 12, "beats": 7,
                   "started_at": "2030-01-01T12:00:00Z"},
        "model_spend_usd": 0.4, "model_exposure_usd": pytest.approx(0.15),
        "model_cap_usd": 1.0, "infrastructure_usd": 0.3}
    # A run in the shape before workers still joins as its own game.
    assert world.ledger.get("r003").games is None
    live = slot_of(body, "guide", "S02")["attempts"][0]["live"]
    assert (live["available"], live["run_state"], live["model_spend_usd"],
            live["infrastructure_usd"]) == (True, "torn_down", 0.05, 0.1)
    text = json.dumps(body)
    for secret in ("w-sentinel", *run_ids(world)):
        assert secret not in text, secret


@pytest.mark.parametrize("damage", ["workerless", "unparsed"])
def test_a_damaged_ledger_is_refused_whole_and_names_nothing(
        world, tmp_path, monkeypatch, damage):
    written(world)
    path = world.ledger.root / "games" / "g-sentinel.json"
    if damage == "workerless":
        # Past its admission with no worker record: its worker may be out there playing it.
        world.ledger.save_game(GameRecord(game_id="g-sentinel", worker_id="w-sentinel",
                                          state="playing", start_sent_at=NOW))
    else:
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"game_id": "g-sentinel", "worker_id": SENTINEL}))
    monkeypatch.setattr(routes_study, "utc_now", lambda: NOW)
    with dashboard(world, tmp_path) as client:
        response = get(client, f"/api/study/{world.plan['plan_id']}")
    assert (response.status_code, response.json()) == (503, {"error": "CLOUD_LEDGER_UNREADABLE"})
    for secret in ("g-sentinel", "w-sentinel", SENTINEL, str(tmp_path), *run_ids(world)):
        assert secret not in response.text, secret


def test_the_same_label_and_ordinal_under_two_conditions_and_replicates_land_apart(
        tmp_path, monkeypatch):
    world = studied(tmp_path, monkeypatch, replicates=2)
    stages = {}
    for condition, spend, stage in (("guide", 0.11, "play"), ("rules-only", 0.22, "game")):
        world.run(SEEDS[0], condition, "WIN", marker=True, spend=spend)
        # Under a policy a later attempt is surplus, listed on the label's last replicate.
        world.run(SEEDS[0], condition, "GAME_LOSS", marker=True, spend=spend * 2)
        stages[condition] = stage
    written(world)
    for run_id, stage in (("r001", "play"), ("r002", "ready"), ("r003", "game"),
                          ("r004", "episode")):
        record = world.ledger.get(run_id)
        record.worker_status = WorkerStatus(stage=stage, state="finished")
        world.ledger.save(record)
    body = served(world, tmp_path, monkeypatch)
    seen = {(condition, replicate): (attempt["attempt"], attempt["live"]["worker"]["stage"],
                                     attempt["live"]["model_spend_usd"])
            for condition in ("guide", "rules-only") for replicate in (1, 2)
            for attempt in slot_of(body, condition, "S01", replicate)["attempts"]}
    assert seen == {("guide", 1): (1, "play", 0.11), ("guide", 2): (1, "ready", 0.22),
                    ("rules-only", 1): (1, "game", 0.22),
                    ("rules-only", 2): (1, "episode", 0.44)}


def test_two_plans_sharing_a_condition_and_a_canary_each_land_only_where_placed(
        world, tmp_path, monkeypatch):
    other = ["ZZOTHER00", "ZZOTHER01"]
    panel = tmp_path / "other-panel.json"
    panel.write_text(json.dumps({"study_policy": POLICY, "inputs": [
        {"seed": seed, "deck": "RED", "role": "primary"} for seed in other]}))
    second = make_plan(world.data, world.settings, STUDY, 1, panel=panel, checkout=Clean())
    for seed in (*other, "ZZCANARY0"):
        world.decks[seed] = "RED"
    before = written(world).read_bytes()
    world.run(other[0], "guide", "WIN", marker=True, minutes=60)              # r008
    world.run("ZZCANARY0", "guide", "WIN", marker=True, minutes=61)          # r009
    written(world)
    view(world.data, world.settings, second["plan_id"], NOW, EVERY)
    mine, theirs = envelope(world), read_envelope(world.data, second["plan_id"])
    assert {link.run_id for link in mine.crosswalk.links} == {
        link["run_id"] for link in json.loads(before)["crosswalk"]["links"]}
    assert [link.run_id for link in theirs.crosswalk.links] == ["r008"]
    assert json.loads(before)["projection"]["conditions"] == [
        item.model_dump(mode="json") for item in mine.projection.conditions]
    monkeypatch.setattr(routes_study, "utc_now", lambda: NOW)
    with dashboard(world, tmp_path) as client:
        listed = get(client, "/api/study").json()
    assert sorted(row["plan_id"] for row in listed) == sorted(
        [world.plan["plan_id"], second["plan_id"]])
    assert served(world, tmp_path, monkeypatch, plan_id=second["plan_id"])[
        "conditions"][0]["covered"] == 1


@pytest.mark.parametrize(("seconds", "stale"), [(2 * EVERY, False), (2 * EVERY + 1, True)])
def test_a_view_older_than_twice_its_cadence_is_marked_stale(
        world, tmp_path, monkeypatch, seconds, stale):
    written(world)
    body = served(world, tmp_path, monkeypatch, NOW + timedelta(seconds=seconds))
    assert (body["computed_at"], body["age_seconds"], body["every_seconds"], body["stale"]) == (
        "2030-01-01T12:00:00Z", seconds, EVERY, stale)


def damaged(world, tmp_path, damage):
    path = written(world)
    if damage == "missing":
        path.unlink()
    elif damage == "malformed":
        path.write_text("{not json")
    elif damage == "wrong_version":
        path.write_text(json.dumps(json.loads(path.read_text()) | {"schema": "study-view-v0"}))
    elif damage == "wrong_plan":
        document = json.loads(path.read_text())
        document["projection"]["plan_id"] = "f" * 32
        path.write_text(json.dumps(document))
    elif damage == "planted":
        document = json.loads(path.read_text())
        document["projection"]["slots"][0]["seed"] = SEEDS[0]
        document["projection"]["note"] = SENTINEL
        path.write_text(json.dumps(document))
    elif damage == "link":
        target = tmp_path / "elsewhere.json"
        target.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(target)
    elif damage == "directory":
        path.unlink()
        path.mkdir()


@pytest.mark.parametrize(("damage", "status", "code"), [
    ("missing", 404, "STUDY_VIEW_MISSING"),
    ("malformed", 503, "STUDY_VIEW_MALFORMED"),
    ("wrong_version", 503, "STUDY_VIEW_WRONG_VERSION"),
    ("wrong_plan", 503, "STUDY_VIEW_WRONG_PLAN"),
    ("planted", 503, "STUDY_VIEW_MALFORMED"),
    ("link", 503, "STUDY_VIEW_UNREADABLE"),
    ("directory", 503, "STUDY_VIEW_NOT_A_FILE"),
])
def test_a_view_that_cannot_be_read_is_a_named_error_never_old_data(
        world, tmp_path, monkeypatch, damage, status, code):
    damaged(world, tmp_path, damage)
    monkeypatch.setattr(routes_study, "utc_now", lambda: NOW)
    plan_id = world.plan["plan_id"]
    with dashboard(world, tmp_path) as client:
        detail, listed = get(client, f"/api/study/{plan_id}"), get(client, "/api/study")
    assert (detail.status_code, detail.json()) == (status, {"error": code})
    assert listed.json() == ([] if damage == "missing" else [{"plan_id": plan_id, "error": code}])
    for response in (detail, listed):
        assert response.headers["cache-control"] == "no-store"
        for secret in (str(tmp_path), SEEDS[0].lower(), SENTINEL):
            assert secret not in response.text.lower(), secret


def test_a_plan_id_that_is_not_one_is_refused_before_any_path_is_built(world, tmp_path):
    with dashboard(world, tmp_path) as client:
        for name in ("not-a-plan", "..%2F..%2Fprivate", "A" * 32):
            response = get(client, f"/api/study/{name}")
            assert response.status_code in (400, 404)
            assert response.json() in ({"error": "STUDY_PLAN_ID_INVALID"}, {"detail": "Not Found"})


def test_no_plan_with_a_view_lists_nothing_and_creates_nothing(tmp_path):
    data = tmp_path / "empty"
    with TestClient(create_app(data, Config(), cloud_config=settings_file(tmp_path))) as client:
        response = get(client, "/api/study")
    assert (response.json(), response.headers["cache-control"]) == ([], "no-store")
    assert not (data / "results").exists()

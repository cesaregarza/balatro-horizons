"""A play launch's deck and stake, offline: checked before anything is read, resolved once
per batch where the config is loaded, the certificate checked for that pair, then kept and
started with.

An ordinary run keeps its pair in its record, and status shows it. A seeded run keeps it in
its private record, beside its seed's binding, and its start reads it from there; its shared
record and status row are unchanged. With neither flag, nothing changes. The fake provider,
transport and git stand in, so nothing connects.
"""

import json
import shlex

import pytest
from cloud_support import Cloud, worker_status
from seeded_support import (
    SEEDS,
    Watched,
    assert_nothing_touched,
    private_record,
    seed_file,
    seeded_cloud,
)

from balatro_horizons.cloud import controller as controller_module
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.cloud.status import status_report
from balatro_horizons.cloud.worker import worker

PLASMA_GOLD = {"deck": "PLASMA", "stake": "GOLD"}
PAIRS = [({"deck": "PLASMA", "stake": "GOLD"}, PLASMA_GOLD),
         ({"deck": "PLASMA"}, {"deck": "PLASMA", "stake": "WHITE"}),
         ({"stake": "GOLD"}, {"deck": "RED", "stake": "GOLD"})]
PAIR_IDS = ["both", "deck-alone", "stake-alone"]


def choice(**options):
    """An episode choice with a pair; a tree without the flags fails the assertion."""
    try:
        return EpisodeChoice(**options)
    except TypeError as error:
        raise AssertionError(f"no deck or stake on the choice: {error}") from None


def calls_for(cloud, step, run_id=None):
    return [call for call in cloud.transport.calls if call[0] == step]


def started_with(cloud):
    """Each start's worker arguments, as the worker parses them."""
    starts = []
    for call in calls_for(cloud, "start"):
        command = shlex.split(call[1][-1])
        starts.append(command[command.index("/var/lib/bh-worker/worker.py") + 1:])
    return starts


def flags_of(arguments):
    return {name: arguments[arguments.index(f"--{name}") + 1]
            for name in ("deck", "stake") if f"--{name}" in arguments}


@pytest.fixture
def certified_for(monkeypatch):
    """The pair each certificate read was checked for."""
    pairs = []
    select = controller_module.selected_certificate

    def selecting(ledger_root, bundle_sha256, harness, configuration):
        pairs.append(configuration)
        return select(ledger_root, bundle_sha256, harness, configuration)

    monkeypatch.setattr(controller_module, "selected_certificate", selecting)
    return pairs


def raw_record(cloud, run_id):
    return json.loads((cloud.root / "runs" / f"{run_id}.json").read_text())


@pytest.mark.parametrize(("flags", "pair"), PAIRS, ids=PAIR_IDS)
def test_an_ordinary_launch_checks_records_and_starts_with_its_pair(
        tmp_path, certified_for, flags, pair):
    cloud = Cloud(tmp_path / "cloud")
    controller = cloud.controller()
    assert controller.launch("r1", choice=choice(**flags))["outcome"] == "launched"
    controller.tick()
    assert certified_for == [(pair["deck"], pair["stake"])]
    assert raw_record(cloud, "r1")["configuration"] == pair
    (arguments,) = started_with(cloud)
    assert flags_of(arguments) == pair
    job = worker.parse_job(arguments)
    assert (job.deck, job.stake) == (pair["deck"], pair["stake"])
    (row,) = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())["runs"]
    assert row["configuration"] == pair


def test_with_neither_flag_nothing_changes(tmp_path, certified_for):
    cloud = Cloud(tmp_path / "cloud")
    controller = cloud.controller()
    assert controller.launch("r1")["outcome"] == "launched"
    controller.tick()
    assert certified_for == [("RED", "WHITE")]
    assert "configuration" not in raw_record(cloud, "r1")
    (arguments,) = started_with(cloud)
    assert flags_of(arguments) == {}
    (row,) = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())["runs"]
    assert "configuration" not in row


@pytest.mark.parametrize(("kind", "flags", "code"), [
    ("play", {"deck": "PURPLE"}, "UNKNOWN_DECK"),
    ("play", {"stake": "PLASMA"}, "UNKNOWN_STAKE"),
    ("check", {"deck": "PLASMA"}, "EPISODE_OPTIONS_NEED_PLAY"),
    ("certify", {"stake": "GOLD"}, "EPISODE_OPTIONS_NEED_PLAY"),
], ids=["unknown-deck", "unknown-stake", "check", "certify"])
def test_an_unknown_name_or_a_pair_off_play_is_refused_before_anything_is_read(
        tmp_path, kind, flags, code):
    cloud = Cloud(tmp_path / "cloud")
    controller = cloud.controller()
    watched = Watched(cloud.ledger)
    calls = len(cloud.provider.calls)
    results = controller.launch_batch(["r1"], kind, choice(**flags))
    assert [result["reasons"] for result in results] == [[code]]
    assert_nothing_touched(cloud, watched, calls)


def seeded_batch(tmp_path, count=2, **flags):
    cloud, root = seeded_cloud(tmp_path, count)
    controller = cloud.controller(channel=None)
    picked = choice(seed_file=seed_file(tmp_path, SEEDS[:count]), **flags)
    run_ids = [f"r{index}" for index in range(1, count + 1)]
    results = controller.launch_batch(run_ids, "play", picked)
    assert [result["outcome"] for result in results] == ["launched"] * count
    return cloud, root, controller, run_ids


def test_a_seeded_batch_keeps_its_pair_privately_and_starts_every_run_with_it(tmp_path):
    cloud, root, controller, run_ids = seeded_batch(tmp_path, **PLASMA_GOLD)
    controller.tick()
    for run_id in run_ids:
        assert private_record(root, run_id).configuration.model_dump() == PLASMA_GOLD
        assert "configuration" not in raw_record(cloud, run_id)
    assert [flags_of(arguments) for arguments in started_with(cloud)] == [PLASMA_GOLD] * 2
    for row in status_report(Ledger(cloud.root), cloud.settings, cloud.clock())["runs"]:
        assert "configuration" not in row and "PLASMA" not in json.dumps(row)


def test_a_seeded_run_whose_private_record_cant_be_read_sends_no_start(tmp_path):
    cloud, root, controller, run_ids = seeded_batch(tmp_path, count=1, **PLASMA_GOLD)
    (root / "runs" / "r1.json").write_text("{")
    controller.tick()
    assert "start" not in cloud.transport.steps()
    assert cloud.ledger.get("r1").state != "running"


def test_a_seeded_batch_without_a_pair_starts_with_none(tmp_path):
    cloud, root, controller, run_ids = seeded_batch(tmp_path, count=1)
    controller.tick()
    assert private_record(root, "r1").model_dump().get("configuration") is None
    assert [flags_of(arguments) for arguments in started_with(cloud)] == [{}]


def running(cloud, controller, run_id="r1"):
    record = cloud.ledger.get(run_id)
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)


def fails_with(cloud, controller, reason, stage="episode"):
    cloud.transport.statuses = [worker_status("failed", stage, reason, beats=2)]
    cloud.clock.advance(10)
    controller.tick()


@pytest.mark.parametrize("seeded", [False, True], ids=["ordinary", "seeded"])
def test_a_play_worker_that_stops_on_its_pair_ends_the_run_under_that_name(tmp_path, seeded):
    if seeded:
        cloud, root, controller, _ = seeded_batch(tmp_path, count=1, **PLASMA_GOLD)
    else:
        cloud = Cloud(tmp_path / "cloud")
        controller = cloud.controller(channel=None)
        assert controller.launch("r1", choice=choice(**PLASMA_GOLD))["outcome"] == "launched"
    controller.tick()
    running(cloud, controller)
    fails_with(cloud, controller, "configuration_not_applied")
    cloud.assert_torn_down("r1", "configuration_not_applied")
    if seeded:
        # Stopped before its boundary, with no mark: unplayed.
        assert private_record(root, "r1").attempt == "unplayed"


@pytest.mark.parametrize(("kind", "stage", "named"), [
    ("play", "episode", "configuration_not_applied"),
    ("check", "check", "worker_failed:check"),
    ("certify", "battery", "worker_failed:battery"),
])
def test_only_a_play_worker_naming_it_ends_the_run_under_that_name(kind, stage, named):
    from balatro_horizons.cloud.ledger import RunRecord, WorkerStatus
    from balatro_horizons.cloud.provider import worker_failure

    record = RunRecord.model_construct(kind=kind, classification="ordinary")
    status = WorkerStatus.model_validate(
        worker_status("failed", stage, "configuration_not_applied", beats=2))
    assert worker_failure(record, status) == named

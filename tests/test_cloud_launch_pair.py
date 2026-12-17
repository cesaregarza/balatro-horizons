"""A play launch's deck and stake, offline: checked before anything is read, resolved once
per batch where the config is loaded, the certificate checked for that pair, then kept and
started with.

An ordinary run keeps its pair in its record, and status shows it. A seeded run keeps it in
its private record, beside its seed's binding, and its start reads it from there; its shared
record and status row are unchanged. With neither flag, nothing changes. The fake provider,
transport and git stand in, so nothing connects.
"""

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest
from cloud_support import Cloud, FakeTransport, game_arguments, worker_status
from seeded_support import (
    SEEDS,
    Watched,
    assert_nothing_touched,
    private_record,
    seed_file,
    seeded_cloud,
)
from worker_support import BUNDLE, CERTIFICATE, HARNESS, START

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud import controller as controller_module
from balatro_horizons.cloud import install
from balatro_horizons.cloud.access import Bundle
from balatro_horizons.cloud.ledger import CertificateUsed, GameRecord, Harness, Ledger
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
    return [game_arguments(call[1][-1]) for call in calls_for(cloud, "start")]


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
    """The run's game as its file holds it: the game keeps the pair and the policy."""
    return json.loads((cloud.root / "games" / f"{run_id}.json").read_text())


def assigned_game(run_id="r1"):
    return GameRecord(game_id=run_id, worker_id=run_id, state="assigned")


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
    assert raw_record(cloud, "r1").get("configuration") is None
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
        assert raw_record(cloud, run_id).get("configuration") is None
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


def test_a_seeded_worker_refusing_a_started_game_ends_it_under_that_name_not_as_a_reset():
    from balatro_horizons.cloud.ledger import RunRecord, WorkerStatus
    from balatro_horizons.cloud.provider import worker_failure

    record = RunRecord.model_construct(kind="play", classification="seeded")
    status = WorkerStatus.model_validate(
        worker_status("failed", "reset", "game_already_started"))
    assert worker_failure(record, status) == "game_already_started"


POLICY = "no-soul-v1"


def missing_seed_file(tmp_path):
    """A seed file that isn't there: a launch that reads it is refused for that instead."""
    return tmp_path / "operator" / "never-written.json"


def soul_refusal(tmp_path, kind, **options):
    cloud = Cloud(tmp_path / "cloud")
    controller = cloud.controller()
    watched = Watched(cloud.ledger)
    calls = len(cloud.provider.calls)
    results = controller.launch_batch(["r1"], kind, choice(**options))
    assert_nothing_touched(cloud, watched, calls)
    assert cloud.ledger.runs() == []
    (result,) = results
    assert result["outcome"] == "refused"
    return result["reasons"]


@pytest.mark.parametrize(("kind", "options"), [
    ("play", {"soul_check": POLICY}),
    ("check", {"soul_check": POLICY, "seed_file": "missing"}),
    ("certify", {"soul_check": POLICY}),
    ("play", {"soul_check": "no-soul-v2"}),
], ids=["unseeded-play", "check-with-a-seed-file", "certify", "unseeded-play-unknown-policy"])
def test_a_policy_off_a_seeded_play_batch_is_refused_before_anything_is_read_or_recorded(
        tmp_path, kind, options):
    if options.get("seed_file") == "missing":
        options = options | {"seed_file": missing_seed_file(tmp_path)}
    assert soul_refusal(tmp_path, kind, **options) == ["SOUL_CHECK_NEEDS_SEEDED_PLAY"]


def test_an_unknown_policy_on_a_seeded_play_batch_is_refused_before_its_seed_file_is_read(
        tmp_path):
    reasons = soul_refusal(tmp_path, "play", soul_check="no-soul-v2",
                           seed_file=missing_seed_file(tmp_path))
    assert reasons == ["SOUL_CHECK_UNKNOWN"]


def test_the_launch_command_passes_its_soul_check_policy_to_the_choice(tmp_path, monkeypatch):
    cloud = Cloud(tmp_path / "cloud")
    launched = []

    def launch_batch(self, run_ids, kind="play", choice=None, report=None):
        launched.append(choice)
        return [{"outcome": "refused", "run_id": run_id, "reasons": ["STAND_IN"]}
                for run_id in run_ids]

    monkeypatch.setattr(controller_module.Controller, "launch_batch", launch_batch)
    monkeypatch.setattr(cloud_cli, "client_from_environment", lambda: cloud.provider)
    monkeypatch.setattr(cloud_cli, "OpenSsh", FakeTransport, raising=False)
    access, config = tmp_path / "cloud-access.yaml", tmp_path / "cloud.yaml"
    access.write_text(json.dumps(cloud.access_file()))
    config.write_text(json.dumps(cloud.settings.model_dump()))
    flags = ["--data-dir", str(tmp_path), "--cloud-config", str(config),
             "--access-config", str(access), "--allow-provider-calls"]
    launch_refused_soul_check(
        ["cloud", "launch", "r1", "--seed-file", "seeds.json", "--soul-check", POLICY, *flags])
    main(["cloud", "launch", "r2", *flags])
    assert [getattr(picked, "soul_check", "absent") for picked in launched] == [POLICY, None]


def test_a_seeded_launch_under_the_policy_records_it_and_starts_with_it(tmp_path):
    cloud, root, controller, _ = seeded_batch(tmp_path, count=1, soul_check=POLICY)
    controller.tick()
    assert cloud.game("r1").soul_check == POLICY
    assert raw_record(cloud, "r1")["soul_check"] == POLICY
    (arguments,) = started_with(cloud)
    job = worker.parse_job(arguments)
    assert (job.soul_check, job.run_id) == (POLICY, "r1")


def test_a_seeded_launch_without_the_policy_writes_a_record_with_no_soul_check_key(tmp_path):
    cloud, root, controller, _ = seeded_batch(tmp_path, count=1)
    controller.tick()
    assert raw_record(cloud, "r1").get("soul_check") is None
    (arguments,) = started_with(cloud)
    assert "--soul-check" not in arguments and "--run-id" not in arguments


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def start_command(*arguments, **study):
    """install.start_command; a tree that doesn't take the study policy fails the assertion."""
    try:
        return install.start_command(*arguments, **study)
    except TypeError as error:
        raise AssertionError(f"start_command takes no study policy: {error}") from None


def launch_refused_soul_check(arguments):
    """`bh cloud launch`; a parser that doesn't know the flag fails the assertion."""
    try:
        main(arguments)
    except SystemExit:
        raise AssertionError("bh cloud launch refused --soul-check") from None


def start_arguments():
    deadline = START + timedelta(hours=2)
    bundle = Bundle(path=Path("/stand-in") / "bundle.tar", name="bundle.tar",
                    bytes=len(BUNDLE), sha256=sha256(BUNDLE))
    harness = Harness(commit="5eed" * 10, bytes=len(HARNESS), sha256=sha256(HARNESS),
                      native_fingerprint="0" * 64)
    certificate = CertificateUsed(generation="r0.stored00", bytes=len(CERTIFICATE),
                                  sha256=sha256(CERTIFICATE))
    return (bundle, deadline, "play", harness, certificate)


def test_the_start_command_names_the_policy_and_run_id_when_the_record_carries_them():
    arguments = start_arguments()
    command = game_arguments(start_command(*arguments, seeded=True, soul_check=POLICY,
                                           game=assigned_game(), seconds=7200))
    index = command.index("--soul-check")
    assert command[index:index + 4] == ["--soul-check", POLICY, "--run-id", "r1"]


@pytest.mark.parametrize("seeded", [False, True], ids=["ordinary", "seeded"])
def test_the_start_command_without_a_policy_is_byte_identical_to_the_earlier_one(seeded):
    arguments = start_arguments()
    earlier = install.start_command(*arguments, seeded=seeded, game=assigned_game(),
                                    seconds=7200)
    assert start_command(*arguments, seeded=seeded, soul_check=None,
                         game=assigned_game(), seconds=7200) == earlier
    assert "--soul-check" not in earlier and "--run-id" not in earlier

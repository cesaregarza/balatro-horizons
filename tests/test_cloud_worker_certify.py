"""The worker's certify job on a fake machine: no root, apt, network, display, game or battery.

The fake machine's battery commands leave the files real ones would, so these tests pin
the stages, the harness, the lock, the battery's commands and their environment, the
heartbeat and the evidence archive. The fake machine lives in `worker_support`.
"""

import gc
import hashlib
import json
import shlex
import stat
import tarfile
import time
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from test_fixture_failure_record import Game, failed_collection, lost_reply
from worker_support import (
    BUNDLE,
    CERTIFICATE_ID,
    HARNESS,
    START,
    UV,
    Clock,
    FakeMachine,
    layout_in,
    run,
)

from balatro_horizons.cloud import install, results
from balatro_horizons.cloud.access import Bundle
from balatro_horizons.cloud.ledger import Harness, WorkerStatus
from balatro_horizons.cloud.worker import worker
from balatro_horizons.config import load_config
from balatro_horizons.game.linux_bridge import MACHINE_VARIABLES

# The message IDs systemd gives its records about a unit.
OOM_KILLED = "fe6faa94e7774663a0da52717891d8ef"
UNIT_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
UNIT_SUCCEEDED = "7ad2d189f7e94e70a38c781354912448"
PROCESS_EXITED = "98e322203f7a4ed290d09fe03c09fe15"
# Free text, standing in for what a journal record could hold.
RAW = "raw text that never reaches a status"
# What the evidence archive holds after the fake battery: the lock, the certificate and its
# record, and the files under the report and data folders.
EVIDENCE = [
    "data/episodes/e1/events.jsonl",
    "private/capability-certificate.json",
    f"private/capability-record-{CERTIFICATE_ID}.json",
    "private/environment.lock.json",
    "reports/verification/checkpoint-certificates.json",
    "reports/verification/native-evidence.json",
    "reports/verification/native-release.json",
]


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def certified(machine, layout, **arguments):
    return run(machine, layout, kind="certify", **arguments)


def by_stage(machine, stage):
    return [command for command, (_, at) in zip(machine.commands, machine.stages, strict=True)
            if at == stage]


def archived(layout):
    with tarfile.open(layout.worker / "evidence.tar.gz") as archive:
        return archive.getmembers()


def test_the_certify_stages_run_in_order_each_written_before_its_commands(machine, layout):
    code, status, _ = certified(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        0, "finished", "battery", None)
    first = {}
    for command, stage in machine.stages:
        first.setdefault(stage, command)
    # Each stage's first command, in the order the stages ran.
    assert list(first.items()) == [
        ("packages", "cloud-init"), ("dependencies", "apt-get"), ("bundle", "tar"),
        ("harness", "tar"), ("user", "id"), ("display", "systemd-run"), ("lock", "chown"),
        ("battery", "bh")]
    assert set(status["started_at"]) == set(first)
    # No game unit of the worker's own starts: the battery's games are the bridge's.
    assert [c for c in machine.commands if "--unit=bh-game" in c] == []
    assert "outcome" not in status and not layout.results.exists()
    WorkerStatus.model_validate(status)


def test_uv_is_downloaded_and_checked_with_the_pinned_files_before_any_is_used(machine,
                                                                               layout):
    machine.files["https://downloads.invalid/uv.tar.gz"] = UV[::-1]
    code, status, _ = certified(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "dependencies",
                                                         "uv.tar.gz sha256 mismatch")
    assert [c for c in machine.commands if c[0] == "apt-get" and "install" in c] == [
        ["apt-get", "-o", "DPkg::Lock::Timeout=600", "install", "-y", "xvfb", "python3"]]
    assert not [c for c in machine.commands if c[0] == "tar"]


def test_uv_is_unpacked_beside_the_worker_and_only_for_a_certify_job(machine, layout,
                                                                     tmp_path):
    certified(machine, layout)
    uv = layout.worker / "uv"
    assert ["tar", "--extract", f"--file={layout.downloads / 'uv.tar.gz'}",
            f"--directory={uv}", "--no-same-owner", "--strip-components=1"] in machine.commands
    assert (uv / "uv").is_file()
    play = layout_in(tmp_path / "play")
    run(FakeMachine(play, Clock()), play)
    assert not (play.downloads / "uv.tar.gz").exists() and not (play.worker / "uv").exists()


@pytest.mark.parametrize("data,reason", [(HARNESS + b"!", "harness.tar.gz size mismatch"),
                                         (HARNESS[::-1], "harness.tar.gz sha256 mismatch")])
def test_the_harness_is_checked_against_its_descriptor_before_it_is_unpacked(machine, layout,
                                                                            data, reason):
    (layout.worker / "harness.tar.gz").write_bytes(data)
    code, status, _ = certified(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "harness", reason)
    # Only the final report's observation runs.
    assert [command[0] for command in by_stage(machine, "harness")] == ["dpkg-query"]
    assert not (layout.worker / "harness").exists()


def test_the_harness_is_unpacked_under_the_worker_then_synced_without_dev_dependencies(
        machine, layout):
    certified(machine, layout)
    harness = layout.worker / "harness"
    assert by_stage(machine, "harness") == [
        ["tar", "--extract", f"--file={layout.worker / 'harness.tar.gz'}",
         f"--directory={harness}", "--no-same-owner", "--no-same-permissions"],
        [str(layout.worker / "uv" / "uv"), "sync", "--frozen", "--no-dev",
         f"--directory={harness}"]]


def test_the_lock_stage_writes_the_machine_file_then_locks_the_runtime(machine, layout):
    _, _, runner = certified(machine, layout)
    harness = layout.worker / "harness"
    machine_file = harness / "private" / "machine.yaml"
    assert yaml.safe_load(machine_file.read_text()) == {
        "platform": "linux", "runtime": str(layout.game), "launch_timeout_seconds": 180}
    environment = load_config(machine=machine_file).environment
    assert (environment.platform, environment.runtime) == ("linux", str(layout.game))
    assert stat.S_IMODE(machine_file.stat().st_mode) == 0o600
    assert stat.S_IMODE((harness / "private").stat().st_mode) == 0o700
    # The runtime's token and checkpoint folder, as the Windows bootstrap gives a runtime.
    token = layout.game / "token.txt"
    assert token.read_text() == runner.token and stat.S_IMODE(token.stat().st_mode) == 0o600
    checkpoints = layout.game / "checkpoints"
    assert by_stage(machine, "lock") == [
        ["chown", "--no-dereference", "player:player", str(checkpoints)],
        [str(harness / ".venv/bin/bh"), "native", "lock", "--bundle-sha256",
         hashlib.sha256(BUNDLE).hexdigest()]]
    assert checkpoints.is_dir()


def test_a_token_file_in_the_runtime_is_replaced_never_written_through(machine, layout):
    outside = layout.worker.parent / "outside.txt"
    outside.write_text("kept\n")
    extract = machine.extract

    def with_a_linked_token(argv):
        extract(argv)
        destination = Path(argv[3].removeprefix("--directory="))
        if (destination / worker.GAME_EXECUTABLE).is_file():
            (destination / "token.txt").symlink_to(outside)

    machine.extract = with_a_linked_token
    code, _, runner = certified(machine, layout)
    assert code == 0 and outside.read_text() == "kept\n"
    token = layout.game / "token.txt"
    assert not token.is_symlink() and token.read_text() == runner.token


def test_the_battery_runs_in_order_with_exactly_the_machine_variables(machine, layout):
    _, _, runner = certified(machine, layout)
    harness = layout.worker / "harness"
    bh = str(harness / ".venv/bin/bh")
    assert [(argv, cwd) for argv, _, cwd in machine.watched] == [
        ([bh, "evidence", name], harness) for name in ("collect", "certify", "publish")]
    variables = {"BH_LINUX_DISPLAY": ":99", "BH_LINUX_RUN_HOME": str(layout.home),
                 "BH_LINUX_PROTON_RUNNER": str(layout.runners / "GE-Proton11-14-x86_64"),
                 "BH_LINUX_WINE_PREFIX": str(layout.prefix)}
    assert [env for _, env, _ in machine.watched] == [variables] * 3
    # They are the bridge's names, with the values the play job gives its game.
    game = runner.game_environment()
    assert {source: game[name] for name, source in MACHINE_VARIABLES.items()} == variables
    assert all(runner.token not in json.dumps(command) for command in machine.commands)


def test_a_battery_command_that_fails_names_itself_and_ends_the_battery(machine, layout):
    machine.battery_exits = {"certify": 3}
    code, status, _ = certified(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "battery", "bh evidence certify exit 3")
    assert [argv[-1] for argv, _, _ in machine.watched] == ["collect", "certify"]


def test_the_count_grows_while_each_battery_command_runs(machine, layout):
    _, status, _ = certified(machine, layout)
    assert machine.counts_at_beat == [1, 2, 3, 4, 5, 6]
    assert status["beats"] == 6


def test_the_evidence_archive_holds_exactly_the_evidence_and_follows_no_link(machine, layout):
    watch = machine.watch

    def with_a_link(argv, **arguments):
        code = watch(argv, **arguments)
        if argv[-1] == "publish":
            verification = Path(arguments["cwd"]) / "reports/verification"
            (verification / "linked.json").symlink_to(layout.worker / "harness/private/machine.yaml")
        return code

    machine.watch = with_a_link
    code, status, _ = certified(machine, layout)
    members = archived(layout)
    assert code == 0 and [member.name for member in members] == EVIDENCE
    assert all(member.isfile() for member in members)
    # Nothing from the runtime, the worker's files or the rest of private/.
    archive = layout.worker / "evidence.tar.gz"
    assert status["evidence_archive"] == {
        "bytes": archive.stat().st_size, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    WorkerStatus.model_validate(status)


def test_a_failed_battery_packs_its_evidence_before_its_final_status(machine, layout,
                                                                     monkeypatch):
    archive = layout.worker / "evidence.tar.gz"
    seen = []
    write = worker.write_private

    def recording(path, text):
        if path == layout.status and json.loads(text)["state"] != "running":
            seen.append((json.loads(text)["state"], archive.exists()))
        write(path, text)

    monkeypatch.setattr(worker, "write_private", recording)
    machine.battery_exits = {"certify": 1}
    code, status, _ = certified(machine, layout)
    assert (code, status["reason"], seen) == (1, "bh evidence certify exit 1", [("failed", True)])
    assert [member.name for member in archived(layout)] == [
        "data/episodes/e1/events.jsonl", "private/environment.lock.json",
        "reports/verification/checkpoint-certificates.json",
        "reports/verification/native-release.json"]
    assert status["evidence_archive"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()


def test_a_failed_collection_brings_back_its_reorder_probe_receipt(machine, layout):
    receipt = f"reports/verification/native-reorder-probe-{'5e' * 16}.json"
    watch = machine.watch

    def with_a_receipt(argv, **arguments):
        # The reorder episode writes its receipt owner-only before a rejection fails it.
        if argv[-1] == "collect":
            path = Path(arguments["cwd"]) / receipt
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"probes":[]}\n')
            path.chmod(0o600)
        return watch(argv, **arguments)

    machine.watch = with_a_receipt
    machine.battery_exits = {"collect": 1}
    code, status, runner = certified(machine, layout)
    assert (code, status["reason"]) == (1, "bh evidence collect exit 1")
    assert receipt in runner.certify.evidence_files()
    assert receipt in [member.name for member in archived(layout)]


def test_a_failed_battery_brings_back_its_fixture_failure_record(machine, layout, monkeypatch):
    error = lost_reply()
    watch = machine.watch

    def with_a_failed_case(argv, **arguments):
        # The collection fails in its first audited case, which leaves its record in data.
        if argv[-1] == "collect":
            game = Game(action=error)
            assert failed_collection(monkeypatch, Path(arguments["cwd"]), game) is error
            # The collection ran in the test's process, not in its own as on a machine. Its
            # store leaves sqlite connections open until garbage collection, which deletes
            # their side files, so collect them now, as the battery's exit would, before the
            # worker lists the evidence.
            gc.collect()
        return watch(argv, **arguments)

    machine.watch = with_a_failed_case
    machine.battery_exits = {"collect": 1}
    code, status, runner = certified(machine, layout)
    assert (code, status["reason"]) == (1, "bh evidence collect exit 1")
    listed = [name for name in runner.certify.evidence_files() if name.endswith("failure.json")]
    assert len(listed) == 1
    with tarfile.open(layout.worker / "evidence.tar.gz") as archive:
        member = archive.getmember(listed[0])
        assert member.isfile() and stat.S_IMODE(member.mode) == 0o600
        record = json.load(archive.extractfile(member))
    assert listed[0] == f"data/private_runs/{record['episode_id']}/failure.json"
    assert (record["case"], record["stage"], record["failure_code"]) == (
        "invalid_consumables", "native_action", "ACTION_STATUS_UNKNOWN")


def test_no_evidence_is_packed_before_the_battery_begins(machine, layout):
    machine.exits = {"bh": 1}
    code, status, _ = certified(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "lock", "bh exit 1")
    assert "evidence_archive" not in status
    assert not (layout.worker / "evidence.tar.gz").exists()


def test_evidence_that_cannot_be_packed_fails_a_finished_battery(machine, layout):
    (layout.worker / "evidence.tar.gz.part").mkdir()
    code, status, _ = certified(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "battery", "evidence not packed: EISDIR")
    assert "evidence_archive" not in status
    WorkerStatus.model_validate(status)


def battery_unit(instance, *records):
    unit = f"bh-game-{instance}.service"
    return unit, [{"UNIT": unit, **record} for record in records]


def test_a_failed_battery_reports_how_each_game_unit_ended_and_no_instance(machine, layout):
    first, second = "1a" * 16, "2b" * 16
    machine.journals = dict([
        battery_unit(first, {"MESSAGE_ID": PROCESS_EXITED, "EXIT_CODE": "exited",
                             "EXIT_STATUS": "0"}, {"MESSAGE_ID": UNIT_SUCCEEDED}),
        battery_unit(second, {"MESSAGE_ID": OOM_KILLED, "MESSAGE": RAW},
                     {"MESSAGE_ID": PROCESS_EXITED, "EXIT_CODE": "killed", "EXIT_STATUS": "9"},
                     {"MESSAGE_ID": UNIT_FAILED, "UNIT_RESULT": "oom-kill"}),
        # Another unit's records, which never count.
        ("bh-display.service", [{"UNIT": "bh-display.service", "MESSAGE_ID": OOM_KILLED}]),
    ])
    machine.battery_exits = {"certify": 1}
    _, status, runner = certified(machine, layout)
    assert status["observed"]["game_units"] == (
        "unit 1: running=no main=exited/0 result=success journal_oom=no; "
        "unit 2: running=no main=killed/9 result=oom-kill journal_oom=yes")
    text = json.dumps(status)
    assert first not in text and second not in text and RAW not in text
    (journal,) = [c for c in machine.commands if c[0] == "journalctl"]
    assert {"--unit=bh-game-*.service", "--identifier=systemd", "--lines=200",
            "--output-fields=MESSAGE_ID,EXIT_CODE,EXIT_STATUS,UNIT_RESULT,UNIT"} <= set(journal)
    assert "game_unit" not in status["observed"]
    WorkerStatus.model_validate(status)


@pytest.mark.parametrize(("exits", "reported"), [({}, "none"), ({"journalctl": 1}, "unavailable")])
def test_a_battery_journal_with_no_units_or_no_answer_says_so(machine, layout, exits, reported):
    machine.battery_exits = {"collect": 2}
    machine.exits = exits
    _, status, _ = certified(machine, layout)
    assert status["observed"]["game_units"] == reported


def test_a_missing_certify_file_fails_at_packages_before_any_install(machine, layout, tmp_path,
                                                                     monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "driver.py").write_text(Path(worker.__file__).with_name("driver.py").read_text())
    monkeypatch.setattr(worker, "__file__", str(elsewhere / "worker.py"))
    code, status, _ = certified(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "packages", "certify unreadable")
    assert [c[0] for c in machine.commands] == ["dpkg-query"]


@pytest.mark.parametrize("argv", [
    ["--kind", "certify"],
    ["--kind", "certify", "--harness-bytes", "1"],
    ["--kind", "play", "--harness-bytes", "1", "--harness-sha256", "0" * 64],
    ["--harness-sha256", "0" * 64],
    ["--kind", "inspect"],
])
def test_only_a_certify_job_carries_the_harness_descriptor(machine, layout, argv):
    common = ["--bundle-name", "bundle.tar", "--bundle-bytes", "1", "--bundle-sha256", "0" * 64,
              "--deadline", "2026-11-24T14:00:00+00:00"]
    assert worker.main([*argv, *common], machine=machine, layout=layout) == 1
    status = json.loads(layout.status.read_text())
    assert (status["state"], status["stage"], status["reason"]) == (
        "failed", "packages", "bad arguments")


def test_the_controller_starts_a_certify_worker_where_the_worker_expects_its_files():
    layout = worker.Layout()
    certify = Path(worker.__file__).with_name("certify.py")
    assert install.CERTIFY_FILES == ("certify.py",) and certify.is_file()
    assert f'HARNESS_NAME = "{install.HARNESS_NAME}"' in certify.read_text()
    assert f'EVIDENCE_NAME = "{results.EVIDENCE_NAME}"' in certify.read_text()
    deadline = START + timedelta(hours=2)
    bundle = Bundle(path=Path("/stand-in") / "bundle.tar", name="bundle.tar",
                    bytes=len(BUNDLE), sha256=hashlib.sha256(BUNDLE).hexdigest())
    harness = Harness(commit="5eed" * 10, bytes=len(HARNESS),
                      sha256=hashlib.sha256(HARNESS).hexdigest(), native_fingerprint="0" * 64)
    command = shlex.split(install.start_command(bundle, deadline, "certify", harness))
    script = command.index(f"{layout.worker}/worker.py")
    parsed = worker.parse_job(command[script + 1:])
    assert (parsed.kind, parsed.harness_bytes, parsed.harness_sha256, parsed.deadline) == (
        "certify", len(HARNESS), hashlib.sha256(HARNESS).hexdigest(), deadline)
    play = worker.parse_job(shlex.split(install.start_command(bundle, deadline))[script + 1:])
    assert (play.kind, play.harness_bytes, play.harness_sha256) == ("play", None, None)


def test_the_shipped_uv_pin_is_the_public_release():
    pins = tomllib.loads((Path(worker.__file__).parent / "pins.toml").read_text())
    uv = pins["uv"]
    assert (uv["name"], uv["version"], uv["bytes"], uv["sha256"]) == (
        "uv-x86_64-unknown-linux-gnu.tar.gz", "0.8.17", 21146267,
        "920cbcaad514cc185634f6f0dcd71df5e8f4ee4456d440a22e0f8c0f142a8203")
    assert uv["url"] == ("https://github.com/astral-sh/uv/releases/download/"
                         f"{uv['version']}/{uv['name']}")


def test_the_machine_beats_while_a_command_runs_and_gives_it_only_its_environment(tmp_path):
    machine = worker.Machine()
    beats = []
    only = ["sh", "-c", 'test -z "${HOME+set}" && test "$ONLY" = yes && sleep 0.3']
    assert machine.watch(only, env={"ONLY": "yes"}, cwd=tmp_path, beat=lambda: beats.append(1),
                         every=0.05) == 0
    assert beats
    assert machine.watch(["false"], env={}, cwd=tmp_path, beat=list, every=1) == 1
    with pytest.raises(worker.StageFailed, match="^missing could not start$"):
        machine.watch([str(tmp_path / "missing")], env={}, cwd=tmp_path, beat=list, every=1)


def test_a_heartbeat_that_fails_stops_the_command(tmp_path):
    def failing():
        raise OSError("no space left")

    started = time.monotonic()
    with pytest.raises(OSError):
        worker.Machine().watch(["sleep", "30"], env={}, cwd=tmp_path, beat=failing, every=0.05)
    assert time.monotonic() - started < 10

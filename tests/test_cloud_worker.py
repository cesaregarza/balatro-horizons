"""The worker's shared stages on a fake machine: no root, apt, network, display, game or
harness command.

Each test runs the worker against a temporary layout, as a play job unless it names the
certify job. The fake machine records every command, simulates what the commands would
leave on disk and serves the pinned downloads from memory. It lives in `worker_support`.
"""

import ast
import hashlib
import json
import shlex
import stat
import sys
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
from worker_support import (
    BUILD,
    BUNDLE,
    CERTIFICATE,
    HARNESS,
    PACKAGE,
    START,
    Clock,
    FakeMachine,
    job_arguments,
    layout_in,
    run,
)

from balatro_horizons.cloud import install
from balatro_horizons.cloud.access import Bundle
from balatro_horizons.cloud.ledger import CertificateUsed, Harness, WorkerStatus
from balatro_horizons.cloud.worker import worker

# The message IDs systemd gives its records about a unit.
OOM_KILLED = "fe6faa94e7774663a0da52717891d8ef"
UNIT_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
PROCESS_EXITED = "98e322203f7a4ed290d09fe03c09fe15"
# Free text, standing in for what a journal record or a cgroup file could hold.
RAW = "raw text that never reaches a status"
# A game unit the Linux bridge starts for the episode, named for its instance.
GAME = "bh-game-" + "1a" * 16


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def test_packages_follow_the_pilot_order(machine, layout):
    run(machine, layout)
    commands = [c for c in machine.commands if c[0] in ("cloud-init", "dpkg", "apt-get")]
    assert commands[:5] == [
        ["cloud-init", "status", "--wait"], ["cloud-init", "status", "--long"],
        ["dpkg", "--add-architecture", "i386"],
        ["apt-get", "-o", "DPkg::Lock::Timeout=600", "update"],
        ["apt-get", "-o", "DPkg::Lock::Timeout=600", "install", "-y", "xvfb", "python3"]]


def test_the_final_report_observes_what_the_run_got(machine, layout):
    _, status, _ = run(machine, layout)
    observed = status["observed"]
    # The bridge's games fetch steamrt4 under the run's home, and the worker reads its build.
    assert observed["steamrt4"] == f"steamrt4: {BUILD}"
    assert observed["cloud_init"] == "exit 0: status: done\nerrors: []\n"
    assert observed["renderer"].startswith("exit 0: OpenGL renderer string: llvmpipe")
    listing = "python3=3.12.3\nxvfb=2:21.1.12"
    assert observed["packages_sha256"] == hashlib.sha256(listing.encode()).hexdigest()
    assert observed["kernel"]


@pytest.mark.parametrize("data,reason", [(PACKAGE + b"!", "umu.deb size mismatch"),
                                         (PACKAGE[::-1], "umu.deb sha256 mismatch")])
def test_every_download_is_checked_before_anything_is_installed(machine, layout, data, reason):
    machine.files["https://downloads.invalid/umu.deb"] = data
    code, status, _ = run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "dependencies", reason)
    installs = [c for c in machine.commands if c[0] == "apt-get" and "install" in c]
    assert installs == [["apt-get", "-o", "DPkg::Lock::Timeout=600", "install", "-y",
                         "xvfb", "python3"]]
    assert not [c for c in machine.commands if c[0] == "tar"]


@pytest.mark.parametrize("data,reason", [(BUNDLE + b"!", "bundle.tar size mismatch"),
                                         (BUNDLE[::-1], "bundle.tar sha256 mismatch")])
def test_the_bundle_is_checked_against_its_descriptor_before_it_is_unpacked(machine, layout,
                                                                           data, reason):
    (layout.worker / "bundle.tar").write_bytes(data)
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "bundle", reason)
    assert not [c for c in machine.commands if c[0] == "tar" and "bundle.tar" in c[2]]


def test_a_bundle_nested_under_a_game_directory_is_refused(machine, layout):
    extract = machine.extract

    def nested(argv):
        destination = Path(argv[3].removeprefix("--directory="))
        if destination != layout.staged_bundle:
            return extract(argv)
        (destination / "game").mkdir()
        (destination / "game" / worker.GAME_EXECUTABLE).write_text("stand-in")
        (destination / "game" / worker.MOD_DIRECTORY).mkdir()

    machine.extract = nested
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (
        1, "bundle", "bundle has no game executable")
    assert not [c for c in machine.commands if c[0] == "useradd"]


@pytest.mark.parametrize("missing,reason", [
    (worker.GAME_EXECUTABLE, "bundle has no game executable"),
    (worker.MOD_DIRECTORY, "bundle has no mod directory"),
])
def test_a_bundle_without_the_game_or_its_mods_fails_its_stage(machine, layout, missing,
                                                              reason):
    extract = machine.extract

    def incomplete(argv):
        extract(argv)
        destination = Path(argv[3].removeprefix("--directory="))
        if "--strip-components=1" not in argv:
            path = destination / missing
            path.rmdir() if path.is_dir() else path.unlink()

    machine.extract = incomplete
    _, status, _ = run(machine, layout)
    assert (status["stage"], status["reason"]) == ("bundle", reason)


def test_the_display_runs_in_a_unit_that_ends_by_the_run_deadline(machine, layout):
    run(machine, layout, deadline=START + timedelta(seconds=1000, microseconds=5))
    display = machine.started("bh-display")
    assert "--property=RuntimeMaxSec=1000" in display
    assert display[-7:] == ["Xvfb", ":99", "-screen", "0", "1280x720x24", "-nolisten", "tcp"]
    # The worker starts no game unit of its own: the episode's games are the bridge's.
    assert [c for c in machine.commands if "--unit=bh-game" in c] == []


def test_nothing_starts_once_the_run_deadline_has_passed(machine, layout):
    code, status, _ = run(machine, layout, deadline=START - timedelta(seconds=1))
    assert (code, status["stage"], status["reason"]) == (1, "display", "deadline passed")
    assert not [c for c in machine.commands if c[0] == "systemd-run"]


def test_the_display_must_answer_within_its_bound(machine, layout):
    machine.display_up = False
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "display", "display did not answer")
    assert machine.clock.now - START >= timedelta(seconds=worker.DISPLAY_SECONDS)
    assert machine.watched == []


def test_an_early_display_exit_is_caught(machine, layout):
    machine.display_up = False
    original = machine.start

    def exits(argv):
        original(argv)
        machine.units["bh-display"] = False

    machine.start = exits
    code, status, _ = run(machine, layout)
    assert (status["stage"], status["reason"]) == ("display", "display exited")
    assert machine.clock.now == START


def bridge_game(machine, *records, running=False):
    """A game unit the bridge started for the episode, with its records in the journal."""
    machine.journals[f"{GAME}.service"] = [{"UNIT": f"{GAME}.service", **record}
                                           for record in records]
    machine.units[GAME] = running


def game_cgroup(layout, files, unit=f"{GAME}.service"):
    cgroup = layout.cgroup_root / "system.slice" / unit
    cgroup.mkdir(parents=True)
    for name, text in files.items():
        (cgroup / name).write_text(text)


def failed_episode(machine, layout):
    """The episode exits 1; how its game units stood, as the failure reports them."""
    machine.episode_exit = 1
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "episode", "bh run exit 1")
    assert RAW not in json.dumps(status)
    WorkerStatus.model_validate(status)
    return status["observed"]["game_units"]


def test_a_game_killed_for_memory_reports_how_its_unit_ended(machine, layout):
    bridge_game(machine, {"MESSAGE_ID": OOM_KILLED, "MESSAGE": RAW},
                {"MESSAGE_ID": PROCESS_EXITED, "EXIT_CODE": "killed", "EXIT_STATUS": "9",
                 "MESSAGE": RAW},
                {"MESSAGE_ID": UNIT_FAILED, "UNIT_RESULT": "oom-kill", "MESSAGE": RAW})
    assert failed_episode(machine, layout) == (
        "unit 1: running=no main=killed/9 result=oom-kill journal_oom=yes")


def test_a_game_still_running_at_a_failure_reports_its_memory(machine, layout):
    game_cgroup(layout, {"memory.peak": "5134123008\n", "memory.current": "4831838208\n",
                         "memory.events": f"low 0\nhigh 0\nmax 2\noom 1\noom_kill 1\n{RAW} 7\n"})
    # Another unit's memory is never reported.
    game_cgroup(layout, {"memory.peak": "7\n", "memory.events": "oom_kill 7\n"},
                "bh-display.service")
    machine.control_groups = {f"{GAME}.service": f"/system.slice/{GAME}.service",
                              "bh-display.service": "/system.slice/bh-display.service"}
    bridge_game(machine, {"MESSAGE_ID": OOM_KILLED, "MESSAGE": RAW}, running=True)
    assert failed_episode(machine, layout) == (
        "unit 1: running=yes memory.peak=5134123008 memory.current=4831838208 oom=1 "
        "oom_kill=1 max=2 journal_oom=yes")
    # Every read is bounded, and the journal is asked for the parsed fields alone.
    reads = [(command, timeout) for command, timeout in zip(machine.commands, machine.timeouts,
                                                            strict=True)
             if command[0] in ("journalctl", "systemctl")]
    assert [command[:2] for command, _ in reads] == [["journalctl", "--unit=bh-game-*.service"],
                                                     ["systemctl", "show"]]
    assert all(timeout <= 30 for _, timeout in reads)
    journal = reads[0][0]
    assert "--output-fields=MESSAGE_ID,EXIT_CODE,EXIT_STATUS,UNIT_RESULT,UNIT" in journal
    assert [option for option in journal if option.startswith("--lines=")] == ["--lines=200"]


def unreadable_everywhere(machine, layout):
    bridge_game(machine, {"MESSAGE_ID": OOM_KILLED})
    machine.unreadable = {"systemctl", "journalctl"}


def running_check_unread(machine, layout):
    bridge_game(machine, {"MESSAGE_ID": OOM_KILLED})
    machine.unreadable = {"systemctl"}


def garbled_journal(machine, layout):
    machine.journals = {f"{GAME}.service": ["not json {"]}


def garbled_while_running(machine, layout):
    machine.control_groups = {f"{GAME}.service": "not a control group"}
    bridge_game(machine, {"MESSAGE_ID": "0" * 32}, running=True)


def odd_records_once_stopped(machine, layout):
    bridge_game(machine, {"EXIT_CODE": "exploded", "EXIT_STATUS": "9"},
                {"EXIT_CODE": "killed", "EXIT_STATUS": "nine"},
                {"UNIT_RESULT": "Out Of Memory!", "MESSAGE_ID": "0" * 32})


def odd_counts_while_running(machine, layout):
    game_cgroup(layout, {"memory.peak": "a lot\n", "memory.events": "oom 0\nmax many\n"})
    machine.control_groups = {f"{GAME}.service": f"/system.slice/{GAME}.service"}
    bridge_game(machine, {"MESSAGE_ID": "0" * 32}, running=True)


@pytest.mark.parametrize(("breakage", "game_units"), [
    (unreadable_everywhere, "unavailable"),
    (running_check_unread,
     "unit 1: running=unavailable main=unavailable result=unavailable journal_oom=yes"),
    (garbled_journal, "unavailable"),
    (garbled_while_running,
     "unit 1: running=yes memory.peak=unavailable memory.current=unavailable oom=unavailable "
     "oom_kill=unavailable max=unavailable journal_oom=no"),
    (odd_records_once_stopped,
     "unit 1: running=no main=unavailable result=unavailable journal_oom=no"),
    (odd_counts_while_running,
     "unit 1: running=yes memory.peak=unavailable memory.current=unavailable oom=0 "
     "oom_kill=unavailable max=unavailable journal_oom=no"),
], ids=["unreadable", "running-unread", "garbled-journal", "garbled-running", "odd-records",
        "odd-counts"])
def test_a_value_the_worker_cannot_read_or_parse_is_unavailable(machine, layout, breakage,
                                                                game_units):
    breakage(machine, layout)
    assert failed_episode(machine, layout) == game_units


def breaks_at(stage, machine, layout):
    """Make the run fail at `stage`."""
    if stage == "display":
        machine.display_up = False
    elif stage == "lock":
        machine.exits = {"bh": 1}
    elif stage == "certificate":
        (layout.worker / "certificate.json").write_bytes(b"{}")
    elif stage == "episode":
        machine.episode_exit = 1
    else:
        machine.battery_exits = {"collect": 1}


def test_only_a_failure_in_the_episode_or_the_battery_reports_the_bridges_units(tmp_path):
    reported = {}
    for stage, kind in (("display", "play"), ("lock", "play"), ("certificate", "play"),
                        ("episode", "play"), ("battery", "certify")):
        layout = layout_in(tmp_path / stage)
        machine = FakeMachine(layout, Clock())
        bridge_game(machine, {"MESSAGE_ID": OOM_KILLED})
        breaks_at(stage, machine, layout)
        _, status, _ = run(machine, layout, kind=kind)
        reported[status["stage"]] = "game_units" in status["observed"]
    assert reported == {"display": False, "lock": False, "certificate": False, "episode": True,
                        "battery": True}


def test_a_failure_reports_capped_log_tails_without_the_token(machine, layout):
    watch = machine.watch

    def leaking(argv, **arguments):
        # Stands in for any output that carries the runtime's token.
        token = (layout.game / "token.txt").read_text()
        (layout.evidence / "display.err").write_text("x" * 5000 + f"\ntoken={token}\n")
        return watch(argv, **arguments)

    machine.watch = leaking
    machine.episode_exit = 1
    _, status, runner = run(machine, layout)
    tail = status["evidence"]["display_stderr"]
    assert len(tail) <= worker.TAIL_CHARS and tail.endswith("token=[token]\n")
    assert runner.token not in json.dumps(status)
    assert set(status["evidence"]) == {"display_stderr"}
    WorkerStatus.model_validate(status)


def test_an_existing_account_is_reused(machine, layout):
    machine.user_exists = True
    code, _, _ = run(machine, layout)
    assert code == 0 and not [c for c in machine.commands if c[0] == "useradd"]
    assert stat.S_IMODE(layout.evidence.stat().st_mode) == 0o700


def test_an_unexpected_error_is_reported_as_a_failed_stage(machine, layout):
    machine.broken = "useradd"
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "user", "unexpected RuntimeError")


def arguments_with(**changes):
    """A play job's arguments with each named option's value changed, or dropped for None."""
    argv = job_arguments()
    for name, value in changes.items():
        option = argv.index(f"--{name.replace('_', '-')}")
        if value is None:
            del argv[option:option + 2]
        else:
            argv[option + 1] = value
    return argv


@pytest.mark.parametrize("argv", [
    [],
    ["--help"],
    arguments_with(bundle_name="../escape"),
    arguments_with(deadline="2026-11-24T14:00:00"),
    arguments_with(kind="inspect"),
    arguments_with(harness_bytes=None, harness_sha256=None),
    arguments_with(harness_sha256=None),
    arguments_with(certificate_bytes=None, certificate_sha256=None),
    arguments_with(certificate_sha256=None),
    arguments_with(kind="certify"),
    arguments_with(kind="certify", harness_bytes=None, harness_sha256=None,
                   certificate_bytes=None, certificate_sha256=None),
], ids=["none", "help", "bundle-name", "naive-deadline", "kind", "no-harness", "half-harness",
        "play-without-certificate", "half-certificate", "certify-with-certificate",
        "certify-without-harness"])
def test_bad_arguments_are_reported_in_the_status_file_not_by_a_bare_exit(machine, layout,
                                                                          argv):
    assert worker.main(argv, machine=machine, layout=layout) == 1
    status = json.loads(layout.status.read_text())
    assert (status["state"], status["stage"], status["reason"]) == (
        "failed", "packages", "bad arguments")
    assert machine.commands == [["dpkg-query", "-W", "-f", "${binary:Package}=${Version}\\n"]]


@pytest.mark.parametrize("name", ["worker.py", "harness_setup.py", "certify.py", "episode.py"])
def test_the_worker_and_its_stages_import_only_the_standard_library(name):
    path = Path(worker.__file__).with_name(name)
    assert path.is_file()
    tree = ast.parse(path.read_text())
    assert not [node for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.level], "no relative import"
    imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom)}
    assert imported and imported <= sys.stdlib_module_names


STAGE_FILES = ("harness_setup", "episode", "certify")


@pytest.mark.parametrize(("kind", "missing"), [("play", "harness_setup"), ("play", "episode"),
                                               ("certify", "certify")])
def test_a_missing_stages_file_fails_at_packages_before_any_install(machine, layout, tmp_path,
                                                                    monkeypatch, kind,
                                                                    missing):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for name in STAGE_FILES:
        if name != missing:
            source = Path(worker.__file__).with_name(f"{name}.py")
            (elsewhere / f"{name}.py").write_text(source.read_text())
    monkeypatch.setattr(worker, "__file__", str(elsewhere / "worker.py"))
    code, status, _ = run(machine, layout, kind=kind)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "packages", f"{missing} unreadable")
    assert [c[0] for c in machine.commands] == ["dpkg-query"]


def test_the_stages_are_the_files_beside_the_worker(machine, layout, tmp_path, monkeypatch):
    beside = tmp_path / "beside"
    beside.mkdir()
    for name in STAGE_FILES:
        source = Path(worker.__file__).with_name(f"{name}.py").read_text()
        changed = '\nCONFIG = "configs/beside.yaml"\n' if name == "episode" else ""
        (beside / f"{name}.py").write_text(source + changed)
    monkeypatch.setattr(worker, "__file__", str(beside / "worker.py"))
    code, _, _ = run(machine, layout)
    ((argv, _, _),) = machine.watched
    assert (code, argv[argv.index("--config") + 1]) == (
        0, str(layout.worker / "harness" / "configs" / "beside.yaml"))


def test_the_shipped_pins_are_the_public_pilot_downloads():
    pins = tomllib.loads((Path(worker.__file__).parent / "pins.toml").read_text())
    assert [(p["name"], p["bytes"], p["sha256"], p["use"]) for p in pins["downloads"]] == [
        ("GE-Proton11-14-x86_64.tar.gz", 598620532,
         "26bcea3324b68dee68bf6b9b005f4425cdb9c29872e126d790df5abfebe332a8", "runner"),
        ("python3-umu-launcher_1.4.4-1_amd64_ubuntu-noble.deb", 661336,
         "86b7a234f77fbcd13699654656192a12ed3852ec2bcc721506ae4f91436b3793", "package"),
        ("umu-launcher_1.4.4-1_all_ubuntu-noble.deb", 12954,
         "8d11aa5bf0edaa988a4cbb04a1414a3d2249128913e6130e6a2a8528c9ef31b1", "package"),
    ]
    assert all(p["url"].startswith("https://github.com/") and p["url"].endswith("/" + p["name"])
               for p in pins["downloads"])
    assert len(pins["apt_packages"]) == 23
    assert {"xvfb", "mesa-utils", "bubblewrap", "python3"} <= set(pins["apt_packages"])


def test_the_controller_starts_the_worker_where_the_worker_expects_to_be():
    layout = worker.Layout()
    assert (install.WORKER_DIR, install.WORKER_FILES) == (
        str(layout.worker), ("worker.py", "harness_setup.py", "pins.toml"))
    assert install.KIND_FILES == {kind: f"{name}.py" for kind, name in worker.KIND_FILES.items()}
    assert str(layout.status) in install.STATUS_COMMAND
    deadline = START + timedelta(hours=2)
    bundle = Bundle(path=Path("/stand-in") / "bundle.tar", name="bundle.tar",
                    bytes=len(BUNDLE), sha256=sha256(BUNDLE))
    harness = Harness(commit="5eed" * 10, bytes=len(HARNESS), sha256=sha256(HARNESS),
                      native_fingerprint="0" * 64)
    certificate = CertificateUsed(generation="r0.stored00", bytes=len(CERTIFICATE),
                                  sha256=sha256(CERTIFICATE))
    command = shlex.split(install.start_command(bundle, deadline, "play", harness, certificate))
    script = command.index(f"{layout.worker}/worker.py")
    assert command[script - 2:script] == ["/usr/bin/python3", "-I"]
    parsed = worker.parse_job(command[script + 1:])
    assert (parsed.kind, parsed.bundle_name, parsed.bundle_bytes, parsed.deadline) == (
        "play", "bundle.tar", len(BUNDLE), deadline)
    assert (parsed.harness_bytes, parsed.harness_sha256) == (len(HARNESS), sha256(HARNESS))
    assert (parsed.certificate_bytes, parsed.certificate_sha256) == (
        len(CERTIFICATE), sha256(CERTIFICATE))


def test_the_machine_names_a_command_that_times_out_or_cannot_start(tmp_path):
    machine = worker.Machine()
    assert machine.run(["true"]).returncode == 0
    with pytest.raises(worker.StageFailed, match="false exit 1"):
        machine.run(["false"])
    assert machine.run(["false"], check=False).returncode == 1
    with pytest.raises(worker.StageFailed, match="sleep timed out"):
        machine.run(["sleep", "5"], timeout=0.1)
    with pytest.raises(worker.StageFailed, match="could not start"):
        machine.run([str(tmp_path / "missing")])
    assert machine.display_answers(tmp_path / "no-socket") is False

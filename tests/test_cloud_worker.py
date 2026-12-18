"""The worker's shared stages on a fake machine: no root, apt, network, display, game or
harness command.

Each test runs the worker against a temporary layout, as a play job unless it names the
certify job. The fake machine records every command, simulates what the commands would
leave on disk and serves the pinned downloads from memory. It lives in `worker_support`.
"""

import ast
import hashlib
import io
import json
import os
import stat
import sys
import time
import tomllib
from datetime import timedelta
from pathlib import Path

import pytest
from cloud_support import worker_invocations
from worker_support import (
    BUILD,
    BUNDLE,
    CERTIFICATE,
    GAME_ID,
    HARNESS,
    PACKAGE,
    START,
    Clock,
    FakeMachine,
    during_episode,
    harness_leaves,
    job_arguments,
    layout_in,
    run,
    set_up,
)

from balatro_horizons.cloud import install
from balatro_horizons.cloud.access import Bundle
from balatro_horizons.cloud.ledger import CertificateUsed, GameRecord, Harness, WorkerStatus
from balatro_horizons.cloud.worker import worker

# The message IDs systemd gives its records about a unit.
OOM_KILLED = "fe6faa94e7774663a0da52717891d8ef"
UNIT_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"
PROCESS_EXITED = "98e322203f7a4ed290d09fe03c09fe15"
# Free text, standing in for what a journal record or a cgroup file could hold.
RAW = "raw text that never reaches a status"
# A game unit the Linux bridge starts for the episode, named for its instance.
GAME = "bh-game-" + "1a" * 16
# The image's units that change packages on their own schedule.
UPGRADES = ("apt-daily.timer", "apt-daily-upgrade.timer", "apt-daily.service",
            "apt-daily-upgrade.service", "unattended-upgrades.service")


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


def setup_status(layout):
    return json.loads(layout.setup_status.read_text())


def package_commands(machine):
    return [c for c in machine.commands if c[0] in ("dpkg", "apt-get")]


def test_setup_masks_the_image_s_package_upgrades_and_proves_them_off_before_its_own_apt(
        machine, layout):
    assert set_up(machine, layout) == 0
    first = machine.commands.index(package_commands(machine)[0])
    before = machine.commands[:first]
    assert ["systemctl", "mask", *UPGRADES] in before
    assert machine.masked == set(UPGRADES)
    # Each unit is read back as masked before any package command runs.
    assert sorted(c[-1] for c in before if c[:2] == ["systemctl", "is-enabled"]) == sorted(
        UPGRADES)


@pytest.mark.parametrize("unit", UPGRADES)
def test_setup_fails_closed_when_an_upgrade_unit_is_not_proved_masked(machine, layout, unit):
    machine.unmaskable = {unit}
    assert set_up(machine, layout) == 1
    status = setup_status(layout)
    assert (status["state"], status["stage"], status["reason"]) == (
        "failed", "packages", "package upgrades not held")
    assert not package_commands(machine)


def test_setup_fails_closed_when_the_upgrade_units_cannot_be_read(machine, layout):
    machine.unreadable = {"systemctl"}
    assert set_up(machine, layout) == 1
    assert setup_status(layout)["state"] == "failed"
    assert not package_commands(machine)


def test_setup_waits_for_an_upgrade_already_running_to_end_before_its_own_apt(machine, layout):
    machine.units["apt-daily-upgrade.service"] = True
    sleep = machine.sleep
    waited = []

    def upgrade_ends(seconds):
        sleep(seconds)
        waited.append(package_commands(machine))
        machine.units["apt-daily-upgrade.service"] = False

    machine.sleep = upgrade_ends
    assert set_up(machine, layout) == 0
    assert waited and waited[0] == []


def test_setup_fails_closed_when_an_upgrade_is_still_running_at_its_limit(machine, layout):
    machine.units["apt-daily-upgrade.service"] = True
    assert set_up(machine, layout) == 1
    status = setup_status(layout)
    assert (status["state"], status["stage"], status["reason"]) == (
        "failed", "packages", "package upgrades still running")
    assert not package_commands(machine)


def digest(listing):
    return hashlib.sha256("\n".join(sorted(filter(None, listing.split("\n")))).encode()).hexdigest()


# The keys of a status's observed record that the previous release's reader accepts, as it
# declares them. A record a game keeps must still read under it after a rollback.
EARLIER_OBSERVED = {"kernel", "packages_sha256", "steamrt4", "game_version", "renderer",
                    "cloud_init", "seed", "game_unit", "game_units", "request_ledger_bytes",
                    "game_log", "check_cleanup"}


def test_a_game_s_package_hash_stays_the_digest_at_its_end(machine, layout):
    """Earlier records compare this field across runs as one final digest, so packages that
    change before or during a game show only in the digest at its end."""
    setup = "python3=3.12.3\nxvfb=2:21.1.12\n"
    machine.packages = setup.encode()
    assert set_up(machine, layout) == 0
    machine.set_up = True
    started = setup + "libc6=2.39-0ubuntu8.6\n"
    machine.packages = started.encode()
    finished = started.replace("8.6", "8.7")
    during_episode(machine, lambda: setattr(machine, "packages", finished.encode()))
    _, status, _ = run(machine, layout)
    assert status["observed"]["packages_sha256"] == digest(finished)
    # No key beyond the earlier reader's.
    assert set(status["observed"]) <= EARLIER_OBSERVED
    assert set(WorkerStatus.model_fields["observed"].annotation.__args__[0].__args__) == (
        EARLIER_OBSERVED)


def test_the_final_report_observes_what_the_run_got(machine, layout):
    _, status, _ = run(machine, layout)
    observed = status["observed"]
    # The bridge's games fetch steamrt4 under the run's home, and the worker reads its build.
    assert observed["steamrt4"] == f"steamrt4: {BUILD}"
    assert observed["cloud_init"] == "exit 0: status: done\nerrors: []\n"
    assert observed["renderer"].startswith("exit 0: OpenGL renderer string: llvmpipe")
    listing = hashlib.sha256(b"python3=3.12.3\nxvfb=2:21.1.12").hexdigest()
    assert observed["packages_sha256"] == listing
    assert observed["kernel"]


@pytest.mark.parametrize("data,reason", [(PACKAGE + b"!", "umu.deb size mismatch"),
                                         (PACKAGE[::-1], "umu.deb sha256 mismatch")])
def test_every_download_is_checked_before_anything_is_installed(machine, layout, data, reason):
    machine.files["https://downloads.invalid/umu.deb"] = data
    code = set_up(machine, layout)
    status = json.loads(layout.setup_status.read_text())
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
    display = machine.started(f"bh-display-{GAME_ID}")
    assert "--property=RuntimeMaxSec=1000" in display
    assert display[-7:] == ["Xvfb", ":99", "-screen", "0", "1280x720x24", "-nolisten", "tcp"]
    # The worker starts no game unit of its own: the episode's games are the bridge's.
    assert [c for c in machine.commands if "--unit=bh-game" in c] == []


def test_nothing_starts_once_the_run_deadline_has_passed(machine, layout):
    code, status, _ = run(machine, layout, deadline=START - timedelta(seconds=1))
    assert (code, status["stage"], status["reason"]) == (1, "display", "deadline passed")
    assert not [c for c in machine.commands if c[0] == "systemd-run"]


def test_renderer_probe_does_not_open_a_login_session_on_a_reusable_worker(machine, layout):
    _, status, _ = run(machine, layout, deadline=START + timedelta(seconds=10))
    probe = machine.started(f"bh-display-{GAME_ID}-probe")
    assert {"--quiet", "--wait", "--pipe", "--collect", "--property=RuntimeMaxSec=10",
            f"--property=User={worker.RUN_USER}", "--property=KeyringMode=private"} <= set(probe)
    assert probe[-2:] == ["glxinfo", "-B"]
    assert all("runuser" not in command for command in machine.commands)
    assert status["observed"]["renderer"].startswith("exit 0: OpenGL renderer")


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
        machine.units[f"bh-display-{GAME_ID}"] = False

    machine.start = exits
    code, status, _ = run(machine, layout)
    assert (status["stage"], status["reason"]) == ("display", "display exited")
    assert machine.clock.now == START


def bridge_game(machine, *records, running=False):
    """A game unit the bridge started for the episode, with its records in the journal."""
    machine.journals[f"{GAME}.service"] = [{"UNIT": f"{GAME}.service", **record}
                                           for record in records]
    during_episode(machine, lambda: machine.units.update({GAME: running}))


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
        "unit 1: running=no main=killed/9 result=oom-kill journal_oom=yes stop=none")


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
        "oom_kill=1 max=2 journal_oom=yes stop=none")
    # Every read is bounded, and the journal is asked for the parsed fields alone.
    reads = [(command, timeout) for command, timeout, (_, stage)
             in zip(machine.commands, machine.timeouts, machine.stages, strict=True)
             if command[0] in ("journalctl", "systemctl") and stage == "episode"]
    # The failure's diagnostics alone: the capture reads how the unit ended in its own
    # child process, off the worker's path.
    assert [command[:2] for command, _ in reads] == [
        ["journalctl", "--unit=bh-game-*.service"], ["systemctl", "show"],
        ["journalctl", f"_SYSTEMD_UNIT={GAME}.service"]]
    assert all(timeout <= 30 for _, timeout in reads)
    journal = reads[0][0]
    assert "--output-fields=MESSAGE_ID,EXIT_CODE,EXIT_STATUS,UNIT_RESULT,UNIT" in journal
    assert [option for option in journal if option.startswith("--lines=")] == ["--lines=200"]


def unreadable_everywhere(machine, layout):
    bridge_game(machine, {"MESSAGE_ID": OOM_KILLED})
    during_episode(machine, lambda: machine.unreadable.update({"systemctl", "journalctl"}))


def running_check_unread(machine, layout):
    bridge_game(machine, {"MESSAGE_ID": OOM_KILLED})
    during_episode(machine, lambda: machine.unreadable.add("systemctl"))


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
     "unit 1: running=unavailable main=unavailable result=unavailable journal_oom=yes stop=none"),
    (garbled_journal, "unavailable"),
    (garbled_while_running,
     "unit 1: running=yes memory.peak=unavailable memory.current=unavailable oom=unavailable "
     "oom_kill=unavailable max=unavailable journal_oom=no stop=none"),
    (odd_records_once_stopped,
     "unit 1: running=no main=unavailable result=unavailable journal_oom=no stop=none"),
    (odd_counts_while_running,
     "unit 1: running=yes memory.peak=unavailable memory.current=unavailable oom=0 "
     "oom_kill=unavailable max=unavailable journal_oom=no stop=none"),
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
        (layout.game_dir / "certificate.json").write_bytes(b"{}")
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
        observed = status["observed"]
        reported[status["stage"]] = all(
            name in observed for name in ("game_units", "request_ledger_bytes", "game_log"))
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


SNAPSHOT = f"private/linux-game/{GAME.removeprefix('bh-game-')}.stop.json"
STOPPED_BY_THE_HARNESS = ({"MESSAGE_ID": PROCESS_EXITED, "EXIT_CODE": "exited",
                           "EXIT_STATUS": "241"},
                          {"MESSAGE_ID": UNIT_FAILED, "UNIT_RESULT": "exit-code"})


def test_a_failure_reports_how_systemd_saw_each_game_unit_just_before_its_stop(machine,
                                                                              layout):
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    harness_leaves(machine, layout, harness=[(SNAPSHOT, json.dumps({
        "attempt": "1", "at": "1764928800",
        "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
        "Result": "success", "ExecMainCode": "0", "ExecMainStatus": "0",
        "MemoryPeak": "5134123008", "MemoryCurrent": "4831838208",
        "oom": "0", "oom_kill": "0", "max": "0", "procs": "7",
        "comms": "Balatro.exe\nwineserver\numu-run\nservices.exe\nplanted-secret-sentinel"}))])
    line = failed_episode(machine, layout)
    assert line == (
        "unit 1: running=no main=exited/241 result=exit-code journal_oom=no "
        "stop.attempt=1 stop.at=1764928800 "
        "stop.load=loaded stop.active=active stop.sub=running stop.result=success "
        "stop.main=none/0 stop.memory.peak=5134123008 stop.memory.current=4831838208 "
        "stop.oom=0 stop.oom_kill=0 stop.max=0 stop.procs=7 "
        "stop.comm=Balatro.exe:1,wineserver:1,umu-run:1,pv-adverb:0,other:2")
    assert "planted" not in line


def test_a_unit_line_with_each_value_at_its_widest_likely_size_fits_its_cap(machine, layout):
    # The longest names on each list, a memory count at the unit's limit, a clock reading
    # of ten digits, and three-digit event and process counts. Twenty-digit counts, which
    # the closed values allow, would run past the cap and be cut.
    bridge_game(machine, {"MESSAGE_ID": PROCESS_EXITED, "EXIT_CODE": "exited",
                          "EXIT_STATUS": "255"},
                {"MESSAGE_ID": UNIT_FAILED, "UNIT_RESULT": "exec-condition"})
    limit = "6979321856"
    harness_leaves(machine, layout, harness=[(SNAPSHOT, json.dumps({
        "attempt": "99", "at": "9999999999", "LoadState": "bad-setting",
        "ActiveState": "deactivating", "SubState": "dead-before-auto-restart",
        "Result": "start-limit-hit", "ExecMainCode": "1", "ExecMainStatus": "255",
        "MemoryPeak": limit, "MemoryCurrent": limit, "oom": "999", "oom_kill": "999",
        "max": "999", "procs": "999",
        "comms": "".join(f"{name}\n" * 13 for name in (
            "Balatro.exe", "wineserver", "umu-run", "pv-adverb", "other-name"))}))])
    line = failed_episode(machine, layout).removeprefix("unit 1: ")
    assert line.endswith("other:13")
    assert len(line) <= worker.load_beside("diagnostics").UNIT_LINE_CHARS


def test_the_listed_process_names_include_the_games_executable_as_the_kernel_cuts_it():
    names = getattr(worker.load_beside("diagnostics"), "PROCESS_NAMES", ())
    assert worker.GAME_EXECUTABLE[:15] in names


ALL_UNAVAILABLE = ("stop.load=unavailable stop.active=unavailable stop.sub=unavailable "
                   "stop.result=unavailable stop.main=unavailable/unavailable "
                   "stop.memory.peak=unavailable stop.memory.current=unavailable "
                   "stop.oom=unavailable stop.oom_kill=unavailable stop.max=unavailable "
                   "stop.procs=unavailable stop.comm=unavailable")


@pytest.mark.parametrize(("text", "reported"), [
    # A unit that had ended on its own, then off-list values and values the bridge never got.
    (json.dumps({"attempt": "2", "at": "a while ago",
                 "LoadState": "not-found", "ActiveState": RAW, "SubState": "dead",
                 "Result": "Out Of Memory!", "ExecMainCode": "4", "ExecMainStatus": "-1",
                 "MemoryPeak": "[not set]", "oom": 7}),
     "stop.attempt=2 stop.at=UNLISTED "
     "stop.load=not-found stop.active=UNLISTED stop.sub=dead stop.result=UNLISTED "
     "stop.main=UNLISTED/UNLISTED stop.memory.peak=UNLISTED stop.memory.current=unavailable "
     "stop.oom=unavailable stop.oom_kill=unavailable stop.max=unavailable "
     "stop.procs=unavailable stop.comm=unavailable"),
    # The bridge's probe timed out, so it kept only when it took the snapshot.
    (json.dumps({"attempt": "1", "at": "1764928800"}),
     f"stop.attempt=1 stop.at=1764928800 {ALL_UNAVAILABLE}"),
    ("{}", f"stop.attempt=unavailable stop.at=unavailable {ALL_UNAVAILABLE}"),
    ("not json {", "stop=unavailable"),
    (json.dumps(["LoadState", "loaded"]), "stop=unavailable"),
], ids=["closed", "probe-timed-out", "empty", "garbled", "not-an-object"])
def test_each_snapshot_value_is_closed_and_an_unreadable_snapshot_is_unavailable(
        machine, layout, text, reported):
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    harness_leaves(machine, layout, harness=[(SNAPSHOT, text)])
    assert failed_episode(machine, layout) == (
        f"unit 1: running=no main=exited/241 result=exit-code journal_oom=no {reported}")


LOVELY_LOG = "Mods/lovely/log"


@pytest.mark.parametrize(("name", "ledger", "reported"), [
    ("request-ledger.json", lambda path, token: path.write_text("{}" * 21), "42"),
    (None, None, "none"),
    ("request-ledger.json", lambda path, token: path.symlink_to(path.parent / "token.txt"),
     "unavailable"),
    ("request-ledger.json.prev", lambda path, token: path.write_text("{}" * 9), "18"),
], ids=["written", "never-written", "link", "moved-aside"])
def test_a_bridge_failure_reports_the_request_ledgers_size(machine, layout, name, ledger,
                                                           reported):
    harness_leaves(machine, layout, game=[(name, ledger)] if ledger else [])
    failed_episode(machine, layout)
    status = json.loads(layout.status.read_text())
    assert status["observed"]["request_ledger_bytes"] == reported


@pytest.mark.parametrize("size", [100, 10_000], ids=["short", "long"])
def test_a_tail_reads_no_more_than_it_sought_back_over_while_the_file_grows(tmp_path, size):
    path = tmp_path / "growing.log"
    path.write_bytes(b"s" * size)

    class Growing(io.FileIO):
        """A file that grows by a megabyte between its size being read and its read."""

        def seek(self, *arguments):
            position = super().seek(*arguments)
            with open(self.name, "ab") as more:
                more.write(b"g" * 1_000_000)
            return position

    with Growing(path, "rb") as stream:
        assert worker.stream_tail(stream) == "s" * min(size, worker.TAIL_CHARS * 2)


# Stands in for an error's text: a path and a secret, which no log line or status may hold.
FAULT_TEXT = "/planted/fault/path planted-fault-text"


def broken_journal(monkeypatch, layout, machine):
    machine.broken = "journalctl"


def broken_snapshot_read(monkeypatch, layout, machine):
    loads = json.loads

    def failing(text, *arguments, **options):
        if isinstance(text, str) and '"attempt"' in text:
            raise RuntimeError(FAULT_TEXT)
        return loads(text, *arguments, **options)

    monkeypatch.setattr(json, "loads", failing)


def broken_ledger_read(monkeypatch, layout, machine):
    lstat = os.lstat

    def failing(path, *arguments, **options):
        if Path(path).name == "request-ledger.json":
            raise RuntimeError(FAULT_TEXT)
        return lstat(path, *arguments, **options)

    monkeypatch.setattr(os, "lstat", failing)


def broken_display_tail(monkeypatch, layout, machine):
    tail = worker.tail

    def failing(path):
        if path.name == "display.err":
            raise RuntimeError(FAULT_TEXT)
        return tail(path)

    monkeypatch.setattr(worker, "tail", failing)


def broken_log_folder(monkeypatch, layout, machine):
    scandir = os.scandir

    def failing(path=".", *arguments):
        # The game's log folder is the one read through its descriptor.
        if isinstance(path, int):
            raise RuntimeError(FAULT_TEXT)
        return scandir(path, *arguments)

    monkeypatch.setattr(os, "scandir", failing)


def broken_game_output(monkeypatch, layout, machine):
    def failing(argv, **arguments):
        raise RuntimeError(FAULT_TEXT)

    machine.read_output = failing


def without_output(game_log):
    return game_log.split(" output=")[0] + " output=unavailable"


def without_stop(game_units):
    return game_units.split(" stop.attempt=")[0] + " stop=unavailable"


def leaves_every_diagnostic(machine, layout):
    """A failed episode whose game unit, snapshot, ledger, display output and game log
    each give a value."""
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    harness_leaves(machine, layout, harness=[(SNAPSHOT, json.dumps({
        "attempt": "1", "at": "1764928800", "LoadState": "loaded", "ActiveState": "active"}))],
        game=[("request-ledger.json", "{}"),
              (f"{LOVELY_LOG}/lovely-2026.12.05-10.00.00.log", "INFO - [G] a line\n")])
    watch = machine.watch

    def with_display_output(argv, **arguments):
        (layout.evidence / "display.err").write_text("the display's output\n")
        return watch(argv, **arguments)

    machine.watch = with_display_output
    machine.episode_exit = 1


@pytest.mark.parametrize(("fault", "section", "field", "logged", "faulted"), [
    (broken_journal, "observed", "game_units", "game_units", lambda clean: "unavailable"),
    (broken_snapshot_read, "observed", "game_units", "game_units.stop", without_stop),
    (broken_ledger_read, "observed", "request_ledger_bytes", "request_ledger_bytes",
     lambda clean: "unavailable"),
    (broken_display_tail, "evidence", "display_stderr", "evidence.display_stderr",
     lambda clean: "unavailable"),
    (broken_log_folder, "observed", "game_log", "game_log", lambda clean: "unavailable"),
    (broken_game_output, "observed", "game_log", "game_log.output", without_output),
], ids=["game-units", "stop-snapshot", "ledger", "display-tail", "game-log", "game-output"])
def test_a_diagnostic_that_raises_reads_unavailable_and_changes_nothing_else(
        tmp_path, monkeypatch, capsys, fault, section, field, logged, faulted):
    statuses = {}
    for name in ("clean", "faulted"):
        layout = layout_in(tmp_path / name)
        machine = FakeMachine(layout, Clock())
        leaves_every_diagnostic(machine, layout)
        if name == "faulted":
            fault(monkeypatch, layout, machine)
        capsys.readouterr()
        escaped = None
        try:
            code, statuses[name], _ = run(machine, layout)
        except Exception as error:
            escaped = type(error).__name__
        assert escaped is None and code == 1
        monkeypatch.undo()
    clean, broken = statuses["clean"], statuses["faulted"]
    output = capsys.readouterr().out
    assert f" {logged} unavailable\n" in output
    assert FAULT_TEXT not in output and FAULT_TEXT not in json.dumps(broken)
    # The archive is packed and the status written either way; the archive's digest holds
    # the time it was packed, so only its presence is compared.
    assert clean.pop("evidence_archive") and broken.pop("evidence_archive")
    assert clean[section][field] != "unavailable"
    assert broken[section][field] == faulted(clean[section][field])
    broken[section][field] = clean[section][field]
    if fault is broken_journal:
        # Without the units, the game log's output counts have no unit to read.
        observed = broken["observed"]
        assert observed["game_log"] == without_output(clean["observed"]["game_log"])
        observed["game_log"] = clean["observed"]["game_log"]
    assert broken == clean
    WorkerStatus.model_validate(clean)


def test_the_controller_reads_a_status_with_or_without_the_new_diagnostics():
    # A status from a worker before this release, then one with the new fields; the worker
    # always comes from the controller's own package, so no earlier controller reads these.
    earlier = {"stage": "battery", "state": "failed", "reason": "bh evidence collect exit 1",
               "observed": {"game_units": "unit 1: running=no main=exited/241 "
                                          "result=exit-code journal_oom=no"},
               "evidence": {"stage_log": "a capped tail"}}
    later = {**earlier,
             "observed": {"game_units": "unit 1: running=no stop=none",
                          "request_ledger_bytes": "42",
                          "game_log": "log=read crash=no error=none where=none"}}

    def reads(status):
        try:
            return WorkerStatus.model_validate(status).model_dump(exclude_defaults=True) == status
        except ValueError:
            return False

    assert reads(earlier) and reads(later)
    # Unknown keys are still refused, the game log's text among them.
    assert not reads({**earlier, "evidence": {"game_log": "a tail"}})
    assert not reads({**earlier, "observed": {"game_output": "x"}})


def test_an_existing_account_is_removed_and_made_again(machine, layout):
    machine.user_exists = True
    code, _, _ = run(machine, layout)
    made = [c[0] for c in machine.commands if c[0] in ("userdel", "useradd")]
    assert code == 0 and made == ["userdel", "useradd"]
    assert stat.S_IMODE(layout.evidence.stat().st_mode) == 0o700


def test_an_unexpected_error_is_reported_as_a_failed_stage(machine, layout):
    machine.broken = "useradd"
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "user", "unexpected RuntimeError")


def arguments_with(**changes):
    """A play game's arguments with each named option's value changed, or dropped for None."""
    argv = ["game", *job_arguments()]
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
    job_arguments(),
    ["setup"],
    ["setup", "--worker-id", "../escape"],
    arguments_with(game_id="../escape"),
    arguments_with(assignment="0"),
    arguments_with(worker_id=None),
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
], ids=["none", "help", "no-mode", "setup-without-worker", "setup-worker-id", "game-id",
        "assignment", "no-worker-id", "bundle-name", "naive-deadline", "kind", "no-harness", "half-harness",
        "play-without-certificate", "half-certificate", "certify-with-certificate",
        "certify-without-harness"])
def test_bad_arguments_are_reported_in_the_status_file_not_by_a_bare_exit(machine, layout,
                                                                          argv):
    assert worker.main(argv, machine=machine, layout=layout) == 1
    status = json.loads(layout.status.read_text())
    assert (status["state"], status["stage"], status["reason"]) == (
        "failed", "packages", "bad arguments")
    assert machine.commands == [["dpkg-query", "-W", "-f", "${binary:Package}=${Version}\\n"]]


@pytest.mark.parametrize("name", ["worker.py", "diagnostics.py", "capture.py",
                                  "harness_setup.py", "certify.py", "episode.py"])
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


# The files the worker loads beside itself: its failure diagnostics, a play game's capture,
# its reset and the stages.
STAGE_FILES = ("diagnostics", "capture", "harness_setup", "reset", "episode", "certify")


def without(tmp_path, monkeypatch, missing):
    """The worker's files elsewhere, but `missing`."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for name in STAGE_FILES:
        if name != missing:
            source = Path(worker.__file__).with_name(f"{name}.py")
            (elsewhere / f"{name}.py").write_text(source.read_text())
    monkeypatch.setattr(worker, "__file__", str(elsewhere / "worker.py"))


@pytest.mark.parametrize("missing", ["diagnostics", "harness_setup"])
def test_a_missing_shared_file_fails_setup_at_packages_before_any_install(
        machine, layout, tmp_path, monkeypatch, missing):
    without(tmp_path, monkeypatch, missing)
    code = set_up(machine, layout)
    status = json.loads(layout.setup_status.read_text())
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "packages", f"{missing} unreadable")
    assert [c[0] for c in machine.commands] == ["dpkg-query"]


@pytest.mark.parametrize(("kind", "missing"), [("play", "diagnostics"), ("play", "reset"),
                                               ("play", "episode"), ("certify", "certify")])
def test_a_missing_file_fails_a_game_at_its_reset_before_anything_changes(
        machine, layout, tmp_path, monkeypatch, kind, missing):
    assert set_up(machine, layout) == 0
    del machine.commands[:]
    without(tmp_path, monkeypatch, missing)
    code, status, _ = run(machine, layout, setup=False, kind=kind)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "reset", f"{missing} unreadable")
    assert [c[0] for c in machine.commands] == ["dpkg-query"]


def test_the_stages_are_the_files_beside_the_worker(machine, layout, tmp_path, monkeypatch):
    beside = tmp_path / "beside"
    beside.mkdir()
    for name in STAGE_FILES:
        source = Path(worker.__file__).with_name(f"{name}.py").read_text()
        changed = '\nINSTALLED = "private/beside.json"\n' if name == "episode" else ""
        (beside / f"{name}.py").write_text(source + changed)
    monkeypatch.setattr(worker, "__file__", str(beside / "worker.py"))
    code, _, _ = run(machine, layout)
    assert code == 0 and (layout.worker / "harness" / "private" / "beside.json").is_file()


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
        str(layout.worker), ("worker.py", "reset.py", "diagnostics.py", "capture.py",
                             "harness_setup.py", "pins.toml"))
    assert install.KIND_FILES == {kind: f"{name}.py" for kind, name in worker.KIND_FILES.items()}
    reads = install.status_command(GAME_ID)
    layout.bind(GAME_ID)
    # The game's status first, then setup's.
    assert reads.index(str(layout.status)) < reads.index(str(layout.setup_status))
    deadline = START + timedelta(hours=2)
    bundle = Bundle(path=Path("/stand-in") / "bundle.tar", name="bundle.tar",
                    bytes=len(BUNDLE), sha256=sha256(BUNDLE))
    harness = Harness(commit="5eed" * 10, bytes=len(HARNESS), sha256=sha256(HARNESS),
                      native_fingerprint="0" * 64)
    certificate = CertificateUsed(generation="r0.stored00", bytes=len(CERTIFICATE),
                                  sha256=sha256(CERTIFICATE))
    command = install.start_command(bundle, deadline, "play", harness, certificate,
                                    game=GameRecord(game_id=GAME_ID, worker_id=GAME_ID,
                                                    state="assigned"),
                                    seconds=7200, memory=(3072, 512))
    _, setup, game = worker_invocations(command)
    assert setup[0] == "setup" and worker.parse_setup(setup[1:]).worker_id == GAME_ID
    assert game[0] == "game"
    parsed = worker.parse_job(game[1:])
    assert (parsed.game_id, parsed.assignment, parsed.worker_id) == (GAME_ID, 1, GAME_ID)
    assert (parsed.kind, parsed.bundle_name, parsed.bundle_bytes, parsed.deadline) == (
        "play", "bundle.tar", len(BUNDLE), deadline)
    assert (parsed.harness_bytes, parsed.harness_sha256) == (len(HARNESS), sha256(HARNESS))
    assert (parsed.certificate_bytes, parsed.certificate_sha256) == (
        len(CERTIFICATE), sha256(CERTIFICATE))
    # The cloud settings' game memory reserve and host floor, in MiB.
    assert (parsed.game_memory_reserve_mib, parsed.host_memory_floor_mib) == (3072, 512)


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


OLDER_GAME = "bh-game-" + "2b" * 16
GAME_OUTPUT = "\n".join([
    "PANIC: unprotected error in call to Lua API (not enough memory)",
    "wine: Unhandled page fault on read access to 0x00000000 at address 0x7b001234",
    "Unhandled exception: page fault on read access to 0x00000000 in 64-bit code",
    "wine: Unhandled stack overflow at address 0x7b005678",
    "wine: Unhandled illegal instruction at address 0x7b009abc",
    "planted-secret-sentinel /planted/abs/path",
]).encode()
NO_OUTPUT = ("output.panic=0 output.no_memory=0 output.unhandled_exception=0 "
             "output.page_fault=0 output.stack_overflow=0 output.illegal_instruction=0")


def failed_game_log(machine, layout):
    machine.episode_exit = 1
    code, status, _ = run(machine, layout)
    assert code == 1 and status["reason"] == "bh run exit 1"
    WorkerStatus.model_validate(status)
    return status["observed"].get("game_log", "")


def output_reads(machine):
    return [(command, timeout) for command, timeout
            in zip(machine.commands, machine.timeouts, strict=True)
            if any(part.startswith("_SYSTEMD_UNIT=") for part in command)]


def test_only_the_newest_game_units_output_is_counted_by_closed_markers(machine, layout):
    machine.journals[f"{OLDER_GAME}.service"] = [
        {"UNIT": f"{OLDER_GAME}.service", **record} for record in STOPPED_BY_THE_HARNESS]
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    machine.game_output = {f"{OLDER_GAME}.service": b"PANIC: unprotected error\n" * 5,
                           f"{GAME}.service": GAME_OUTPUT}
    game_log = failed_game_log(machine, layout)
    assert game_log.endswith(
        " output=read output.panic=1 output.no_memory=1 output.unhandled_exception=1 "
        "output.page_fault=1 output.stack_overflow=1 output.illegal_instruction=1")
    assert "planted" not in game_log
    assert output_reads(machine) == [
        (["journalctl", f"_SYSTEMD_UNIT={GAME}.service", "--output=cat", "--lines=2000",
          "--reverse", "--quiet", "--no-pager"], 5)]


def test_a_huge_game_output_is_read_only_to_its_cap(machine, layout):
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    line = b"PANIC: unprotected error\n"
    machine.game_output = {f"{GAME}.service": line * 40_000}
    game_log = failed_game_log(machine, layout)
    # The read stops at 256 KiB, and the partial line it ends in is not counted.
    assert f" output=cut output.panic={256 * 1024 // len(line)} " in game_log


def test_a_slow_game_output_read_reads_unavailable(machine, layout):
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    machine.slow_output = {f"{GAME}.service"}
    assert failed_game_log(machine, layout).endswith(" output=unavailable")


def test_without_a_game_unit_the_output_reads_none(machine, layout):
    assert failed_game_log(machine, layout).endswith(" output=none")
    assert output_reads(machine) == []


def test_an_empty_game_output_counts_nothing(machine, layout):
    bridge_game(machine, *STOPPED_BY_THE_HARNESS)
    assert failed_game_log(machine, layout).endswith(f" output=read {NO_OUTPUT}")


def machine_read(script, *, timeout=5, limit=1024):
    read = getattr(worker.Machine(), "read_output", None)
    assert read is not None
    return read([sys.executable, "-I", "-c", script], timeout=timeout, limit=limit)


def test_the_machines_read_stops_a_command_at_its_byte_cap():
    started = time.monotonic()
    read = machine_read("import sys\nwhile True: sys.stdout.write('x' * 4096)", limit=10_000)
    assert read == (b"x" * 10_000, True)
    assert time.monotonic() - started < 5


def test_the_machines_read_gives_up_on_a_slow_command_at_its_timeout():
    started = time.monotonic()
    assert machine_read("import time\nprint('early', flush=True)\ntime.sleep(30)",
                        timeout=0.5) is None
    assert time.monotonic() - started < 5


def test_the_machines_read_gives_a_finished_commands_output_and_refuses_a_failed_one(capsys):
    assert machine_read("print('done')") == (b"done\n", False)
    assert machine_read("print('partial'); raise SystemExit(3)") is None
    # The log names the program alone, never its arguments, such as a unit's instance.
    logged = [line.split(" ", 1)[1] for line in capsys.readouterr().out.splitlines()]
    assert logged == [f"run {Path(sys.executable).name}"] * 2

"""What a play game keeps, privately in its episode, of how its game process ran: the request
ledger's and the game log's tails, how the host stood as the episode began and how the
game's unit ended, packed before the cleanup deletes what was copied."""

import hashlib
import inspect
import json
import os
import tarfile
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cloud_support import FakeClock, episode_members
from test_cloud_seeded_worker import SEEDED, fake_play
from test_cloud_worker_check import push_seed
from worker_support import (
    EPISODE_ID,
    START,
    Clock,
    FakeMachine,
    harness_leaves,
    layout_in,
    run,
)

from balatro_horizons.cloud import install, results, stores
from balatro_horizons.cloud.ledger import Archive, WorkerStatus
from balatro_horizons.cloud.settings import CloudSettings
from balatro_horizons.cloud.worker import worker
from balatro_horizons.harness import game_memory

capture = worker.load_beside("capture")
diagnostics = worker.load_beside("diagnostics")

GAME = "bh-game-" + "1a" * 16
EARLIER = "bh-game-" + "2b" * 16
LOG = "Mods/lovely/log/lovely-2026.11.24-12.00.00.log"
# What the ledger and the log could hold that must never leave the private folder.
SENTINEL = "private-sentinel-never-public"
PRIVATE = f"private_runs/{EPISODE_ID}/"


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def at(seconds):
    """A journal timestamp `seconds` after the episode began, in microseconds."""
    return str(int(START.timestamp() * 1_000_000) + seconds * 1_000_000)


def unit_records(machine, unit, *records):
    machine.journals[f"{unit}.service"] = [{"UNIT": f"{unit}.service", **record}
                                           for record in records]


def packed(layout):
    """The archive's members by name, and each private capture file's bytes."""
    with tarfile.open(layout.game_dir / "evidence.tar.gz") as archive:
        return {member.name: archive.extractfile(member).read()
                for member in archive.getmembers()}


def record_of(members):
    return json.loads(members[PRIVATE + capture.RECORD])


def game_ends_mid_action(machine, layout, ledger=SENTINEL, log=SENTINEL):
    """The game wrote its ledger and log, then went away during an action: `bh run` exits 1."""
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, ledger), (LOG, log)])
    machine.episode_exit = 1
    code, status, _ = run(machine, layout)
    assert (code, status["reason"]) == (1, "bh run exit 1")
    return status, packed(layout)


def test_a_game_that_ends_mid_action_keeps_its_ledger_log_and_record(machine, layout):
    unit_records(machine, GAME,
                 {"MESSAGE_ID": capture.STOP_BEGAN, "__REALTIME_TIMESTAMP": at(10)},
                 {"MESSAGE_ID": "98e322203f7a4ed290d09fe03c09fe15", "EXIT_CODE": "exited",
                  "EXIT_STATUS": "241", "__REALTIME_TIMESTAMP": at(11)},
                 {"MESSAGE_ID": capture.STOP_FINISHED, "__REALTIME_TIMESTAMP": at(12)})
    _, members = game_ends_mid_action(machine, layout)
    assert members[PRIVATE + capture.LEDGER_COPY] == SENTINEL.encode()
    assert members[PRIVATE + capture.LOG_COPY] == SENTINEL.encode()
    record = record_of(members)
    assert record["request_ledger"] == record["game_log"] == {
        "bytes": len(SENTINEL), "cut": "no"}
    # A stop job began before the main process exited: something stopped the unit.
    assert record["unit_end"] == {
        "stop_began_at": int(at(10)), "process_exited_at": int(at(11)), "main": "exited/241",
        "out_of_memory_at": "none", "stop_finished_at": int(at(12)),
        "stop_before_exit": "yes"}


def test_a_process_that_ended_first_and_a_memory_kill_read_as_such(machine, layout):
    unit_records(machine, GAME,
                 {"MESSAGE_ID": diagnostics.OOM_KILLED, "__REALTIME_TIMESTAMP": at(5)},
                 {"EXIT_CODE": "killed", "EXIT_STATUS": "9", "__REALTIME_TIMESTAMP": at(6)},
                 {"MESSAGE_ID": capture.STOP_BEGAN, "__REALTIME_TIMESTAMP": at(9)})
    _, members = game_ends_mid_action(machine, layout)
    end = record_of(members)["unit_end"]
    assert (end["main"], end["out_of_memory_at"], end["stop_before_exit"]) == (
        "killed/9", int(at(5)), "no")


def test_a_unit_from_an_earlier_game_on_the_worker_is_never_this_games(machine, layout):
    unit_records(machine, EARLIER, {"EXIT_CODE": "exited", "EXIT_STATUS": "241",
                                    "__REALTIME_TIMESTAMP": at(-600)})
    _, members = game_ends_mid_action(machine, layout)
    assert record_of(members)["unit_end"] == "none"


def test_recovered_game_keeps_the_failed_engines_exit_privately(machine, layout):
    unit_records(machine, EARLIER, {"MESSAGE_ID": diagnostics.OOM_KILLED,
                                    "__REALTIME_TIMESTAMP": at(5)})
    unit_records(machine, GAME, {"EXIT_CODE": "exited", "EXIT_STATUS": "0",
                                 "__REALTIME_TIMESTAMP": at(20)})
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    code, status, _ = run(machine, layout)
    record = record_of(packed(layout))
    assert code == 0 and record["unit_end"]["main"] == "exited/0"
    earlier, = record["prior_unit_ends"]
    assert earlier["out_of_memory_at"] == int(at(5))
    assert "prior_unit_ends" not in str(status) and EARLIER not in str(record)


def test_the_host_as_the_episode_began_is_kept_in_numbers(machine, layout):
    (layout.games / "earlier-game").mkdir()
    for pid, name, pages in (("10", "Xvfb", 100), ("11", "python3", 50), ("12", "python3", 30)):
        (layout.proc_root / pid).mkdir()
        (layout.proc_root / pid / "comm").write_text(name + "\n")
        (layout.proc_root / pid / "statm").write_text(f"999 {pages} 0 0 0 0 0\n")
    (layout.proc_root / "self").mkdir()
    _, members = game_ends_mid_action(machine, layout)
    host = record_of(members)["host_start"]
    page = capture.mmap.PAGESIZE
    assert host["order_on_worker"] == 2
    assert (host["memory_available"], host["swap_used"]) == (6_000_000 * 1024, 600 * 1024)
    # The host's total and the cap the worker asked the bridge for, which the test host's
    # total clamps to the floor. The cap the kernel applied is the harness's to sample.
    assert (host["memory_total"], host["game_memory_max_requested"]) == (
        8_000_000 * 1024, 6656 << 20)
    assert "game_memory_max" not in host
    assert host["process_count"] == 3
    assert list(host["processes"]) == ["Xvfb", "python3"]
    assert host["processes"]["python3"] == {"count": 2, "resident": 80 * page}
    assert all(isinstance(host[name], int) for name in (
        "shared_memory_used", "temporary_filesystem_used"))


def test_new_scripts_with_a_legacy_harness_record_a_requested_cap_and_no_applied_one(
        machine, layout):
    # A harness pinned before the cap followed the host samples no applied cap, and its
    # bridge ignores the requested one. The capture names only the cap requested, and the
    # samples are kept as that harness wrote them, so a reader finds the applied cap unknown.
    legacy = ('{"decision": 0, "unit_memory_current": "4000000000", '
              '"unit_memory_peak": "5000000000"}\n')
    machine.store_files[f"{capture.SAMPLES_FOLDER}/{EPISODE_ID}/{capture.SAMPLES}"] = legacy
    _, members = game_ends_mid_action(machine, layout)
    host = record_of(members)["host_start"]
    assert host["game_memory_max_requested"] == 6656 << 20
    assert not [key for key in host if key.startswith("game_memory_max")
                and key != "game_memory_max_requested"]
    assert members[PRIVATE + capture.SAMPLES] == legacy.encode()


def test_every_capture_is_bounded(machine, layout):
    for pid in range(capture.PROCESS_NAMES_KEPT + 5):
        (layout.proc_root / str(pid + 1)).mkdir()
        (layout.proc_root / str(pid + 1) / "comm").write_text(f"name-{pid}\n")
    ledger = "l" * (capture.LEDGER_BYTES + 10)
    log = "g" * (diagnostics.GAME_LOG_TAIL_BYTES + 10)
    _, members = game_ends_mid_action(machine, layout, ledger=ledger, log=log)
    assert len(members[PRIVATE + capture.LEDGER_COPY]) == capture.LEDGER_BYTES
    assert len(members[PRIVATE + capture.LOG_COPY]) == diagnostics.GAME_LOG_TAIL_BYTES
    record = record_of(members)
    assert record["request_ledger"]["cut"] == record["game_log"]["cut"] == "yes"
    assert len(record["host_start"]["processes"]) == capture.PROCESS_NAMES_KEPT
    assert len(members[PRIVATE + capture.RECORD]) < 16 * 1024


def test_nothing_captured_reaches_the_status_or_the_public_folder(machine, layout):
    status, members = game_ends_mid_action(machine, layout)
    assert SENTINEL not in json.dumps(status)
    WorkerStatus.model_validate(status)
    assert not any(SENTINEL.encode() in data for name, data in members.items()
                   if not name.startswith(PRIVATE))
    assert not any(name.startswith(("public_runs/", "review/")) and "game-" in name
                   for name in members)


def test_a_finished_game_keeps_its_capture_too(machine, layout):
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    code, _, _ = run(machine, layout)
    members = packed(layout)
    assert code == 0 and members[PRIVATE + capture.LEDGER_COPY] == SENTINEL.encode()
    assert record_of(members)["game_log"] == "none"


def test_a_capture_that_fails_never_changes_the_game(machine, layout, monkeypatch):
    def broken(*arguments):
        raise RuntimeError("the capture broke")

    monkeypatch.setattr(capture.Capture, "augment", broken)
    the_capture_module(monkeypatch)
    code, status, _ = run(machine, layout)
    assert (code, status["state"]) == (0, "finished")
    assert PRIVATE + capture.RECORD not in packed(layout)


def the_capture_module(monkeypatch):
    """The worker loads this test's capture module, so a change to it reaches the run."""
    monkeypatch.setattr(worker, "load_beside", lambda name, real=worker.load_beside:
                        capture if name == "capture" else real(name))


def real_episode(machine, padding=0):
    """The fake harness leaves a real episode, written by the store's own code, with
    `padding` more private files; the names of the core pack's members."""
    files = {name: data.decode() for name, data in episode_members(episode=EPISODE_ID).items()}
    files |= {f"{PRIVATE}pad-{index}.json": "{}\n" for index in range(padding)}
    machine.store_files = files
    return sorted(files)


def imported(layout, tmp_path, status):
    """The real import of the archive in place, checked against the status's descriptor."""
    described = SimpleNamespace(**{key: status["evidence_archive"][key]
                                   for key in ("bytes", "sha256")})
    return stores.import_store(layout.game_dir / "evidence.tar.gz", tmp_path / "ledger", "r1",
                               described, FakeClock())


def core_in_place(layout, status, core):
    """The archive in place is the core pack, whole, and the status names that very file."""
    archive = layout.game_dir / "evidence.tar.gz"
    assert sorted(packed(layout)) == core
    assert status["evidence_archive"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert not [path.name for path in layout.game_dir.iterdir() if path.name.endswith(".part")]
    # A candidate the worker did not put in place is never left behind.
    assert not (layout.game_dir / "store" / capture.STAGING / capture.CANDIDATE).exists()


def test_the_mirrored_limits_are_the_controllers():
    assert (capture.STORE_MEMBERS, capture.STORE_BYTES, capture.EVIDENCE_BYTES) == (
        stores.STORE_MEMBERS, stores.STORE_BYTES, results.EVIDENCE_BYTES)
    assert (capture.SAMPLES_FOLDER, capture.SAMPLES) == (game_memory.DIAGNOSTICS,
                                                         game_memory.SAMPLES)
    assert all(stores.MEMBER.fullmatch(PRIVATE + name) for name in (
        capture.RECORD, capture.LEDGER_COPY, capture.LOG_COPY, capture.SAMPLES))


def test_a_core_at_the_member_limit_still_imports_its_score(machine, layout, tmp_path,
                                                            monkeypatch, capsys):
    """The core alone holds exactly the import's member limit: the diagnostics would cross
    it, so they are dropped, and the core imports with its score."""
    limit = 48
    monkeypatch.setattr(stores, "STORE_MEMBERS", limit)
    monkeypatch.setattr(capture, "STORE_MEMBERS", limit)
    the_capture_module(monkeypatch)
    core = real_episode(machine)
    core = real_episode(machine, padding=limit - len(core))
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    code, status, _ = run(machine, layout)
    assert (code, status["state"], len(core)) == (0, "finished", limit)
    assert "capture dropped: too_many_members" in capsys.readouterr().out
    core_in_place(layout, status, core)
    outcome, summary = imported(layout, tmp_path, status)
    assert (outcome, summary.outcome) == ("imported", "WIN")


def test_diagnostics_within_the_limits_pass_the_real_import(machine, layout, tmp_path):
    core = real_episode(machine)
    machine.store_files[f"{capture.SAMPLES_FOLDER}/{EPISODE_ID}/{capture.SAMPLES}"] = \
        '{"decision": 0}\n'
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL), (LOG, SENTINEL)])
    code, status, _ = run(machine, layout)
    added = [PRIVATE + name for name in (capture.RECORD, capture.SAMPLES, capture.LEDGER_COPY,
                                         capture.LOG_COPY)]
    assert code == 0 and sorted(packed(layout)) == sorted(core + added)
    outcome, summary = imported(layout, tmp_path, status)
    assert (outcome, summary.outcome) == ("imported", "WIN")
    store = tmp_path / "ledger" / "stores" / "r1" / PRIVATE
    assert (store / capture.SAMPLES).read_text() == '{"decision": 0}\n'
    assert (store / capture.LEDGER_COPY).read_text() == SENTINEL


def refused_write(monkeypatch, machine):
    def refusing(*arguments, **keywords):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(capture, "tarfile", SimpleNamespace(open=refusing))


def no_time(monkeypatch, machine):
    """Less time left than the controller's reserve and the capture's own budget."""
    monkeypatch.setattr(capture, "RESERVE_SECONDS", 10 ** 9)


def full_disk(monkeypatch, machine):
    monkeypatch.setattr(capture.shutil, "disk_usage",
                        lambda path: SimpleNamespace(total=1, used=1, free=0))


@pytest.mark.parametrize(("cause", "logged"), [
    (refused_write, "capture failed: exit 1"), (no_time, "capture dropped: no_time"),
    (full_disk, "capture dropped: no_disk")])
def test_a_diagnostics_pack_that_cannot_be_made_leaves_the_core(machine, layout, tmp_path,
                                                               monkeypatch, capsys, cause,
                                                               logged):
    the_capture_module(monkeypatch)
    cause(monkeypatch, machine)
    core = real_episode(machine)
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    code, status, _ = run(machine, layout)
    assert (code, status["state"]) == (0, "finished")
    assert logged in capsys.readouterr().out
    WorkerStatus.model_validate(status)
    core_in_place(layout, status, core)
    outcome, summary = imported(layout, tmp_path, status)
    assert (outcome, summary.outcome) == ("imported", "WIN")


def test_a_store_without_one_episode_gets_no_capture(tmp_path):
    (tmp_path / "private_runs").mkdir()
    assert capture.episode_folder(tmp_path) is None
    for name in ("a" * 32, "b" * 32):
        (tmp_path / "private_runs" / name).mkdir()
    assert capture.episode_folder(tmp_path) is None


def test_the_capture_reserve_is_the_controllers():
    """The capture runs only when the time left covers its own budget and the reserve:
    the worker's cleanup and final status, one controller poll and one status read, and
    the longest copy the controller makes of an archive."""
    assert (capture.EVIDENCE_SECONDS, capture.CALL_SECONDS, capture.POLL_SECONDS) == (
        results.EVIDENCE_SECONDS, install.CALL_SECONDS,
        CloudSettings.model_fields["poll_seconds"].default)
    assert (capture.STATUS_SECONDS, capture.CAPTURE_SECONDS) == (30, 60)
    assert capture.RESERVE_SECONDS == 30 + 15 + 60 + 900


def test_capture_also_leaves_time_to_reap_the_child(tmp_path):
    messages = []
    base = SimpleNamespace(load_beside=worker.load_beside, log=messages.append)
    almost = capture.RESERVE_SECONDS + capture.CAPTURE_SECONDS
    machine = SimpleNamespace(seconds_left=lambda: almost)
    capture.Capture(machine, base).augment(tmp_path, [], tmp_path / "core")
    assert messages == ["capture dropped: no_time"]


def in_the_child(monkeypatch, owner, name, real=None):
    """Replace `owner.name` so that in the capture's child it blocks for good on an event
    that never fires; the worker itself still runs the real one."""
    worker_pid = os.getpid()
    real = real or getattr(owner, name)
    never = threading.Event()

    def blocked(*arguments, **keywords):
        if os.getpid() != worker_pid:
            never.wait()
        return real(*arguments, **keywords)

    monkeypatch.setattr(owner, name, blocked)


STALLS = {
    "staging": lambda monkeypatch: in_the_child(monkeypatch, capture, "copy_samples"),
    "last write": lambda monkeypatch: in_the_child(monkeypatch, tarfile.TarFile, "close"),
    "hash": lambda monkeypatch: in_the_child(monkeypatch, capture, "sha256"),
}


@pytest.mark.parametrize("stall", sorted(STALLS))
def test_a_capture_that_stalls_is_abandoned_and_the_core_reaches_the_controller(
        machine, layout, tmp_path, monkeypatch, capsys, stall):
    """A capture that never returns, in its staging, its archive's last write or its hash,
    is stopped at its budget: the final status is written within it, names the core, and
    the controller's own copy and import take the core."""
    the_capture_module(monkeypatch)
    monkeypatch.setattr(capture, "CAPTURE_SECONDS", 1)
    STALLS[stall](monkeypatch)
    core = real_episode(machine)
    machine.store_files[f"{capture.SAMPLES_FOLDER}/{EPISODE_ID}/{capture.SAMPLES}"] = "{}\n"
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    began = time.monotonic()
    code, status, _ = run(machine, layout)
    assert time.monotonic() - began < capture.CAPTURE_SECONDS + 5
    assert (code, status["state"]) == (0, "finished")
    assert "capture abandoned" in capsys.readouterr().out
    core_in_place(layout, status, core)
    assert copied(layout, tmp_path, status, machine.clock) == "copied"
    outcome, summary = stores.import_store(
        results.evidence_path(tmp_path / "controller", status["game_id"]), tmp_path / "ledger",
        "r1",
        Archive.model_validate(status["evidence_archive"]), FakeClock())
    assert (outcome, summary.outcome) == ("imported", "WIN")


def copied(layout, tmp_path, status, clock):
    """The controller's own copy of the game's archive, through a link that reads the
    worker's file, against the archive the status names."""
    archive = Archive.model_validate(status["evidence_archive"])

    def call(worker, command, *, stdout, timeout):
        stdout.write_bytes((layout.game_dir / "evidence.tar.gz").read_bytes())
        return SimpleNamespace(ok=True, outcome="ok")

    game = SimpleNamespace(game_id=status["game_id"], assignment=status["assignment"],
                           worker_id=status["worker_id"], deadline=START + timedelta(hours=2))
    return results.copy_evidence(SimpleNamespace(call=call), SimpleNamespace(deadline=None),
                                 game, archive, tmp_path / "controller", clock)


def test_only_the_worker_puts_a_capture_in_the_cores_place():
    """The child packs under its own name and reports; the one replace of the archive is
    the worker's own, after the child exited cleanly within its budget."""
    source = inspect.getsource(capture)
    assert source.count("os.replace(") == 1 and "rename(" not in source
    assert "os.replace(" in inspect.getsource(capture.Capture.promote)


@pytest.mark.parametrize("ending", ["kept", "dropped", "abandoned"])
def test_a_seeded_capture_leaves_no_ledger_copy(machine, layout, monkeypatch, ending):
    """The ledger's copy holds the seed. Whether the diagnostics went in, were dropped or
    their capture was abandoned, the seeded cleanup the worker runs before its final
    status removes every staged copy: only the archive holds one."""
    the_capture_module(monkeypatch)
    if ending == "dropped":
        full_disk(monkeypatch, machine)
    if ending == "abandoned":
        monkeypatch.setattr(capture, "CAPTURE_SECONDS", 1)
        in_the_child(monkeypatch, capture, "copy_samples")
    push_seed(layout)
    fake_play(machine, layout)
    real_episode(machine)
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    code, status, _ = run(machine, layout, episode=SEEDED)
    archive = layout.game_dir / "evidence.tar.gz"
    left = [path for path in layout.game_dir.rglob("*") if path.is_file() and path != archive
            and SENTINEL in path.read_text(errors="replace")]
    assert (code, status["state"], left) == (0, "finished", [])
    assert (PRIVATE + capture.LEDGER_COPY in packed(layout)) == (ending == "kept")


def test_an_abandoned_child_is_stopped_before_the_worker_moves_on():
    """The worker waits for a killed child only a short fixed time, and in that time sees it
    gone, before the cleanup and the final status follow."""
    child = os.fork()
    if child == 0:
        try:
            threading.Event().wait()
        finally:
            os._exit(1)
    began = time.monotonic()
    assert capture.waited(child, 0.2) is None
    assert time.monotonic() - began < 0.2 + capture.REAP_SECONDS + 0.5
    with pytest.raises(ChildProcessError):
        os.waitpid(child, os.WNOHANG)

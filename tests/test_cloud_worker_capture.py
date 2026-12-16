"""What a play game keeps, privately in its episode, of how its game process ran: the request
ledger's and the game log's tails, how the host stood as the episode began and how the
game's unit ended, packed before the cleanup deletes what was copied."""

import hashlib
import json
import tarfile
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cloud_support import FakeClock, episode_members
from worker_support import (
    EPISODE_ID,
    START,
    Clock,
    FakeMachine,
    harness_leaves,
    layout_in,
    run,
)

from balatro_horizons.cloud import results, stores
from balatro_horizons.cloud.ledger import WorkerStatus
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
    assert host["process_count"] == 3
    assert list(host["processes"]) == ["Xvfb", "python3"]
    assert host["processes"]["python3"] == {"count": 2, "resident": 80 * page}
    assert all(isinstance(host[name], int) for name in (
        "shared_memory_used", "temporary_filesystem_used"))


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


def past_cutoff(monkeypatch, machine):
    """The attempt is let through, then the clock reaches its cutoff before any member."""
    def late(self, *arguments):
        machine.clock.now = self.worker.job.deadline - timedelta(
            seconds=capture.TIME_MARGIN_SECONDS)

    monkeypatch.setattr(capture.Capture, "refusal", late)


def no_time(monkeypatch, machine):
    monkeypatch.setattr(capture, "TIME_MARGIN_SECONDS", 10 ** 9)


def full_disk(monkeypatch, machine):
    monkeypatch.setattr(capture.shutil, "disk_usage",
                        lambda path: SimpleNamespace(total=1, used=1, free=0))


@pytest.mark.parametrize(("cause", "logged"), [
    (refused_write, "capture unavailable"), (past_cutoff, "capture unavailable"),
    (no_time, "capture dropped: no_time"), (full_disk, "capture dropped: no_disk")])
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


@pytest.mark.parametrize("cause", [None, refused_write, full_disk])
def test_the_staged_copies_leave_nothing_behind(machine, layout, monkeypatch, cause):
    """The ledger's copy holds the seed, so the staged diagnostics are gone once the
    archive is settled, whether they went in or not: only the archive holds them."""
    the_capture_module(monkeypatch)
    if cause:
        cause(monkeypatch, machine)
    real_episode(machine)
    harness_leaves(machine, layout, game=[(diagnostics.REQUEST_LEDGER, SENTINEL)])
    code, _, _ = run(machine, layout)
    archive = layout.game_dir / "evidence.tar.gz"
    left = [path for path in layout.game_dir.rglob("*") if path.is_file() and path != archive
            and SENTINEL in path.read_text(errors="replace")]
    assert (code, left, (layout.game_dir / capture.STAGING).exists()) == (0, [], False)

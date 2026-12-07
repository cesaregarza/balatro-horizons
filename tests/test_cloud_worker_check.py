"""The worker's check job on a fake machine: no root, apt, network, display, game or command.

The check job runs `bh check-opening` on a seed the controller pushed and brings home one
receipt. These tests pin its stages, its command, its deletions, its receipt-only pack and
its closed failure report, and that a seed left in every place the play path carries back
reaches none of the files the controller reads. The fake machine lives in `worker_support`.
"""

import json
import os
import shutil
import stat
import tarfile
from pathlib import Path

import pytest
from worker_support import EPISODE_ID, Clock, FakeMachine, episode_files, layout_in, run

from balatro_horizons.cloud.worker import check, worker

SENTINEL = "ZZSENTNL"
CONFIG = "configs/check/blue-gold.yaml"
CHECK = ("--config", CONFIG)
CHECK_STAGES = ["packages", "dependencies", "bundle", "harness", "user", "display", "lock",
                "certificate", "check"]
RECEIPT = {"schema": 1, "kind": "opening_check", "outcome": "reached_shop"}
RECEIPT_TEXT = json.dumps(RECEIPT)
LOG = "Mods/lovely/log/lovely-2026.12.05-11.30.00.log"
SAVE = "drive_c/users/steamuser/AppData/Roaming/BalatroHorizons/1/save.jkr"
LOVE_SAVE = "drive_c/users/steamuser/AppData/Roaming/LOVE/BalatroHorizons/1/save.jkr"
LEDGER = "request-ledger.json"


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def push_seed(layout):
    """The controller's push: root-only, beside the worker."""
    descriptor = os.open(layout.worker / "seed.json", os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(json.dumps({"seeds": [SENTINEL]}))


def traces(layout):
    """Every place the seed reaches on the machine outside the command's own scratch."""
    files = {f"{layout.game}/{LEDGER}": SENTINEL, f"{layout.game}/{LEDGER}.prev": SENTINEL,
             f"{layout.game}/{LEDGER}.tmp": SENTINEL,
             f"{layout.game}/{LOG}": f"INFO - [G] {SENTINEL}\n",
             f"{layout.prefix}/{SAVE}": SENTINEL, f"{layout.prefix}/{LOVE_SAVE}": SENTINEL,
             f"{layout.evidence}/display.err": SENTINEL, f"{layout.log}": SENTINEL}
    for name, text in files.items():
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(text)


def scratch_traces(scratch):
    """The raw diagnostics the play path carries back, in the command's data directory."""
    folder = scratch / "private_runs" / EPISODE_ID
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"seed": SENTINEL}))
    (folder / "raw-1.json").write_text(json.dumps({"raw_engine": {"bh": {"rng": SENTINEL}}}))
    (folder / "engine-error-1.json").write_text(json.dumps({"raw_message": SENTINEL}))


def fake_check(machine, layout, *, code=0, receipt=RECEIPT_TEXT):
    """`bh check-opening` as the fake machine runs it: it leaves what a real one would, a
    receipt without the seed on success, and the seed everywhere else, then exits `code`."""
    watch = machine.watch

    def watching(argv, **arguments):
        if "check-opening" not in argv:
            return watch(argv, **arguments)
        machine.commands.append(list(argv))
        machine.timeouts.append(None)
        machine.stages.append((Path(argv[0]).name, machine.stage()))
        machine.watched.append((list(argv), arguments["env"], arguments["cwd"]))
        scratch_traces(Path(argv[argv.index("--data-dir") + 1]))
        traces(layout)
        if receipt is not None and code == 0:
            Path(argv[argv.index("--receipt") + 1]).write_text(receipt)
        return code

    machine.watch = watching


def play_with_traces(machine, layout, *, code):
    """The control: the play job on the same traces, its store holding the seed where the
    play path's own diagnostics keep it."""
    folder = f"private_runs/{EPISODE_ID}"
    machine.store_files = episode_files() | {
        f"{folder}/manifest.json": json.dumps({"seed": SENTINEL}),
        f"{folder}/raw-1.json": json.dumps({"raw_engine": {"bh": {"rng": SENTINEL}}}),
        f"{folder}/engine-error-1.json": json.dumps({"raw_message": SENTINEL})}
    machine.episode_exit = code
    watch = machine.watch

    def watching(argv, **arguments):
        traces(layout)
        return watch(argv, **arguments)

    machine.watch = watching


def reachable(layout):
    """Every byte the controller can read from the worker: the status, the receipt and the
    archive's members."""
    data = b""
    for name in ("status.json", "receipt.json"):
        if (layout.worker / name).exists():
            data += (layout.worker / name).read_bytes()
    archive = layout.worker / "evidence.tar.gz"
    if archive.exists():
        with tarfile.open(archive) as opened:
            data += b"".join(opened.extractfile(member).read() for member in opened.getmembers())
    return data


def check_run(machine, layout, **arguments):
    return run(machine, layout, kind="check", episode=CHECK, **arguments)


def left_behind(layout):
    return [layout.worker / "seed.json", layout.worker / "check-scratch",
            *(layout.game / f"{LEDGER}{suffix}" for suffix in ("", ".prev", ".tmp")),
            layout.game / "Mods/lovely/log", layout.prefix / "drive_c/users/steamuser/AppData/"
            "Roaming/BalatroHorizons", layout.prefix / "drive_c/users/steamuser/AppData/"
            "Roaming/LOVE/BalatroHorizons"]


def test_the_check_stages_run_in_order_after_the_certificate(machine, layout, monkeypatch):
    begun = []
    monkeypatch.setattr(worker, "log", lambda message: begun.append(message))
    push_seed(layout)
    fake_check(machine, layout)
    code, status, _ = check_run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        0, "finished", "check", None)
    assert [m.removeprefix("stage ") for m in begun if m.startswith("stage ")] == CHECK_STAGES
    assert (layout.worker / "harness" / "private/capability-certificate.json").is_file()


def test_the_command_names_the_pushed_files_and_no_seed(machine, layout):
    push_seed(layout)
    fake_check(machine, layout)
    _, _, runner = check_run(machine, layout)
    harness = layout.worker / "harness"
    variables = {"BH_LINUX_DISPLAY": ":99", "BH_LINUX_RUN_HOME": str(layout.home),
                 "BH_LINUX_PROTON_RUNNER": str(layout.runners / "GE-Proton11-14-x86_64"),
                 "BH_LINUX_WINE_PREFIX": str(layout.prefix)}
    assert machine.watched == [([
        str(harness / ".venv/bin/bh"), "--data-dir", str(layout.worker / "check-scratch"),
        "check-opening", "--config", str(harness / CONFIG),
        "--seed-file", str(layout.worker / "seed.json"), "--slot", "0",
        "--receipt", str(layout.worker / "receipt.json")], variables, harness)]
    assert SENTINEL not in str(machine.commands) + str(machine.watched)
    assert runner.token not in str(machine.commands)


@pytest.mark.parametrize("make", [lambda path: None,
                                  lambda path: path.symlink_to(path.parent / "elsewhere"),
                                  lambda path: path.mkdir()])
def test_a_missing_or_irregular_seed_file_refuses_before_any_command(machine, layout, make):
    make(layout.worker / "seed.json")
    fake_check(machine, layout)
    code, status, _ = check_run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "check", "seed file missing")
    assert machine.watched == [] and "receipt" not in status
    assert status["observed"]["check_cleanup"] == "done"


@pytest.mark.parametrize("code", [0, 1])
def test_everything_the_seed_reached_is_deleted_on_success_and_on_failure(machine, layout, code):
    push_seed(layout)
    fake_check(machine, layout, code=code)
    exit_code, status, _ = check_run(machine, layout)
    assert exit_code == code
    assert all(not os.path.lexists(path) for path in left_behind(layout))
    assert status["observed"]["check_cleanup"] == "done"


def test_a_deletion_that_fails_is_recorded_and_changes_nothing_else(machine, layout, monkeypatch):
    push_seed(layout)
    fake_check(machine, layout)
    unlink = os.unlink

    def refusing(path, *arguments, **keywords):
        if str(path).endswith(f"{LEDGER}.tmp"):
            raise PermissionError(13, "refused")
        return unlink(path, *arguments, **keywords)

    monkeypatch.setattr(os, "unlink", refusing)
    code, status, _ = check_run(machine, layout)
    assert (code, status["state"], status["reason"]) == (0, "finished", None)
    assert status["observed"]["check_cleanup"] == "incomplete"
    assert [path for path in left_behind(layout) if os.path.lexists(path)] == [
        layout.game / f"{LEDGER}.tmp"]


def test_a_link_in_the_way_is_unlinked_never_followed(machine, layout):
    outside = layout.worker.parent / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    push_seed(layout)
    fake_check(machine, layout)
    watch = machine.watch

    def with_links(argv, **arguments):
        code = watch(argv, **arguments)
        (layout.game / "Mods/lovely/log").rename(layout.game / "Mods/lovely/moved")
        (layout.game / "Mods/lovely/log").symlink_to(outside)
        return code

    machine.watch = with_links
    code, status, _ = check_run(machine, layout)
    assert code == 0 and (outside / "kept").read_text() == "kept"
    assert not os.path.lexists(layout.game / "Mods/lovely/log")
    assert status["observed"]["check_cleanup"] == "done"


def test_only_the_receipt_comes_home_and_no_archive_is_made(machine, layout):
    push_seed(layout)
    fake_check(machine, layout)
    code, status, _ = check_run(machine, layout)
    receipt = layout.worker / "receipt.json"
    assert code == 0 and json.loads(receipt.read_text()) == RECEIPT
    assert status["receipt"] == {"bytes": receipt.stat().st_size}
    assert "evidence_archive" not in status and not (layout.worker / "evidence.tar.gz").exists()


def test_a_failure_without_a_receipt_is_not_a_pack_error(machine, layout):
    push_seed(layout)
    fake_check(machine, layout, code=1)
    code, status, _ = check_run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "check", "bh check-opening exit 1")
    assert "receipt" not in status and "evidence_archive" not in status


def test_a_successful_check_with_no_receipt_fails_its_stage(machine, layout):
    push_seed(layout)
    fake_check(machine, layout, receipt=None)
    code, status, _ = check_run(machine, layout)
    assert (code, status["state"], status["reason"]) == (
        1, "failed", "evidence not packed: no_receipt")


@pytest.mark.parametrize("receipt,problem", [("x" * (check.RECEIPT_LIMIT + 1), "receipt_too_large"),
                                             (None, "unexpected_entry")])
def test_an_oversize_receipt_or_a_link_is_refused(machine, layout, receipt, problem):
    push_seed(layout)
    fake_check(machine, layout, receipt=receipt)
    if receipt is None:
        watch = machine.watch

        def linking(argv, **arguments):
            code = watch(argv, **arguments)
            (layout.worker / "receipt.json").symlink_to(layout.worker / "seed.json")
            return code

        machine.watch = linking
    code, status, _ = check_run(machine, layout)
    assert (code, status["state"], status["reason"]) == (1, "failed",
                                                         f"evidence not packed: {problem}")
    assert "receipt" not in status


def test_a_check_failure_reports_no_log_tail_but_a_play_failure_still_does(machine, layout,
                                                                           tmp_path):
    push_seed(layout)
    fake_check(machine, layout, code=1)
    _, status, _ = check_run(machine, layout)
    assert "evidence" not in status
    other = layout_in(tmp_path / "play")
    other_machine = FakeMachine(other, Clock())
    other_machine.episode_exit = 1
    _, played, _ = run(other_machine, other)
    assert set(played["evidence"]) == {"display_stderr"}


def test_a_failed_check_keeps_its_closed_diagnostics_read_before_the_cleanup(machine, layout):
    push_seed(layout)
    fake_check(machine, layout, code=1)
    _, status, _ = check_run(machine, layout)
    observed = status["observed"]
    assert {"game_units", "request_ledger_bytes", "game_log"} <= set(observed)
    assert observed["request_ledger_bytes"] == str(len(SENTINEL))
    assert observed["game_log"].startswith("log=read ")
    assert SENTINEL not in json.dumps(observed)


def test_a_reason_that_is_free_text_becomes_a_fixed_one(machine, layout):
    push_seed(layout)
    fake_check(machine, layout)

    def leaking(argv, **arguments):
        raise worker.StageFailed(f"the game said {SENTINEL}")

    machine.watch = leaking
    code, status, _ = check_run(machine, layout)
    assert (code, status["reason"]) == (1, check.FALLBACK)
    assert SENTINEL not in json.dumps(status)


def test_an_unexpected_error_reports_its_type_alone(machine, layout):
    push_seed(layout)
    fake_check(machine, layout)

    def raising(argv, **arguments):
        raise RuntimeError(SENTINEL)

    machine.watch = raising
    _, status, _ = check_run(machine, layout)
    assert status["reason"] == "unexpected RuntimeError" and SENTINEL not in json.dumps(status)
    assert status["observed"]["check_cleanup"] == "done"


def fresh_droplet(layout):
    """The next attempt on the same machine directory: the install is made again, and what
    the last attempt left in the worker's own files stays."""
    shutil.rmtree(layout.home)
    for name in ("staging", "harness", "downloads", "uv", "uv-cache", "uv-python"):
        shutil.rmtree(layout.worker / name, ignore_errors=True)


@pytest.mark.parametrize("attempts", [(0,), (1,), (0, 1), (1, 0)],
                         ids=["success", "failure", "retry-after-success", "retry-after-failure"])
def test_the_seed_reaches_nothing_the_controller_reads_in_any_attempt(machine, layout, attempts):
    for number, code in enumerate(attempts):
        if number:
            fresh_droplet(layout)
        push_seed(layout)
        machine.watch = FakeMachine.watch.__get__(machine)
        fake_check(machine, layout, code=code)
        exit_code, status, _ = check_run(machine, layout)
        assert exit_code == code
        assert SENTINEL.encode() not in reachable(layout)
        assert not (layout.worker / "evidence.tar.gz").exists()
        assert "evidence" not in status and "evidence_archive" not in status
        # A relaunch's receipt is its own: a failed attempt leaves none of an earlier one.
        assert ("receipt" in status) == (code == 0)
        assert (layout.worker / "receipt.json").exists() == (code == 0)


@pytest.mark.parametrize("code", [0, 1])
def test_control_the_play_job_on_the_same_traces_carries_the_seed_home(machine, layout, code):
    play_with_traces(machine, layout, code=code)
    exit_code, status, _ = run(machine, layout)
    assert exit_code == code
    assert SENTINEL.encode() in reachable(layout)
    assert "evidence_archive" in status
    assert (SENTINEL in json.dumps(status.get("evidence", {}))) == bool(code)
    members = tarfile.open(layout.worker / "evidence.tar.gz").getnames()
    assert f"private_runs/{EPISODE_ID}/engine-error-1.json" in members
    assert stat.S_IMODE((layout.worker / "evidence.tar.gz").stat().st_mode) == 0o600

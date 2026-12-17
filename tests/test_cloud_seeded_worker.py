"""The worker's seeded play job on a fake machine: no root, apt, network, display, game or
episode.

A seeded play job plays the one seed the controller pushed, root-only beside the worker,
never in an argument list. These tests pin its command, the exits `bh run` gives it of its
own, the boundary mark its status carries, the deletions after its archive is packed, its
closed failure report without tails, and that the seed reaches no file the controller reads
but the archive. The fake machine lives in `worker_support` and the seed's traces in the
check job's tests.
"""

import json
import os
import tarfile
from pathlib import Path

import pytest
from test_cloud_worker_check import SENTINEL, TARGETS, left_behind, push_seed, traces
from worker_support import (
    EPISODE_ID,
    Clock,
    FakeMachine,
    episode_files,
    job_arguments,
    layout_in,
    run,
)

from balatro_horizons.cloud.worker import check, worker

SEEDED = ("--seeded",)


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def seeded_run(machine, layout):
    """A seeded play job's run; a worker that refuses the job's argument fails the test's
    assertion."""
    try:
        worker.parse_job(job_arguments(episode=SEEDED))
    except worker.StageFailed as refused:
        raise AssertionError(f"the worker refuses a seeded play job: {refused}") from None
    return run(machine, layout, episode=SEEDED)


def parsed(arguments):
    try:
        return worker.parse_job(arguments)
    except worker.StageFailed as refused:
        raise AssertionError(f"the worker refuses the job: {refused}") from None


def fake_play(machine, layout, *, code=0, mark=True, remove_mark=False, leave_traces=False):
    """`bh run` as the fake machine runs it: the boundary file is written before the
    heartbeats, as the real command writes it before the game's first action, and removed
    again after them when `remove_mark` says so. A run that exits 80 or 81 wrote none."""
    watch = machine.watch
    machine.episode_exit = code

    def watching(argv, **arguments):
        boundary = Path(argv[argv.index("--boundary-file") + 1]) if mark else None
        if boundary is not None:
            boundary.write_text("crossed")
        if leave_traces:
            traces(layout)
        exit_code = watch(argv, **arguments)
        if remove_mark:
            boundary.unlink()
        return exit_code

    machine.watch = watching


@pytest.fixture
def seeded(machine, layout):
    """The seed pushed and a play command that crosses the boundary and succeeds."""
    push_seed(layout)
    fake_play(machine, layout)


def archive_bytes(layout):
    with tarfile.open(layout.game_dir / "evidence.tar.gz") as opened:
        return b"".join(opened.extractfile(member).read() for member in opened.getmembers())


def cleanup_of(status, **expected):
    """The reported cleanup is exactly the five fixed names, each with one closed value."""
    reported = status["observed"]["check_cleanup"]
    assert set(reported) == set(TARGETS) and set(reported.values()) <= {
        "deleted", "absent", "failed"}
    assert reported == {name: "deleted" for name in TARGETS} | expected


def test_a_seeded_play_command_names_the_pushed_files_and_no_seed(seeded, machine, layout):
    code, _, runner = seeded_run(machine, layout)
    argv = machine.watched[0][0]
    harness = layout.worker / "harness"
    assert code == 0 and len(machine.watched) == 1
    assert argv[argv.index("run"):] == [
        "run", "--config", str(harness / "configs/smoke.yaml"), "--agent", "heuristic",
        "--seed-file", str(layout.game_dir / "seed.json"), "--slot", "0",
        "--boundary-file", str(layout.game_dir / "boundary")]
    assert SENTINEL not in str(machine.commands) + str(machine.watched)
    assert runner.token not in str(machine.commands)


def test_an_unseeded_play_command_has_no_seed_slot_or_boundary_flag(machine, layout):
    run(machine, layout)
    argv = machine.watched[0][0]
    assert not {"--seed-file", "--slot", "--boundary-file"} & set(argv)


def test_heartbeat_counts_committed_moves_without_exposing_journal_content(seeded, machine, layout):
    watch = machine.watch
    observed = []

    def play(argv, *, beat, **options):
        path = layout.game_dir / "store" / "public_runs" / EPISODE_ID / "events.jsonl"
        path.parent.mkdir(parents=True)
        commit = json.dumps({"type": "action_commit", "payload": SENTINEL}) + "\n"
        chunks = iter([json.dumps({"type": "tool_call", "payload": "action_commit"}) + "\n"
                       + commit + commit[:-1], "\n", "", commit])

        def progress():
            with path.open("a") as stream:
                stream.write(next(chunks))
            beat()
            status = layout.status.read_text()
            assert SENTINEL not in status
            observed.append(json.loads(status)["actions"])

        return watch(argv, beat=progress, **options)

    machine.beats = 4
    machine.watch = play
    code, status, _ = seeded_run(machine, layout)
    assert code == 0 and observed == [1, 2, 2, 3]
    assert status["actions"] == 3 and status["beats"] == 4
    cleanup_of(status, ledger="absent", lovely_log="absent", saves="absent")


@pytest.mark.parametrize("make", [
    lambda path: None, lambda path: path.symlink_to(path.parent / "elsewhere"),
    lambda path: path.mkdir()], ids=["absent", "symlink", "directory"])
def test_a_missing_or_irregular_seed_file_refuses_before_any_bh_run(machine, layout, make):
    make(layout.game_dir / "seed.json")
    fake_play(machine, layout)
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "episode", "seed file missing")
    assert machine.watched == []


@pytest.mark.parametrize("kind", ["check", "certify"])
def test_the_seeded_argument_is_refused_for_a_check_or_certify_job(kind):
    assert getattr(worker.parse_job(job_arguments(kind=kind)), "seeded", None) is False
    with pytest.raises(worker.StageFailed, match="^bad arguments$"):
        worker.parse_job(job_arguments(kind=kind, episode=SEEDED))


def test_the_seeded_argument_is_accepted_for_a_play_job_only_when_named():
    assert parsed(job_arguments(episode=SEEDED)).seeded is True
    assert getattr(parsed(job_arguments()), "seeded", None) is False


@pytest.mark.parametrize("exit_code,reason", [(80, "seed_not_applied"),
                                              (81, "boundary_unwritable")])
def test_bh_run_s_own_exits_end_a_seeded_run_under_their_own_name(
        machine, layout, exit_code, reason):
    push_seed(layout)
    fake_play(machine, layout, code=exit_code, mark=False)
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "episode", reason)
    assert "boundary" not in status and not (layout.game_dir / "boundary").exists()


def test_exit_80_on_an_unseeded_play_job_is_an_ordinary_exit(machine, layout):
    machine.episode_exit = 80
    code, status, _ = run(machine, layout)
    assert (code, status["reason"]) == (1, "bh run exit 80")
    assert "boundary" not in status


@pytest.mark.parametrize("exit_code", [0, 1])
def test_the_status_carries_the_boundary_mark_on_success_and_on_failure(
        machine, layout, exit_code):
    push_seed(layout)
    fake_play(machine, layout, code=exit_code)
    code, status, _ = seeded_run(machine, layout)
    assert code == exit_code and status["boundary"] == "crossed"


def test_the_mark_survives_later_writes_after_the_file_is_gone(machine, layout):
    push_seed(layout)
    fake_play(machine, layout, remove_mark=True)
    code, status, _ = seeded_run(machine, layout)
    assert code == 0 and not (layout.game_dir / "boundary").exists()
    assert status["boundary"] == "crossed"


def test_a_mark_that_cannot_be_checked_reads_as_crossed(machine, layout, monkeypatch):
    push_seed(layout)
    fake_play(machine, layout, mark=False)
    lstat = os.lstat

    def refusing(path, *arguments, **keywords):
        if Path(path).name == "boundary":
            raise PermissionError(13, "refused")
        return lstat(path, *arguments, **keywords)

    monkeypatch.setattr(worker.os, "lstat", refusing)
    code, status, _ = seeded_run(machine, layout)
    assert code == 0 and not (layout.game_dir / "boundary").exists()
    assert status["boundary"] == "crossed"


def files_under(root):
    """Every file and link under `root` with its content, but the status the refusal
    rewrites."""
    found = {}
    for path in sorted(root.rglob("*")):
        if path.name in ("status.json", "status.json.part"):
            continue
        if path.is_symlink():
            found[path] = ("link", os.readlink(path))
        elif path.is_file():
            found[path] = path.read_bytes()
        else:
            found[path] = "directory"
    return found


def test_the_same_command_run_again_mid_game_refuses_and_leaves_every_file(
        tmp_path, machine, layout):
    """A restart of the game's unit runs its exact command again while the game plays: the
    second job refuses under its own name before any reset or cleanup, and the game's
    files, its seed among them, are all still there."""
    push_seed(layout)
    fake_play(machine, layout, leave_traces=True)
    playing = machine.watch
    again = {}

    def restarted_mid_game(argv, **arguments):
        before, issued = files_under(tmp_path), len(machine.commands)
        again["code"] = worker.main(["game", *job_arguments(episode=SEEDED)],
                                    machine=machine, layout=layout)
        again["status"] = json.loads(layout.status.read_text())
        again["commands"] = machine.commands[issued:]
        again["files"] = before, files_under(tmp_path)
        return playing(argv, **arguments)

    machine.watch = restarted_mid_game
    seeded_run(machine, layout)
    before, after = again["files"]
    assert after == before
    status = again["status"]
    assert again["code"] == 1
    assert (status["state"], status["reason"]) == ("failed", "game_already_started")
    # Nothing was stopped, killed or deleted: the refusal reads the package list alone.
    assert {c[0] for c in again["commands"]} <= {"dpkg-query"}
    assert "check_cleanup" not in status["observed"]


def test_a_seeded_job_refuses_a_game_that_already_crossed_its_boundary(machine, layout):
    push_seed(layout)
    (layout.game_dir / "boundary").write_text("crossed")
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["state"], status["reason"]) == (1, "failed", "game_already_started")
    assert (layout.game_dir / "seed.json").exists() and not machine.watched


def test_an_unseeded_job_never_carries_the_mark(machine, layout):
    (layout.game_dir / "boundary").write_text("crossed")
    _, status, _ = run(machine, layout)
    assert "boundary" not in status


@pytest.mark.parametrize("code", [0, 1])
def test_everything_the_seed_reached_is_deleted_once_the_archive_is_packed(
        machine, layout, code):
    push_seed(layout)
    fake_play(machine, layout, code=code, leave_traces=True)
    exit_code, status, _ = seeded_run(machine, layout)
    assert exit_code == code
    cleanup_of(status)
    assert all(not os.path.lexists(path) for path in left_behind(layout) if path.name !=
               "check-scratch")
    assert not (layout.game_dir / "store").exists()
    # The archive was packed before the store, the scratch, was deleted.
    with tarfile.open(layout.game_dir / "evidence.tar.gz") as opened:
        names = sorted(opened.getnames())
    assert names == sorted(
        [*(name for name in episode_files() if name.startswith(("public_runs/", "private_runs/"))
           and not name.endswith(".lock")),
         # The ledger and the log the seed reached go only into the private folder.
         *(f"private_runs/{EPISODE_ID}/{name}" for name in (
             "game-capture.json", "game-log-tail.txt", "game-request-ledger.txt"))]
    ) + [f"review/{EPISODE_ID}-exposure.jsonl"]


def test_a_seeded_job_with_nothing_else_left_reports_the_rest_absent(seeded, machine, layout):
    _, status, _ = seeded_run(machine, layout)
    cleanup_of(status, ledger="absent", lovely_log="absent", saves="absent")


def test_a_deletion_that_fails_is_reported_and_changes_nothing_else(
        machine, layout, monkeypatch):
    push_seed(layout)
    fake_play(machine, layout, leave_traces=True)
    unlink = os.unlink

    def refusing(path, *arguments, **keywords):
        if str(path).endswith("request-ledger.json.tmp"):
            raise PermissionError(13, "refused")
        return unlink(path, *arguments, **keywords)

    monkeypatch.setattr(os, "unlink", refusing)
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["state"], status["reason"]) == (0, "finished", None)
    cleanup_of(status, ledger="failed")
    assert (layout.game_dir / "evidence.tar.gz").exists()
    assert not (layout.game_dir / "store").exists()


def test_a_failed_seeded_job_reports_no_tails_and_an_unseeded_one_does(machine, layout):
    push_seed(layout)
    fake_play(machine, layout, code=1, leave_traces=True)
    _, status, _ = seeded_run(machine, layout)
    assert status["state"] == "failed" and "evidence" not in status
    # The same machine's next game: set up, with the earlier game's user still there.
    plain = FakeMachine(layout, Clock())
    plain.set_up = plain.user_exists = True
    plain.episode_exit = 1
    _, status, _ = run(plain, layout)
    assert status["state"] == "failed" and "evidence" in status


@pytest.mark.parametrize("error,reason", [
    (RuntimeError(SENTINEL), "unexpected RuntimeError"),
    (worker.StageFailed(f"free text with {SENTINEL}"), check.FALLBACK)])
def test_a_free_text_or_unexpected_error_reports_only_a_closed_reason(
        machine, layout, error, reason):
    push_seed(layout)

    def raising(argv, **arguments):
        raise error

    machine.watch = raising
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["reason"]) == (1, reason)
    assert SENTINEL not in json.dumps(status) and "evidence" not in status
    assert status["observed"]["check_cleanup"]["seed"] == "deleted"


def test_a_closed_reason_of_the_seeded_job_is_kept(seeded, machine, layout):
    # The seeded job's own pattern for an exit of bh run that has no name of its own.
    fake_play(machine, layout, code=7)
    _, status, _ = seeded_run(machine, layout)
    assert status["reason"] == "bh run exit 7"


@pytest.mark.parametrize("code", [0, 1])
def test_the_seed_reaches_the_archive_alone(machine, layout, code):
    push_seed(layout)
    machine.store_files = episode_files() | {
        f"private_runs/{EPISODE_ID}/manifest.json": json.dumps({"seed": SENTINEL})}
    fake_play(machine, layout, code=code, leave_traces=True)
    exit_code, status, _ = seeded_run(machine, layout)
    assert exit_code == code
    assert SENTINEL.encode() not in (layout.game_dir / "status.json").read_bytes()
    assert SENTINEL not in json.dumps(status)
    # The archive is the one intended private transfer.
    assert SENTINEL.encode() in archive_bytes(layout)


def unreadable(monkeypatch, failing, *, entries=False):
    """Reading the Wine users folder under `failing` raises a permission error: listing it,
    or with `entries`, asking each of its entries what it is."""
    scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self.name = entry.name

        def is_dir(self, follow_symlinks=True):
            raise PermissionError(13, "refused")

    class Listing:
        def __init__(self, path):
            self.listing = scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.listing.close()

        def __iter__(self):
            return (Entry(entry) for entry in self.listing)

    def scanning(path=".", *arguments, **keywords):
        if not isinstance(path, int) and os.fspath(path) == os.fspath(failing):
            if not entries:
                raise PermissionError(13, "refused")
            return Listing(path)
        return scandir(path, *arguments, **keywords)

    monkeypatch.setattr(os, "scandir", scanning)


def interrupted(monkeypatch, failing):
    """Listing the Wine users folder under `failing` yields its first entry, then raises
    FileNotFoundError, as a listing does when the folder goes away partway through."""
    scandir = os.scandir

    class Listing:
        def __init__(self, path):
            self.listing = scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.listing.close()

        def __iter__(self):
            yield next(self.listing)
            raise FileNotFoundError(2, "gone")

    def scanning(path=".", *arguments, **keywords):
        if not isinstance(path, int) and os.fspath(path) == os.fspath(failing):
            return Listing(path)
        return scandir(path, *arguments, **keywords)

    monkeypatch.setattr(os, "scandir", scanning)


@pytest.mark.parametrize(("top", "entries"), [("", False), ("pfx", False), ("", True)],
                         ids=["prefix-root-listing", "pfx-root-listing", "an-entry"])
def test_a_save_scan_that_fails_reads_failed_and_everything_else_is_still_cleaned(
        machine, layout, monkeypatch, top, entries):
    push_seed(layout)
    fake_play(machine, layout, leave_traces=True)
    (layout.prefix / "pfx/drive_c/users").mkdir(parents=True)
    unreadable(monkeypatch, layout.prefix / top / "drive_c/users", entries=entries)
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["state"]) == (0, "finished")
    cleanup_of(status, saves="failed")
    gone = [path for path in left_behind(layout) if path.name != "check-scratch"
            and "AppData" not in str(path)]
    assert all(not os.path.lexists(path) for path in gone)
    assert not (layout.game_dir / "store").exists()
    # Saves found under a root that could be read are still removed.
    saves = [path for path in left_behind(layout) if "AppData" in str(path)]
    assert all(os.path.lexists(path) for path in saves) == (top == "")


def test_saves_under_a_readable_root_are_removed_after_another_root_failed(
        machine, layout, monkeypatch):
    push_seed(layout)
    fake_play(machine, layout)
    save = layout.prefix / "pfx/drive_c/users/steamuser/AppData/Roaming/BalatroHorizons"
    (save / "1").mkdir(parents=True)
    (save / "1/save.jkr").write_text(SENTINEL)
    (layout.prefix / "drive_c/users").mkdir(parents=True)
    unreadable(monkeypatch, layout.prefix / "drive_c/users")
    _, status, _ = seeded_run(machine, layout)
    cleanup_of(status, ledger="absent", lovely_log="absent", saves="failed")
    assert not os.path.lexists(save)


def test_a_listing_interrupted_after_a_user_reads_failed_and_that_user_s_saves_are_removed(
        machine, layout, monkeypatch):
    push_seed(layout)
    fake_play(machine, layout, leave_traces=True)
    interrupted(monkeypatch, layout.prefix / "drive_c/users")
    code, status, _ = seeded_run(machine, layout)
    assert (code, status["state"]) == (0, "finished")
    cleanup_of(status, saves="failed")
    # The one user it yielded keeps its saves on the list, so they are still removed.
    assert all(not os.path.lexists(path) for path in left_behind(layout)
               if path.name != "check-scratch")
    assert not (layout.game_dir / "store").exists()

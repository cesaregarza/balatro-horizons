"""Whether a seeded run's attempt crossed its boundary, judged once its Droplet is verified
gone, and what its seed's files on the worker count as gone on.

A run is unplayed only on firm evidence: its start was never sent, or its fenced worker's
final status lacks the mark, and for a model run its proxy's final spend file lacks the mark
too. Anything else is played. Each test reads the run's private record after its teardown;
the shared ledger never holds the judgment.
"""

import json
import os

import pytest
from cloud_support import EPISODE_ARCHIVE, worker_status
from pydantic import ValidationError
from seeded_support import SEEDS, private_record, seed_file, seeded_cloud
from test_cloud_seeded_worker import interrupted
from test_cloud_worker_check import push_seed, traces
from worker_support import layout_in

from balatro_horizons.cloud.ledger import WorkerStatus
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.cloud.model_spend import Spend
from balatro_horizons.cloud.worker import check

NEVER = 10**9
CLEAN = {"seed": "deleted", "scratch": "deleted", "ledger": "deleted",
         "lovely_log": "absent", "saves": "deleted"}


def launched(tmp_path, steps=1):
    """One seeded heuristic run, launched; its cloud, root and controller after `steps`
    ticks, its status read over the SSH channel."""
    cloud, root = seeded_cloud(tmp_path, 1)
    controller = cloud.controller(channel=None)
    choice = EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:1]))
    assert controller.launch("r1", choice=choice)["outcome"] == "launched"
    for _ in range(steps):
        controller.tick()
    return cloud, root, controller


def running(tmp_path):
    cloud, root, controller = launched(tmp_path)
    record = cloud.ledger.get("r1")
    assert record.state == "provisioning" and record.worker_started_at is not None
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)
    return cloud, root, controller


def status(state="running", reason=None, crossed=False, cleanup=None, archive=None):
    """A seeded worker's status: its mark once crossed, and its cleanup report once final."""
    found = worker_status(state, "episode", reason, beats=3, evidence=archive)
    if crossed:
        found["boundary"] = "crossed"
    if cleanup is not None:
        found["observed"] = found["observed"] | {"check_cleanup": cleanup}
    return found


def reads(cloud, controller, *statuses):
    cloud.transport.statuses = list(statuses)
    for _ in statuses:
        cloud.clock.advance(10)
        controller.tick()


def attempt(root):
    run = private_record(root, "r1")
    return run.attempt, run.attempt_evidence


def test_a_heuristic_run_that_fails_after_its_first_action_is_played_and_not_run_again(
        tmp_path):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status(crossed=True),
          status("failed", "bh run exit 1", crossed=True, cleanup=CLEAN))
    cloud.assert_torn_down("r1", "worker_failed:episode")
    assert attempt(root) == ("played", "worker_mark")
    controller.supervise()
    # Nothing creates it again.
    assert len(cloud.creates()) == 1


def test_a_fenced_worker_whose_final_status_lacks_the_mark_is_unplayed(tmp_path):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status("failed", "seed_not_applied", cleanup=CLEAN))
    cloud.assert_torn_down("r1", "seed_not_applied")
    assert attempt(root) == ("unplayed", "worker_mark_absent")
    # The judgment and the evidence stay private.
    assert "unplayed" not in (cloud.root / "runs" / "r1.json").read_text()
    assert "unplayed" not in (cloud.root / "games" / "r1.json").read_text()
    assert cloud.game("r1").worker_status.boundary is None


@pytest.mark.parametrize("reason", ["seed_not_applied", "boundary_unwritable"])
def test_a_seeded_workers_own_failure_ends_the_run_under_its_name(tmp_path, reason):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status("failed", reason, cleanup=CLEAN))
    cloud.assert_torn_down("r1", reason)


@pytest.mark.parametrize("reason", ["seed_not_applied", "boundary_unwritable"])
def test_an_ordinary_worker_naming_a_seeded_failure_still_fails_by_its_stage(cloud, reason):
    controller = cloud.controller(channel=None)
    assert controller.launch("r1")["outcome"] == "launched"
    controller.tick()
    record = cloud.ledger.get("r1")
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)
    reads(cloud, controller, worker_status("failed", "episode", reason, beats=2))
    cloud.assert_torn_down("r1", "worker_failed:episode")


def test_a_run_whose_start_was_never_sent_is_unplayed(tmp_path):
    cloud, root, controller = launched(tmp_path, steps=0)
    # The seed's push fails, so the install stops before the start.
    cloud.transport.failures = {"push_seed": "failed"}
    for _ in range(3):
        cloud.clock.advance(400)
        controller.tick()
    record = cloud.ledger.get("r1")
    assert record.state == "torn_down" and "start" not in cloud.transport.steps()
    assert attempt(root) == ("unplayed", "start_never_sent")


def test_a_run_whose_bound_seed_cant_be_read_sends_no_start_and_is_unplayed(tmp_path):
    cloud, root, controller = launched(tmp_path, steps=0)
    for ref in (root / "refs").iterdir():
        ref.unlink()
    controller.tick()
    cloud.assert_torn_down("r1", "seed_ref_unavailable")
    assert "push_seed" not in cloud.transport.steps()
    assert "start" not in cloud.transport.steps()
    assert attempt(root) == ("unplayed", "start_never_sent")


def test_a_seeded_install_pushes_its_bound_seed_on_stdin_and_names_it_nowhere_else(tmp_path):
    cloud, root, controller = launched(tmp_path)
    (push,) = [call for call in cloud.transport.calls if call[0] == "push_seed"]
    assert json.loads(push[2]) == {"seeds": [SEEDS[0]]}
    (start,) = [call for call in cloud.transport.calls if call[0] == "start"]
    assert "--seeded" in start[1][-1]
    # The check job's cleanup is pushed beside the play job's stages.
    pushed = " ".join(call[1][-1] for call in cloud.transport.calls if call[0] == "push_worker")
    assert "check.py" in pushed and "episode.py" in pushed
    shown = repr([call[1] for call in cloud.transport.calls]) + repr(cloud.provider.calls)
    assert SEEDS[0] not in shown


def test_a_status_that_never_became_final_means_played(tmp_path):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status())
    cloud.clock.advance(cloud.settings.heartbeat_grace_seconds + 1)
    controller.tick()
    cloud.assert_torn_down("r1", "heartbeat_lost")
    assert attempt(root) == ("played", "worker_status_not_final")


def test_a_malformed_last_status_means_played(tmp_path):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status(), b"[1, 2]")
    cloud.assert_torn_down("r1", "worker_status_malformed")
    assert attempt(root) == ("played", "worker_status_not_final")


@pytest.mark.parametrize("crossed", [True, False], ids=["after-the-mark", "before-any-mark"])
def test_a_controller_restart_before_the_final_status_means_played(tmp_path, crossed):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status(crossed=crossed))
    restarted = cloud.restarted(channel=None)
    restarted.recover()
    cloud.clock.advance(cloud.settings.heartbeat_grace_seconds + 1)
    cloud.transport.failures = {"status": "unreachable"}
    for _ in range(3):
        restarted.tick()
        cloud.clock.advance(10)
    record = cloud.ledger.get("r1")
    assert record.state == "torn_down"
    assert attempt(root)[0] == "played"


def test_a_clean_cleanup_report_settles_the_files_and_billing_waits_for_the_teardown(
        tmp_path):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status("finished", cleanup=CLEAN, crossed=True,
                                    archive=EPISODE_ARCHIVE))
    record = cloud.assert_torn_down("r1", "import_pending")
    assert private_record(root, "r1").files_gone == "worker_report"
    assert record.settled_usd is not None and record.verified_at is not None


@pytest.mark.parametrize(("cleanup", "ended"), [
    (CLEAN | {"ledger": "failed"}, "worker_failed:episode"), (None, "worker_failed:episode"),
    # A report off the check's typed shape makes the whole status malformed.
    ({"seed": "deleted"}, "worker_status_malformed"),
    (CLEAN | {"seed": "kept"}, "worker_status_malformed")],
    ids=["an-item-failed", "no-report", "items-missing", "an-unknown-value"])
def test_any_other_report_settles_the_files_only_on_the_verified_destruction(
        tmp_path, cleanup, ended):
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status("failed", "bh run exit 1", crossed=True, cleanup=cleanup))
    cloud.assert_torn_down("r1", ended)
    assert private_record(root, "r1").files_gone == "destruction_verified"


def worker_cleanup(tmp_path, monkeypatch, scan):
    """The cleanup report the worker's own check makes on a machine the seed reached, with
    the Wine users folder `scan`: "unreadable" raises a permission error when listed;
    "interrupted" yields its one user, then raises FileNotFoundError; "missing" was never
    made."""
    layout = layout_in(tmp_path / "worker")
    push_seed(layout)
    scratch = layout.worker / "store"
    scratch.mkdir()
    users, scandir = layout.prefix / "drive_c/users", os.scandir

    def scanning(path=".", *arguments, **keywords):
        if not isinstance(path, int) and os.fspath(path) == os.fspath(users):
            raise PermissionError(13, "refused")
        return scandir(path, *arguments, **keywords)

    with monkeypatch.context() as patched:
        if scan == "unreadable":
            traces(layout)
            patched.setattr(os, "scandir", scanning)
        elif scan == "interrupted":
            traces(layout)
            interrupted(patched, users)
        return check.clean(layout, layout.worker / "seed.json", scratch)


@pytest.mark.parametrize(("scan", "saves", "settled_on"), [
    ("unreadable", "failed", "destruction_verified"),
    ("interrupted", "failed", "destruction_verified"), ("missing", "absent", "worker_report")])
def test_a_save_scan_that_failed_settles_the_files_only_on_the_verified_destruction(
        tmp_path, monkeypatch, scan, saves, settled_on):
    cleanup = worker_cleanup(tmp_path, monkeypatch, scan)
    assert cleanup["saves"] == saves
    cloud, root, controller = running(tmp_path)
    reads(cloud, controller, status("finished", cleanup=cleanup, crossed=True,
                                    archive=EPISODE_ARCHIVE))
    record = cloud.assert_torn_down("r1", "import_pending")
    assert private_record(root, "r1").files_gone == settled_on
    # Billing settles at the teardown either way.
    assert record.settled_usd is not None and record.verified_at is not None


def test_an_unverified_teardown_settles_neither_the_files_nor_the_attempt(tmp_path):
    cloud, root, controller = running(tmp_path)
    cloud.provider.delete_failures = NEVER
    reads(cloud, controller, status("failed", "bh run exit 1", crossed=True, cleanup=CLEAN))
    for _ in range(5):
        cloud.clock.advance(120)
        controller.tick()
    assert cloud.ledger.get("r1").state == "cleanup_unverified"
    run = private_record(root, "r1")
    assert (run.attempt, run.files_gone) == (None, None)


def judged(record_changes=(), spend=None, start_sent=True):
    """The judgment of a model run's attempt on a final status without the mark."""
    from balatro_horizons.cloud.ledger import GameRecord, ModelRun

    try:
        from balatro_horizons.cloud.played import judgment
        from balatro_horizons.cloud.seeded import SeededRun
    except ImportError as error:
        raise AssertionError(f"no attempt judgment: {error}") from None

    record = GameRecord.model_construct(
        game_id="r1", model_run=ModelRun(agent="luna6", model="gpt-6-luna",
                                         max_episode_cost_usd=1.0, max_batch_cost_usd=5.0),
        worker_status=WorkerStatus.model_validate(status("failed", "bh run exit 1")))
    for name, value in dict(record_changes).items():
        setattr(record, name, value)
    run = SeededRun(run_id="r1", seed_ref="0" * 32, slot=0, start_sent=start_sent)
    return judgment(record, run, spend)


def spend_of(**changes):
    """A final spend file of this run, as its proxy writes one; a field the tree lacks fails
    the test's assertion."""
    try:
        return Spend(**{"run_id": "r1", "model": "gpt-6-luna", "cap_micro_usd": 1_000_000,
                        "final": True} | changes)
    except ValidationError as error:
        raise AssertionError(f"spend refused: {error.errors()[0]['msg']}") from None


@pytest.mark.parametrize(("changes", "expected"), [
    (None, ("played", "spend_not_final")),
    ({"final": False}, ("played", "spend_not_final")),
    ({"run_id": "r2"}, ("played", "spend_not_final")),
    ({"boundary": True}, ("played", "proxy_mark")),
    ({}, ("unplayed", "both_marks_absent")),
], ids=["missing-or-unreadable", "not-final", "another-runs", "marked", "both-absent"])
def test_a_model_run_is_unplayed_only_when_its_final_spend_file_lacks_the_mark(
        changes, expected):
    assert judged(spend=None if changes is None else spend_of(**changes)) == expected


def test_an_unreadable_spend_file_reads_as_none_and_so_as_played(tmp_path):
    from balatro_horizons.cloud.model_spend import spend_path

    try:
        from balatro_horizons.cloud.played import final_spend_of
    except ImportError as error:
        raise AssertionError(f"no attempt judgment: {error}") from None

    record = type("Record", (), {"game_id": "r1", "model_run": object()})()
    path = spend_path(tmp_path, "r1")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert final_spend_of(tmp_path, record) is None


def test_once_the_proxys_mark_fails_no_later_request_goes_upstream_though_writes_recover(
        tmp_path, monkeypatch):
    from balatro_horizons.cloud.model_spend import SpendBook, SpendRefused

    try:
        book = SpendBook(tmp_path / "spend.json", "r1", "gpt-6-luna", 1_000_000, seeded=True)
    except TypeError as error:
        raise AssertionError(f"no seeded spend book: {error}") from None
    write = SpendBook._write
    failures = [OSError(28, "No space left on device")]

    def failing_once(self):
        if failures:
            raise failures.pop()
        return write(self)

    monkeypatch.setattr(SpendBook, "_write", failing_once)
    refused = []
    for call in (book.count_call, book.count_call):
        try:
            call()
        except SpendRefused as refusal:
            refused.append(refusal.code)
    # The second finds admission closed, though its write would now land.
    assert refused == ["MODEL_BOUNDARY_UNWRITABLE", "MODEL_RUN_CLOSED"]
    assert book.spend.upstream_calls == {"paid": 0, "count": 0} and not book.spend.boundary

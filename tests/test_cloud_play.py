"""A running run, read over the SSH channel: the heartbeat and failures for either kind,
and either kind's copy made durable; then a play run's copy of its episode, the teardown
that follows, and after it the import into a store of its own. The fake transport answers
every call, so nothing connects.

Each test starts from a run its boot has just moved to running; the boot's own rule is
tested with the boot. The heartbeat grace is 120 seconds and the run deadline falls two
hours after the create.
"""

import errno
import json
import os
import shlex
import shutil
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cloud_support import (
    EPISODE_ARCHIVE,
    EPISODE_ID,
    described,
    episode_members,
    packed,
    play_only,
    run_tag,
    snapshot,
    worker_status,
)

from balatro_horizons.cloud import homecoming as homecoming_module
from balatro_horizons.cloud import stores
from balatro_horizons.cloud.ledger import EpisodeSummary, Ledger
from balatro_horizons.cloud.status import status_report
from balatro_horizons.storage.journal import Store

WON = EpisodeSummary(episode_id=EPISODE_ID, outcome="WIN", reason="VERIFIED_ENGINE_TERMINAL")
UNITS = "unit 1: running=no main=killed/9 result=oom-kill journal_oom=yes"


class Stopped(BaseException):
    """The controller's process stops here, as a kill or a power loss would stop it."""


def stage_of(cloud):
    """The stage a running worker of this kind reports: its job's own last one."""
    return "episode" if cloud.kind == "play" else "battery"


def running(cloud):
    """Launch, install, and move the run to running as its boot would."""
    controller = cloud.controller(channel=None)
    assert controller.launch("r1")["outcome"] == "launched"
    controller.tick()
    record = cloud.ledger.get("r1")
    game = cloud.game()
    assert record.state == "provisioning" and record.worker_started_at is not None
    game.grace_from = cloud.clock()
    game.move("playing", game.grace_from)
    cloud.ledger.save_game(game)
    record.move("running", game.grace_from)
    cloud.ledger.save(record)
    cloud.transport.calls.clear()
    return controller


def after_create(cloud, at):
    """Seconds from the create, when the run also moved to running, to `at`."""
    return (at - cloud.ledger.get("r1").created_at).total_seconds()


def calls_for(cloud, step):
    return [call for call in cloud.transport.calls if call[0] == step]


def store(cloud):
    return cloud.root / "stores" / "r1"


def test_a_growing_heartbeat_keeps_a_run_alive_past_the_grace(cloud):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=count)
                                for count in (1, 2, 3, 4)]
    for _ in range(4):
        cloud.clock.advance(100)
        controller.tick()
    assert cloud.ledger.get("r1").state == "running"
    game = cloud.game()
    assert (game.beats_seen, after_create(cloud, game.grace_from)) == (4, 400)
    assert game.worker_status.beats == 4


def test_play_progress_uses_commits_then_the_imported_count(cloud):
    from balatro_horizons.cloud.ledger import SeededSummary
    from balatro_horizons.cloud.status import action_count

    controller = running(cloud)
    assert action_count(cloud.game()) is None
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=1) | {"actions": 4}]
    controller.tick()
    game = cloud.game()
    assert game.actions_seen == action_count(game) == 4
    game.worker_status.actions = 5
    assert action_count(game) == 5
    game.seeded_summary = SeededSummary(actions=0)
    assert action_count(game) == 0


def test_the_grace_restarts_from_when_the_read_returns(cloud):
    # The first read starts 100 seconds in and takes 30 to bring a higher count.
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=1)]
    cloud.transport.durations = {"status": 30}
    cloud.clock.advance(100)
    controller.tick()
    assert after_create(cloud, cloud.game().grace_from) == 130
    cloud.transport.durations = {}
    cloud.clock.advance(115)
    controller.tick()
    assert cloud.ledger.get("r1").state == "running"
    cloud.clock.advance(6)
    controller.tick()
    cloud.assert_torn_down("r1", "heartbeat_lost")


def test_a_stall_loses_the_heartbeat_though_every_read_succeeds(cloud):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=3)]
    graces = []
    for seconds in (60, 60, 61):
        cloud.clock.advance(seconds)
        controller.tick()
        graces.append(after_create(cloud, cloud.game().grace_from))
    # Only the first read shows a higher count; the same count again is no progress.
    assert graces == [60, 60, 60]
    cloud.assert_torn_down("r1", "heartbeat_lost")
    assert cloud.transport.steps() == ["status", "status", "status"]
    assert cloud.game().results_copy is None and not (cloud.root / "results").exists()


def test_a_failed_status_tears_down_in_that_tick_and_keeps_its_evidence(cloud):
    controller = running(cloud)
    failed = worker_status("failed", stage_of(cloud), "bh run exit 1", beats=2)
    failed["evidence"] = {"stage_log": "a capped tail"}
    failed["observed"]["game_units"] = UNITS
    cloud.transport.statuses = [failed]
    cloud.clock.advance(10)
    controller.tick()
    cloud.assert_torn_down("r1", f"worker_failed:{stage_of(cloud)}")
    game = cloud.game()
    kept = game.worker_status
    assert (kept.reason, kept.evidence, kept.observed["game_units"]) == (
        "bh run exit 1", {"stage_log": "a capped tail"}, UNITS)
    # Nothing was packed, so nothing is copied.
    assert cloud.transport.steps() == ["status"] and game.results_copy is None


@pytest.mark.parametrize("status", [b'{"stage": "episode", "state": "lost"}', b"[1, 2]",
                                    b"x" * (64 * 1024 + 1)], ids=["state", "array", "large"])
def test_a_malformed_status_tears_down_in_that_tick(cloud, status):
    controller = running(cloud)
    cloud.transport.statuses = [status]
    cloud.clock.advance(10)
    controller.tick()
    cloud.assert_torn_down("r1", "worker_status_malformed")


def test_a_cancel_tears_down_without_a_read_or_a_copy(cloud):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status("finished", stage_of(cloud), beats=5,
                                              evidence=cloud.transport.evidence)]
    controller.cancel("r1")
    controller.tick()
    cloud.assert_torn_down("r1", "cancelled")
    assert cloud.transport.steps() == []
    assert cloud.game().results_copy is None and not (cloud.root / "results").exists()


def test_the_running_read_may_take_only_the_time_left(cloud):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=1)]
    cloud.clock.advance(7200 - 30)
    controller.tick()
    assert [call[3] for call in cloud.transport.calls] == [30]
    assert cloud.ledger.get("r1").state == "running"


def finishes(cloud, archive=EPISODE_ARCHIVE, state="finished", reason=None):
    """The episode ends with `archive` packed, and the tick that reads it ends the run; the
    controller that ticked."""
    controller = running(cloud)
    cloud.transport.evidence = archive
    cloud.transport.statuses = [worker_status(state, "episode", reason, beats=9,
                                              evidence=archive)]
    cloud.clock.advance(10)
    controller.tick()
    return controller


def watch_the_delete(cloud):
    """Whether the store is in place, and what the run says of it, at each delete."""
    seen = []
    delete = cloud.provider.delete_droplet

    def delete_droplet(droplet_id):
        kept = json.loads((cloud.root / "runs" / "r1.json").read_text())
        game = json.loads((cloud.root / "games" / "r1.json").read_text())
        seen.append((store(cloud).is_dir(), game["store_import"], kept["teardown_reason"]))
        return delete(droplet_id)

    cloud.provider.delete_droplet = delete_droplet
    return seen


@play_only
def test_a_finished_episode_is_copied_before_its_verified_teardown_and_imported_after(cloud):
    seen = watch_the_delete(cloud)
    controller = finishes(cloud)
    cloud.assert_torn_down("r1", "import_pending")
    torn = cloud.game()
    assert (torn.results_copy, torn.store_import) == ("copied", None)
    # The copy streams as a battery's does: capped at 1 GiB and 15 minutes.
    (copy,) = calls_for(cloud, "evidence")
    assert shlex.split(copy[1][-1])[:3] == ["head", "-c", str((1 << 30) + 1)] and copy[3] == 900
    assert (cloud.root / "results" / "r1.tar.gz").read_bytes() == EPISODE_ARCHIVE
    # No store was in place at the teardown's first delete, and the run said why.
    assert seen[:1] == [(False, None, "import_pending")]
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "imported", WON)
    assert cloud.transport.steps() == ["status", "evidence"]
    (listed,) = Store(store(cloud)).list_episodes()
    assert (listed["episode_id"], listed["summary"]["outcome"]) == (EPISODE_ID, "WIN")


@play_only
@pytest.mark.parametrize(("outcome", "reason", "ended"), [
    ("GAME_LOSS", "VERIFIED_ENGINE_TERMINAL", "succeeded"),
    ("BUDGET_EXHAUSTED", "STEP_BUDGET", "episode_incomplete"),
    ("INFRASTRUCTURE_FAILURE", "BRIDGE_LOST", "episode_incomplete"),
], ids=["loss", "budget", "infrastructure"])
def test_only_an_episode_that_reached_a_game_terminal_succeeds(cloud, outcome, reason, ended):
    finishes(cloud, packed(episode_members(outcome, reason))).supervise()
    cloud.assert_torn_down("r1", ended)
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("imported", EpisodeSummary(
        episode_id=EPISODE_ID, outcome=outcome, reason=reason))


@play_only
def test_an_episode_with_no_terminal_event_is_imported_but_incomplete(cloud):
    finishes(cloud, packed(episode_members(finished=False))).supervise()
    cloud.assert_torn_down("r1", "episode_incomplete")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == (
        "imported", EpisodeSummary(episode_id=EPISODE_ID))
    assert store(cloud).is_dir()


@play_only
def test_a_failed_episode_is_torn_down_as_failed_and_still_imported(cloud):
    controller = finishes(cloud, packed(episode_members(finished=False)), "failed",
                          "bh run exit 1")
    torn = cloud.assert_torn_down("r1", "worker_failed:episode")
    torn_game = cloud.game()
    controller.supervise()
    record = cloud.assert_torn_down("r1", "worker_failed:episode")
    game = cloud.game()
    assert (game.results_copy, game.store_import, game.episode_summary) == (
        "copied", "imported", EpisodeSummary(episode_id=EPISODE_ID))
    # The reason was final at the teardown, so the import adds no history.
    assert record.history == torn.history and game.history == torn_game.history
    assert store(cloud).is_dir()


@play_only
@pytest.mark.parametrize(("state", "reason", "ended"), [
    ("finished", None, "store_not_imported"),
    ("failed", "evidence not packed: several_episodes", "worker_failed:episode"),
    ("failed", "bh run exit 1", "worker_failed:episode"),
], ids=["finished", "pack-failed", "failed"])
def test_an_episode_with_nothing_packed_brings_nothing_home(cloud, state, reason, ended):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(state, "episode", reason, beats=3)]
    cloud.clock.advance(10)
    controller.tick()
    cloud.assert_torn_down("r1", ended)
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        None, None, None)
    assert cloud.transport.steps() == ["status"]


@play_only
def test_a_worker_that_fails_its_certificate_stage_brings_nothing_home(cloud):
    cloud.transport.statuses = [worker_status("failed", "certificate",
                                              "certificate.json sha256 mismatch")]
    controller = cloud.controller(channel=None)
    controller.launch("r1")
    controller.tick()
    controller.tick()
    cloud.assert_torn_down("r1", "worker_failed:certificate")
    record = cloud.game()
    assert (record.results_copy, record.store_import) == (None, None)
    assert calls_for(cloud, "evidence") == []


@play_only
@pytest.mark.parametrize(("serve", "failure", "named"), [
    (lambda archive: archive[:-1] + bytes([archive[-1] ^ 1]), None, "evidence_mismatch"),
    (lambda archive: b"", None, "evidence_missing"),
    (None, "timed_out", "ssh_timed_out"),
], ids=["altered", "missing", "timed_out"])
def test_a_failed_copy_imports_nothing_and_the_teardown_follows(cloud, serve, failure, named):
    controller = running(cloud)
    if serve is not None:
        cloud.transport.evidence = serve(EPISODE_ARCHIVE)
    if failure is not None:
        cloud.transport.failures = {"evidence": failure}
    cloud.transport.statuses = [worker_status("finished", "episode", beats=2,
                                              evidence=EPISODE_ARCHIVE)]
    controller.tick()
    cloud.assert_torn_down("r1", "store_not_imported")
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        named, None, None)
    assert not (cloud.root / "stores").exists()


def fails_to_make_durable(cloud, monkeypatch, step):
    """The copy's `step` fails, as a failing disk would: "file", the sync of the checked
    file; "rename", its rename into place; or "directory", the sync of its directory after
    the rename. Every other sync and replace goes through."""
    folder = cloud.root / "results"
    fsync, replace = os.fsync, os.replace
    renamed = []

    def failing_fsync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if ((step == "file" and path.parent == folder)
                or (step == "directory" and path == folder and renamed)):
            raise OSError(errno.EIO, "not synced")
        fsync(descriptor)

    def failing_replace(source, target):
        if Path(target) == folder / "r1.tar.gz":
            if step == "rename":
                raise OSError(errno.EIO, "not renamed")
            renamed.append(target)
        replace(source, target)

    monkeypatch.setattr(os, "fsync", failing_fsync)
    monkeypatch.setattr(os, "replace", failing_replace)


@pytest.mark.parametrize("step", ["file", "rename", "directory"])
def test_a_copy_not_made_durable_is_unsynced_kept_and_the_teardown_still_follows(
        cloud, monkeypatch, step):
    controller = running(cloud)
    fails_to_make_durable(cloud, monkeypatch, step)
    receipts = []
    delete = cloud.provider.delete_droplet

    def delete_droplet(droplet_id):
        kept = json.loads((cloud.root / "games" / "r1.json").read_text())
        receipts.append(kept["results_copy"])
        return delete(droplet_id)

    cloud.provider.delete_droplet = delete_droplet
    cloud.transport.statuses = [worker_status("finished", stage_of(cloud), beats=2,
                                              evidence=cloud.transport.evidence)]
    controller.tick()
    controller.supervise()
    # No receipt said copied, even at the first delete, and the teardown still went through.
    assert receipts[:1] == ["evidence_unsynced"]
    cloud.assert_torn_down("r1", cloud.finished_reason)
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.certificate) == (
        "evidence_unsynced", None, None)
    # The file stays where it got to: in place only if its rename went through.
    (kept,) = (cloud.root / "results").iterdir()
    assert kept.read_bytes() == cloud.transport.evidence
    assert (kept.name == "r1.tar.gz") == (step == "directory")
    assert not (cloud.root / "stores").exists()


def test_a_copy_is_synced_before_its_rename_and_its_directory_after(cloud, monkeypatch):
    controller = running(cloud)
    folder = cloud.root / "results"
    fsync, replace = os.fsync, os.replace
    steps = []

    def recording_fsync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        if path == folder:
            steps.append(("sync directory",))
        elif path.parent == folder:
            steps.append(("sync file", path.name, path.read_bytes() == cloud.transport.evidence))
        fsync(descriptor)

    def recording_replace(source, target):
        if Path(target).parent == folder:
            steps.append(("rename", Path(source).name, Path(target).name))
        replace(source, target)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(os, "replace", recording_replace)
    cloud.transport.statuses = [worker_status("finished", stage_of(cloud), beats=2,
                                              evidence=cloud.transport.evidence)]
    controller.tick()
    assert cloud.game().results_copy == "copied"
    # The checked file is synced whole, then renamed into place, then its directory synced.
    assert [step[0] for step in steps] == ["sync file", "rename", "sync directory"]
    (_, synced, whole), (_, renamed, target), _ = steps
    assert whole and (renamed, target) == (synced, "r1.tar.gz")


@play_only
@pytest.mark.parametrize(("state", "reason", "ended"), [
    ("finished", None, "store_not_imported"),
    ("failed", "bh run exit 1", "worker_failed:episode"),
], ids=["finished", "failed"])
def test_an_import_that_fails_is_named_after_the_teardown(cloud, state, reason, ended):
    finishes(cloud, packed(episode_members() | {"index.sqlite3": b"not a member"}), state,
             reason).supervise()
    cloud.assert_torn_down("r1", ended)
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "bad_member_name", None)
    assert os.listdir(cloud.root / "stores") == []


def restamped(archive):
    """The same gzip tar under another header time: a valid archive of the same size whose
    bytes differ."""
    stamp = int.from_bytes(archive[4:8], "little") ^ 1
    return archive[:4] + stamp.to_bytes(4, "little") + archive[8:]


def stays_final(cloud, archive):
    """With the copied archive back in place, a later pass changes no record and builds no
    store."""
    archive.write_bytes(EPISODE_ARCHIVE)
    before = (snapshot(cloud.root / "runs"), snapshot(cloud.root / "games"))
    cloud.restarted(channel=None).recover()
    assert (snapshot(cloud.root / "runs"), snapshot(cloud.root / "games")) == before
    assert os.listdir(cloud.root / "stores") == []


# What takes a retained archive's place before its import: another valid archive; one of
# the same size, which only its SHA256 tells apart; or the archive cut short.
CHANGED = {"substituted": packed(episode_members("GAME_LOSS", "VERIFIED_ENGINE_TERMINAL")),
           "same-size": restamped(EPISODE_ARCHIVE),
           "truncated": EPISODE_ARCHIVE[:len(EPISODE_ARCHIVE) // 2]}


@play_only
@pytest.mark.parametrize("change", CHANGED)
def test_an_archive_changed_before_a_restarts_import_is_refused_as_a_mismatch_and_stays(
        cloud, change):
    finishes(cloud)
    archive = cloud.root / "results" / "r1.tar.gz"
    archive.write_bytes(CHANGED[change])
    cloud.restarted(channel=None).recover()
    cloud.assert_torn_down("r1", "store_not_imported")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("archive_mismatch", None)
    # No store was built, and the archive stays as it was found.
    assert os.listdir(cloud.root / "stores") == []
    assert archive.read_bytes() == CHANGED[change]
    stays_final(cloud, archive)


@play_only
def test_a_missing_archive_is_unreadable_and_final(cloud):
    controller = finishes(cloud)
    archive = cloud.root / "results" / "r1.tar.gz"
    archive.unlink()
    controller.supervise()
    cloud.assert_torn_down("r1", "store_not_imported")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("archive_unreadable", None)
    assert os.listdir(cloud.root / "stores") == []
    stays_final(cloud, archive)


# Each step the import's cap may pass in, after the check before the reindex.
SLOW_STEPS = {"reindex": (Store, "reindex"), "summary": (stores, "checked_summary"),
              "sync": (stores, "sync_tree")}


@play_only
@pytest.mark.parametrize("step", SLOW_STEPS)
def test_an_import_whose_cap_passes_before_its_rename_commits_nothing(cloud, monkeypatch,
                                                                      step):
    owner, name = SLOW_STEPS[step]
    run = getattr(owner, name)

    def slow(*arguments):
        done = run(*arguments)
        cloud.clock.advance(stores.IMPORT_SECONDS + 1)
        return done

    monkeypatch.setattr(owner, name, slow)
    finishes(cloud).supervise()
    cloud.assert_torn_down("r1", "store_not_imported")
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "import_timed_out", None)
    # Nothing was renamed into place, and the hidden directory is gone.
    assert os.listdir(cloud.root / "stores") == []


@play_only
def test_a_restart_after_the_stores_rename_imports_it_again_with_the_same_summary(
        cloud, monkeypatch):
    controller = finishes(cloud)
    returned = []
    import_store = homecoming_module.import_store

    def stopping(*arguments):
        returned.append(import_store(*arguments))
        if len(returned) == 1:
            # The controller stops once the store is in place, before the run is saved.
            raise RuntimeError("stopped")
        return returned[-1]

    monkeypatch.setattr(homecoming_module, "import_store", stopping)
    with pytest.raises(RuntimeError):
        controller.supervise()
    cloud.assert_torn_down("r1", "import_pending")
    kept = cloud.game()
    assert (kept.results_copy, kept.store_import) == ("copied", None)
    placed = snapshot(store(cloud))
    cloud.restarted(channel=None).recover()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert returned == [("imported", WON), ("imported", WON)]
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "imported", WON)
    assert len(calls_for(cloud, "evidence")) == 1
    # Only the index was written again.
    assert {name: kept for name, kept in snapshot(store(cloud)).items()
            if not name.startswith("index.sqlite3")} == {
        name: kept for name, kept in placed.items() if not name.startswith("index.sqlite3")}


@play_only
@pytest.mark.parametrize("other", ["run", "archive"])
def test_a_store_from_another_run_or_archive_is_left_as_it_was(cloud, tmp_path, other):
    # Imported before this run's copy, then left where this run's store belongs.
    archive = EPISODE_ARCHIVE if other == "run" else packed(episode_members())
    path = tmp_path / "earlier.tar.gz"
    path.write_bytes(archive)
    run_id = "r0" if other == "run" else "r1"
    assert stores.import_store(path, cloud.root, run_id, SimpleNamespace(**described(archive)),
                               cloud.clock)[0] == "imported"
    (cloud.root / "stores" / run_id).rename(store(cloud))
    before = snapshot(cloud.root / "stores")
    finishes(cloud).supervise()
    cloud.assert_torn_down("r1", "store_not_imported")
    record = cloud.game()
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "store_exists", None)
    assert snapshot(cloud.root / "stores") == before


def shown(cloud):
    """Each run's game's result, copy, import and episode, as status shows them."""
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    return [(run["result"], run["results_copy"], run["store_import"], run["episode"])
            for run in report["runs"]]


@play_only
def test_status_shows_the_store_import_and_the_episode(cloud):
    controller = finishes(cloud)
    assert shown(cloud) == [("import_pending", "copied", None, None)]
    controller.supervise()
    assert shown(cloud) == [("succeeded", "copied", "imported",
                             {"episode_id": EPISODE_ID, "outcome": "WIN"})]


def kept_from_main(created_at, worker_status, **fields):
    """A run torn down by earlier code, with the status it kept."""
    at = created_at.isoformat()
    return {
        "run_id": "r0", "state": "torn_down", "created_at": at,
        "deadline": (created_at + timedelta(hours=2)).isoformat(), "reserved_usd": 0.2,
        "resources": [{"kind": "droplet", "id": 4001, "delete_requested_at": at,
                       "acknowledged_at": at, "destroy_evidence": None,
                       "destroy_checked_at": at}],
        "released": [], "create_attempted_at": at, "create_rejected": False,
        "address": "192.0.2.9", "last_ssh_failure": None, "worker_started_at": at,
        "worker_status": worker_status | {"started_at": {worker_status["stage"]: at},
                                          "observed": {"kernel": "6.8.0-test"},
                                          "evidence": {}},
        "grace_from": at, "cancel_requested": False, "teardown_reason": "succeeded",
        "teardown_started_at": at, "verified_at": at, "settled_usd": 0.0,
        "history": [{"at": at, "state": state, "reason": reason} for state, reason in (
            ("provisioning", None), ("running", None), ("tearing_down", "succeeded"),
            ("torn_down", "succeeded"))],
    } | fields


# A status kept from before play existed, and one kept from the scripted driver's play,
# with the results file it copied.
KEPT = {
    "ready": ({"stage": "ready", "state": "ready", "reason": None, "finished_at": None}, {}),
    "scripted": ({"stage": "play", "state": "finished", "reason": None, "actions": 5,
                  "outcome": "won", "finished_at": None},
                 {"actions_seen": 5, "results_copy": "copied"}),
}


@pytest.mark.parametrize(("status", "fields"), KEPT.values(), ids=KEPT)
def test_a_run_kept_by_earlier_code_still_loads_and_shows(cloud, status, fields):
    runs = cloud.root / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "r0.json").write_text(json.dumps(kept_from_main(cloud.clock(), status, **fields)))
    kept = Ledger(cloud.root).get("r0").worker_status
    assert (kept.state, kept.stage, kept.actions, kept.outcome) == (
        status["state"], status["stage"], status.get("actions", 0), status.get("outcome"))
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    assert [(run["run_id"], run["results_copy"], run["store_import"], run["episode"])
            for run in report["runs"]] == [("r0", fields.get("results_copy"), None, None)]


def starts(cloud, monkeypatch):
    """At each import's start: its run's state, whether the run is settled and none of its
    Droplets is left, every run's state, and whether it checks the archive against the
    descriptor the run's record keeps."""
    seen = []
    import_store = homecoming_module.import_store

    def starting(archive, root, run_id, descriptor, *arguments):
        record = cloud.ledger.get(run_id)
        game = cloud.ledger.game_of(record)
        seen.append((record.state, record.settled_usd is not None,
                     not record.resource_ids() & set(cloud.provider.inventory),
                     [run.state for run in cloud.ledger.runs()],
                     descriptor == game.worker_status.evidence_archive))
        return import_store(archive, root, run_id, descriptor, *arguments)

    monkeypatch.setattr(homecoming_module, "import_store", starting)
    return seen


# An import's start as every path must see it: its run torn down, settled and gone, no other
# run live, and the size and SHA256 its copy checked, as its record keeps them.
STARTED = ("torn_down", True, True, ["torn_down"], True)


@play_only
@pytest.mark.parametrize(("finished", "ended"), [(True, "succeeded"),
                                                 (False, "episode_incomplete")],
                         ids=["won", "never-ended"])
def test_a_finished_runs_reason_reads_import_pending_until_its_import_ends(
        cloud, monkeypatch, finished, ended):
    controller = finishes(cloud, packed(episode_members(finished=finished)))
    torn = cloud.assert_torn_down("r1", "import_pending")
    torn_game = cloud.game()
    import_store = homecoming_module.import_store
    ended_at = []

    def taking_a_minute(*arguments):
        done = import_store(*arguments)
        cloud.clock.advance(60)
        ended_at.append(cloud.clock())
        return done

    monkeypatch.setattr(homecoming_module, "import_store", taking_a_minute)
    controller.supervise()
    record = cloud.assert_torn_down("r1", ended)
    # The worker's own history stays as its teardown wrote it; its game's result moves on.
    assert [(entry.state, entry.reason, entry.at) for entry in record.history[2:]] == [
        ("tearing_down", "import_pending", torn.teardown_started_at),
        ("torn_down", "import_pending", torn.verified_at)]
    game = cloud.game()
    assert game.history[:-1] == torn_game.history
    assert [(game.history[-1].state, game.history[-1].reason, game.history[-1].at)] == [
        ("ended", ended, *ended_at)]
    assert record.settled_usd == torn.settled_usd


# How the worker ended, and the reason its run ends with. On the restart path, a restarted
# controller imports the finished run's store.
IMPORT_PATHS = {"finished": ("finished", None, "succeeded"),
                "failed": ("failed", "bh run exit 1", "worker_failed:episode"),
                "restart": ("finished", None, "succeeded")}


@play_only
@pytest.mark.parametrize("path", IMPORT_PATHS)
def test_each_import_starts_once_its_run_is_verified_gone_and_settled(cloud, monkeypatch,
                                                                      path):
    state, reason, ended = IMPORT_PATHS[path]
    seen = starts(cloud, monkeypatch)
    controller = finishes(cloud, state=state, reason=reason)
    assert seen == []
    if path == "restart":
        cloud.restarted(channel=None).recover()
    else:
        controller.supervise()
    cloud.assert_torn_down("r1", ended)
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("imported", WON)
    assert seen == [STARTED]


@play_only
def test_a_run_torn_down_past_its_deadline_still_imports(cloud):
    controller = running(cloud)
    # The deleted Droplet reads back three more times, so its teardown takes seconds.
    cloud.provider.destroy_reads = 3
    deadline = cloud.ledger.get("r1").deadline
    cloud.clock.now = deadline - timedelta(seconds=1)
    cloud.transport.statuses = [worker_status("finished", "episode", beats=2,
                                              evidence=EPISODE_ARCHIVE)]
    controller.tick()
    assert cloud.assert_torn_down("r1", "import_pending").verified_at > deadline
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("imported", WON)


def seed_run(cloud, run_id, state, reason=None, droplet=None, **fields):
    """A second run in `state`, as a controller left it, with `droplet` as its Droplet if a
    test gives one. `fields` are the worker's; a running one's game is playing, as its boot
    leaves it, and any other's is left as admitted."""
    record, game = cloud.controller().persist_new(run_id)
    if state == "running":
        game.grace_from = cloud.clock()
        game.move("playing", game.grace_from)
        cloud.ledger.save_game(game)
    if droplet is not None:
        record.remember(droplet)
    for name, value in fields.items():
        setattr(record, name, value)
    record.teardown_reason = reason
    record.teardown_started_at = cloud.clock() if reason else None
    record.move(state, cloud.clock(), reason)
    cloud.ledger.save(record)


@play_only
def test_no_import_starts_while_another_run_is_still_running(cloud):
    finishes(cloud)
    droplet = cloud.provider.seed(cloud.settings.owner_tag, run_tag("r2"))
    seed_run(cloud, "r2", "running", droplet=droplet.id, address="192.0.2.9",
             worker_started_at=cloud.clock())
    cloud.transport.statuses = [worker_status(beats=1), worker_status("finished", beats=2)]
    controller = cloud.restarted(channel=None)
    controller.recover()
    assert cloud.ledger.get("r2").state == "running"
    cloud.assert_torn_down("r1", "import_pending")
    assert cloud.game().store_import is None
    assert not (cloud.root / "stores").exists()
    controller.supervise()
    cloud.assert_torn_down("r2", "store_not_imported")
    cloud.assert_torn_down("r1", "succeeded")
    assert cloud.game().store_import == "imported"


@play_only
@pytest.mark.parametrize("state", ["tearing_down", "create_unresolved", "cleanup_unverified"])
def test_a_second_run_still_cleaning_up_holds_every_import_back(cloud, state):
    controller = finishes(cloud)
    # A Droplet gone with no DELETE of ours acknowledged, whose cleanup only the action log
    # can verify; an unresolved create has none to find yet.
    droplet = None if state == "create_unresolved" else cloud.provider.allocate()
    reason = "create_failed" if droplet is None else "cancelled"
    seed_run(cloud, "r2", state, reason, droplet)
    controller.supervise()
    # Its cleanup was tried, and the import waits.
    assert cloud.ledger.get("r2").live and ("list", run_tag("r2")) in cloud.provider.calls
    cloud.assert_torn_down("r1", "import_pending")
    assert cloud.game().store_import is None
    if droplet is None:
        cloud.provider.seed(cloud.settings.owner_tag, run_tag("r2"))
    else:
        cloud.provider.log_destroy(droplet)
    controller.supervise()
    cloud.assert_torn_down("r2", reason)
    cloud.assert_torn_down("r1", "succeeded")
    assert cloud.game().store_import == "imported"


@play_only
def test_an_import_that_never_finishes_leaves_its_run_torn_down_settled_and_pending(
        cloud, monkeypatch):
    controller = finishes(cloud)
    settled = cloud.assert_torn_down("r1", "import_pending").settled_usd
    stalled = []

    def stalling(*arguments):
        record = cloud.ledger.get("r1")
        stalled.append((record.state, record.settled_usd, cloud.owned_ids("r1")))
        raise Stopped

    monkeypatch.setattr(stores, "write_member", stalling)
    with pytest.raises(Stopped):
        controller.supervise()
    assert stalled == [("torn_down", settled, [])]
    record = cloud.assert_torn_down("r1", "import_pending")
    assert (record.settled_usd, cloud.game().store_import) == (settled, None)
    monkeypatch.undo()
    cloud.restarted(channel=None).recover()
    cloud.assert_torn_down("r1", "succeeded")
    assert cloud.game().store_import == "imported"
    # The next attempt removed the hidden directory the stalled one left.
    assert os.listdir(cloud.root / "stores") == ["r1"]


@play_only
def test_a_crash_just_after_the_teardown_begins_recovers_then_imports_from_the_record(
        cloud, monkeypatch):
    delete = cloud.provider.delete_droplet

    def crashing(droplet_id):
        cloud.provider.delete_droplet = delete
        raise Stopped

    cloud.provider.delete_droplet = crashing
    with pytest.raises(Stopped):
        finishes(cloud)
    kept = cloud.ledger.get("r1")
    game = cloud.game()
    # The save that began the teardown kept the copy, its size and SHA256, and the reason.
    assert (kept.state, kept.teardown_reason, game.results_copy, game.store_import) == (
        "tearing_down", "import_pending", "copied", None)
    assert game.worker_status.evidence_archive.model_dump() == described(EPISODE_ARCHIVE)
    cloud.transport.calls.clear()
    seen = starts(cloud, monkeypatch)
    cloud.restarted(channel=None).recover()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("imported", WON)
    assert seen == [STARTED]
    # Nothing was asked of the worker.
    assert cloud.transport.calls == []


@play_only
@pytest.mark.parametrize("gone", [False, True], ids=["store-in-place", "store-gone"])
def test_a_failed_sync_after_the_rename_keeps_the_import_pending_until_a_later_sync(
        cloud, monkeypatch, gone):
    controller = finishes(cloud)
    sync = stores.sync_directory

    def failing(path):
        if path == cloud.root / "stores":
            raise OSError("not synced")
        sync(path)

    monkeypatch.setattr(stores, "sync_directory", failing)
    controller.supervise()
    cloud.assert_torn_down("r1", "import_pending")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("directory_sync_failed", WON)
    placed = snapshot(store(cloud))
    opened = []
    open_store = stores.Store

    def opening(root, **options):
        opened.append(root)
        return open_store(root, **options)

    monkeypatch.setattr(stores, "Store", opening)
    controller.supervise()
    assert cloud.game().store_import == "directory_sync_failed"
    if gone:
        # A power loss undid the rename.
        shutil.rmtree(store(cloud))
    monkeypatch.setattr(stores, "sync_directory", sync)
    cloud.restarted(channel=None).recover()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("imported", WON)
    assert [(entry.state, entry.reason) for entry in record.history[-2:]] == [
        ("ended", "import_pending"), ("ended", "succeeded")]
    if gone:
        # Imported afresh from the archive, through a hidden directory of its own.
        assert [root.name.startswith(".r1.") for root in opened] == [True]
    else:
        # Neither later pass opened the store, and no file in it changed.
        assert opened == [] and snapshot(store(cloud)) == placed


@play_only
def test_a_pass_that_finds_the_import_lock_held_skips_and_changes_nothing(cloud):
    finishes(cloud)
    before = (snapshot(cloud.root / "runs"), snapshot(cloud.root / "games"))
    with Ledger(cloud.root).import_lock():
        cloud.restarted(channel=None).recover()
    assert (snapshot(cloud.root / "runs"), snapshot(cloud.root / "games")) == before
    assert not (cloud.root / "stores").exists()
    cloud.restarted(channel=None).recover()
    cloud.assert_torn_down("r1", "succeeded")
    assert cloud.game().store_import == "imported"


@play_only
def test_a_record_kept_from_the_scripted_driver_is_never_imported(cloud, monkeypatch):
    status, fields = KEPT["scripted"]
    path = cloud.root / "runs" / "r0.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(kept_from_main(cloud.clock(), status, **fields)))
    before = path.read_bytes()
    seen = starts(cloud, monkeypatch)
    controller = cloud.controller(channel=None)
    controller.recover()
    controller.supervise()
    assert seen == [] and path.read_bytes() == before
    assert not (cloud.root / "stores").exists()


@pytest.mark.parametrize("job_kind", ["certify"])
def test_a_certify_run_with_a_copied_archive_is_never_imported(cloud, monkeypatch):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status("finished", "battery", beats=9,
                                              evidence=cloud.transport.evidence)]
    controller.tick()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.results_copy, record.certificate) == ("copied", "stored")
    files = [cloud.root / "runs" / "r1.json", cloud.root / "games" / "r1.json"]
    before = [path.read_bytes() for path in files]
    seen = starts(cloud, monkeypatch)
    controller.supervise()
    cloud.restarted(channel=None).recover()
    assert seen == [] and [path.read_bytes() for path in files] == before
    assert not (cloud.root / "stores").exists()

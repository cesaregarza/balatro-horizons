"""A running run, read over the SSH channel: the heartbeat and failures for either kind,
then a play run's copy of its episode, the import into a store of its own and the
teardown that follows. The fake transport answers every call, so nothing connects.

Each test starts from a run its boot has just moved to running; the boot's own rule is
tested with the boot. The heartbeat grace is 120 seconds and the run deadline falls two
hours after the create.
"""

import hashlib
import json
import os
import shlex
from datetime import timedelta

import pytest
from cloud_support import (
    EPISODE_ARCHIVE,
    EPISODE_ID,
    episode_members,
    packed,
    play_only,
    snapshot,
    worker_status,
)

from balatro_horizons.cloud import controller as controller_module
from balatro_horizons.cloud import stores
from balatro_horizons.cloud.ledger import EpisodeSummary, Ledger
from balatro_horizons.cloud.status import status_report
from balatro_horizons.storage.journal import Store

WON = EpisodeSummary(episode_id=EPISODE_ID, outcome="WIN", reason="VERIFIED_ENGINE_TERMINAL")
UNITS = "unit 1: running=no main=killed/9 result=oom-kill journal_oom=yes"


def stage_of(cloud):
    """The stage a running worker of this kind reports: its job's own last one."""
    return "episode" if cloud.kind == "play" else "battery"


def running(cloud):
    """Launch, install, and move the run to running as its boot would."""
    controller = cloud.controller(channel=None)
    assert controller.launch("r1")["outcome"] == "launched"
    controller.tick()
    record = cloud.ledger.get("r1")
    assert record.state == "provisioning" and record.worker_started_at is not None
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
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
    record = cloud.ledger.get("r1")
    assert record.state == "running"
    assert (record.beats_seen, after_create(cloud, record.grace_from)) == (4, 400)
    assert record.worker_status.beats == 4


def test_the_grace_restarts_from_when_the_read_returns(cloud):
    # The first read starts 100 seconds in and takes 30 to bring a higher count.
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=1)]
    cloud.transport.durations = {"status": 30}
    cloud.clock.advance(100)
    controller.tick()
    assert after_create(cloud, cloud.ledger.get("r1").grace_from) == 130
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
        graces.append(after_create(cloud, cloud.ledger.get("r1").grace_from))
    # Only the first read shows a higher count; the same count again is no progress.
    assert graces == [60, 60, 60]
    record = cloud.assert_torn_down("r1", "heartbeat_lost")
    assert cloud.transport.steps() == ["status", "status", "status"]
    assert record.results_copy is None and not (cloud.root / "results").exists()


def test_a_failed_status_tears_down_in_that_tick_and_keeps_its_evidence(cloud):
    controller = running(cloud)
    failed = worker_status("failed", stage_of(cloud), "bh run exit 1", beats=2)
    failed["evidence"] = {"stage_log": "a capped tail"}
    failed["observed"]["game_units"] = UNITS
    cloud.transport.statuses = [failed]
    cloud.clock.advance(10)
    controller.tick()
    record = cloud.assert_torn_down("r1", f"worker_failed:{stage_of(cloud)}")
    kept = record.worker_status
    assert (kept.reason, kept.evidence, kept.observed["game_units"]) == (
        "bh run exit 1", {"stage_log": "a capped tail"}, UNITS)
    # Nothing was packed, so nothing is copied.
    assert cloud.transport.steps() == ["status"] and record.results_copy is None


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
    record = cloud.assert_torn_down("r1", "cancelled")
    assert cloud.transport.steps() == []
    assert record.results_copy is None and not (cloud.root / "results").exists()


def test_the_running_read_may_take_only_the_time_left(cloud):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status(stage=stage_of(cloud), beats=1)]
    cloud.clock.advance(7200 - 30)
    controller.tick()
    assert [call[3] for call in cloud.transport.calls] == [30]
    assert cloud.ledger.get("r1").state == "running"


def finishes(cloud, archive=EPISODE_ARCHIVE, state="finished", reason=None):
    """The episode ends with `archive` packed, and the tick that reads it ends the run."""
    controller = running(cloud)
    cloud.transport.evidence = archive
    cloud.transport.statuses = [worker_status(state, "episode", reason, beats=9,
                                              evidence=archive)]
    cloud.clock.advance(10)
    controller.tick()


def watch_the_delete(cloud):
    """Whether the store is in place, and what the run says of it, at each delete."""
    seen = []
    delete = cloud.provider.delete_droplet

    def delete_droplet(droplet_id):
        kept = json.loads((cloud.root / "runs" / "r1.json").read_text())
        seen.append((store(cloud).is_dir(), kept.get("store_import")))
        return delete(droplet_id)

    cloud.provider.delete_droplet = delete_droplet
    return seen


@play_only
def test_a_finished_episode_is_copied_and_imported_before_its_verified_teardown(cloud):
    seen = watch_the_delete(cloud)
    finishes(cloud)
    record = cloud.assert_torn_down("r1", "succeeded")
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "imported", WON)
    assert cloud.transport.steps() == ["status", "evidence"]
    # The copy streams as a battery's does: capped at 1 GiB and 15 minutes.
    (copy,) = calls_for(cloud, "evidence")
    assert shlex.split(copy[1][-1])[:3] == ["head", "-c", str((1 << 30) + 1)] and copy[3] == 900
    assert (cloud.root / "results" / "r1.tar.gz").read_bytes() == EPISODE_ARCHIVE
    (listed,) = Store(store(cloud)).list_episodes()
    assert (listed["episode_id"], listed["summary"]["outcome"]) == (EPISODE_ID, "WIN")
    # The store was in place, and the run said so, before the teardown's first delete.
    assert seen[:1] == [(True, "imported")]


@play_only
@pytest.mark.parametrize(("outcome", "reason", "ended"), [
    ("GAME_LOSS", "VERIFIED_ENGINE_TERMINAL", "succeeded"),
    ("BUDGET_EXHAUSTED", "STEP_BUDGET", "episode_incomplete"),
    ("INFRASTRUCTURE_FAILURE", "BRIDGE_LOST", "episode_incomplete"),
], ids=["loss", "budget", "infrastructure"])
def test_only_an_episode_that_reached_a_game_terminal_succeeds(cloud, outcome, reason, ended):
    finishes(cloud, packed(episode_members(outcome, reason)))
    record = cloud.assert_torn_down("r1", ended)
    assert (record.store_import, record.episode_summary) == ("imported", EpisodeSummary(
        episode_id=EPISODE_ID, outcome=outcome, reason=reason))


@play_only
def test_an_episode_with_no_terminal_event_is_imported_but_incomplete(cloud):
    finishes(cloud, packed(episode_members(finished=False)))
    record = cloud.assert_torn_down("r1", "episode_incomplete")
    assert (record.store_import, record.episode_summary) == (
        "imported", EpisodeSummary(episode_id=EPISODE_ID))
    assert store(cloud).is_dir()


@play_only
def test_a_failed_episode_is_still_imported_and_torn_down_as_failed(cloud):
    finishes(cloud, packed(episode_members(finished=False)), "failed", "bh run exit 1")
    record = cloud.assert_torn_down("r1", "worker_failed:episode")
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "imported", EpisodeSummary(episode_id=EPISODE_ID))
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
    record = cloud.assert_torn_down("r1", ended)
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
    record = cloud.assert_torn_down("r1", "worker_failed:certificate")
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
    record = cloud.assert_torn_down("r1", "store_not_imported")
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        named, None, None)
    assert not (cloud.root / "stores").exists()


@play_only
@pytest.mark.parametrize(("state", "reason", "ended"), [
    ("finished", None, "store_not_imported"),
    ("failed", "bh run exit 1", "worker_failed:episode"),
], ids=["finished", "failed"])
def test_an_import_that_fails_is_named_and_the_teardown_follows(cloud, state, reason, ended):
    finishes(cloud, packed(episode_members() | {"index.sqlite3": b"not a member"}), state,
             reason)
    record = cloud.assert_torn_down("r1", ended)
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "bad_member_name", None)
    assert os.listdir(cloud.root / "stores") == []


def slowed(cloud, monkeypatch, name):
    """The import's `name` step takes a minute, run with half a minute left."""
    step = getattr(stores, name)

    def slow(*arguments):
        done = step(*arguments)
        cloud.clock.advance(60)
        return done

    monkeypatch.setattr(stores, name, slow)
    cloud.clock.now = cloud.ledger.get("r1").deadline - timedelta(seconds=30)


@play_only
@pytest.mark.parametrize("name", ["write_member", "write_members"],
                         ids=["between-members", "before-the-reindex"])
def test_an_import_the_deadline_cuts_off_leaves_nothing_and_the_teardown_follows(
        cloud, monkeypatch, name):
    controller = running(cloud)
    slowed(cloud, monkeypatch, name)
    cloud.transport.statuses = [worker_status("finished", "episode", beats=2,
                                              evidence=EPISODE_ARCHIVE)]
    controller.tick()
    record = cloud.assert_torn_down("r1", "store_not_imported")
    assert (record.results_copy, record.store_import) == ("copied", "no_time_left")
    assert os.listdir(cloud.root / "stores") == []


@play_only
def test_a_restart_after_the_stores_rename_imports_it_again_with_the_same_summary(
        cloud, monkeypatch):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status("finished", "episode", beats=2,
                                              evidence=EPISODE_ARCHIVE)]
    returned = []
    import_store = controller_module.import_store

    def stopping(*arguments):
        returned.append(import_store(*arguments))
        if len(returned) == 1:
            # The controller stops once the store is in place, before the run is saved.
            raise RuntimeError("stopped")
        return returned[-1]

    monkeypatch.setattr(controller_module, "import_store", stopping)
    cloud.clock.advance(10)
    with pytest.raises(RuntimeError):
        controller.tick()
    kept = cloud.ledger.get("r1")
    assert (kept.state, kept.results_copy, kept.store_import) == ("running", None, None)
    placed = snapshot(store(cloud))
    cloud.restarted(channel=None).tick()
    record = cloud.assert_torn_down("r1", "succeeded")
    assert returned == [("imported", WON), ("imported", WON)]
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "imported", WON)
    assert len(calls_for(cloud, "evidence")) == 2
    # Only the index was written again.
    assert {name: kept for name, kept in snapshot(store(cloud)).items()
            if not name.startswith("index.sqlite3")} == {
        name: kept for name, kept in placed.items() if not name.startswith("index.sqlite3")}


@play_only
@pytest.mark.parametrize("other", ["run", "archive"])
def test_a_store_from_another_run_or_archive_is_left_as_it_was_and_the_teardown_follows(
        cloud, tmp_path, other):
    # Imported before this run's copy, then left where this run's store belongs.
    archive = EPISODE_ARCHIVE if other == "run" else packed(episode_members())
    path = tmp_path / "earlier.tar.gz"
    path.write_bytes(archive)
    run_id = "r0" if other == "run" else "r1"
    assert stores.import_store(path, cloud.root, run_id, hashlib.sha256(archive).hexdigest(),
                               cloud.clock() + timedelta(hours=1), cloud.clock)[0] == "imported"
    (cloud.root / "stores" / run_id).rename(store(cloud))
    before = snapshot(cloud.root / "stores")
    finishes(cloud)
    record = cloud.assert_torn_down("r1", "store_not_imported")
    assert (record.results_copy, record.store_import, record.episode_summary) == (
        "copied", "store_exists", None)
    assert snapshot(cloud.root / "stores") == before


@play_only
def test_status_shows_the_store_import_and_the_episode(cloud):
    finishes(cloud)
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    assert [(run["results_copy"], run["store_import"], run["episode"])
            for run in report["runs"]] == [
        ("copied", "imported", {"episode_id": EPISODE_ID, "outcome": "WIN"})]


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

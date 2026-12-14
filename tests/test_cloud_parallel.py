"""Several runs under one controller: each run's steps go on beside the others', a run's
failure stays its own, a step's run lock keeps other writers off that run, and a crash in
the middle of a batch leaves every run it recorded to the restart."""

import argparse
import fcntl
import json
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cloud_support import (
    HOLD_SECONDS,
    Cloud,
    KindController,
    OneAtATime,
    cloud_settings,
    launch_lines,
    worker_status,
)
from model_support import FAKE_KEY, LUNA

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli.parser import build_parser
from balatro_horizons.cloud import controller as cloud_controller
from balatro_horizons.cloud import games
from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.digitalocean import REQUEST_SECONDS
from balatro_horizons.cloud.fake import SimulatedCrash
from balatro_horizons.cloud.hostkey import KEYGEN_SECONDS, known_hosts_path
from balatro_horizons.cloud.install import boot_deadline
from balatro_horizons.cloud.ledger import Ledger, LedgerBusy, ModelRun, RunRecord
from balatro_horizons.cloud.model_run import EpisodeChoice, ModelLinks
from balatro_horizons.cloud.model_spend import SpendBook, read_spend, spend_path, totals
from balatro_horizons.cloud.settings import run_tag, utc_now
from balatro_horizons.cloud.status import status_report

STAGE = {"play": "episode", "certify": "battery"}
KEYED = {"OPENAI_API_KEY": FAKE_KEY}
MODEL_RUN = ModelRun(agent="luna6", model="gpt-6-luna", max_episode_cost_usd=1.0,
                     max_batch_cost_usd=2.0)
MODEL = EpisodeChoice("luna6", LUNA, True, 1.0, 2.0)


def parallel(tmp_path, kind, workers=1, **settings):
    """A cloud whose runs' steps go on side by side: a short poll, so a tick waits only
    briefly on a step still in flight, and a provider that takes one call at a time. It
    has room for `workers` live runs."""
    settings = cloud_settings(**{"poll_seconds": 0.2} | settings).model_copy(
        update={"max_concurrent_workers": workers})
    cloud = Cloud(tmp_path / "cloud", settings=settings, kind=kind)
    cloud.provider = OneAtATime(cloud.provider, cloud.root, cloud.clock)
    return cloud


def seed_running(cloud, run_id, **fields):
    """A second run, running on a Droplet of its own, as the other run of a batch would be."""
    droplet = cloud.provider.seed(cloud.settings.owner_tag, run_tag(run_id))
    record, game = cloud.controller().persist_new(run_id, cloud.kind)
    record.remember(droplet.id)
    record.address = "192.0.2.9"
    record.worker_started_at = game.grace_from = cloud.clock()
    for name, value in fields.items():
        setattr(record if name in RunRecord.model_fields else game, name, value)
    record.move("running", cloud.clock())
    cloud.ledger.save(record)
    # Its game is playing, with the limit its worker's deadline sets.
    games.start(cloud.ledger, cloud.settings, record, game, cloud.clock())
    games.playing(cloud.ledger, game, cloud.clock())
    return record


def between_ticks(cloud, ready, then):
    """The controller's sleep: the clock moves on, then `then` runs once `ready` holds. It
    runs between ticks, so what it lets go goes on only if the loop does."""

    def sleep(seconds):
        cloud.clock.advance(seconds)
        if ready():
            then()

    return sleep


def ledger_free(cloud):
    """Whether the ledger lock is free: taking it without waiting succeeds."""
    try:
        with Ledger(cloud.root).lock():
            return True
    except LedgerBusy:
        return False


def calls_of(cloud, run_id):
    """The steps of a run's SSH calls, in order."""
    return [step for called, step in cloud.transport.runs_steps() if called == run_id]


def test_a_held_push_stops_no_other_runs_reads_heartbeat_or_deadline(tmp_path, job_kind):
    cloud = parallel(tmp_path, job_kind)
    stage = STAGE[job_kind]
    cloud.transport.statuses = {
        "r1": [worker_status("finished", stage, beats=1)],
        # r2's heartbeat count grows with every read.
        "r2": [worker_status(stage=stage, beats=beats) for beats in range(1, 100)]}
    released, at_release, free, probing = threading.Event(), [], [], threading.Lock()

    def r2_ended():
        if cloud.ledger.get("r2").state != "torn_down":
            return False
        if not at_release:
            at_release.append(calls_of(cloud, "r1"))
        return True

    def probe(run_id, step):
        # One probe at a time, so two never take the lock from each other.
        with probing:
            free.append(ledger_free(cloud))

    # r2's steps are settled, so its deadline is judged to the poll however slowly one runs.
    controller = cloud.controller(channel=None, settled=["r2"],
                                  sleep=between_ticks(cloud, r2_ended, released.set))
    assert controller.launch("r1")["outcome"] == "launched"
    seed_running(cloud, "r2", deadline=cloud.clock() + timedelta(seconds=3))
    cloud.transport.holds[("r1", "push_harness")] = released
    cloud.transport.on_call = probe
    controller.supervise()
    assert cloud.transport.held_out == []
    # r1 made no call while its push was held, and no SSH call found the ledger lock held.
    assert at_release[0][-1] == "push_harness"
    assert free and all(free)
    record = cloud.assert_torn_down("r2", "deadline")
    assert cloud.game("r2").beats_seen >= 3
    late = record.teardown_started_at - record.deadline
    assert timedelta(0) <= late <= timedelta(seconds=cloud.settings.poll_seconds)
    cloud.assert_torn_down("r1", cloud.finished_reason)


def test_a_held_archive_copy_stops_no_other_runs_heartbeat_judgment(tmp_path, job_kind):
    cloud = parallel(tmp_path, job_kind, heartbeat_grace_seconds=1)
    stage, archive = STAGE[job_kind], cloud.transport.evidence
    cloud.transport.statuses = {
        "r1": [worker_status(stage=stage, beats=1),
               worker_status("finished", stage, beats=2, evidence=archive)],
        # r2's worker stops counting.
        "r2": [worker_status(stage=stage, beats=1)]}
    released = threading.Event()
    # r2's steps are settled, so its heartbeat is judged to the poll however slowly one runs.
    controller = cloud.controller(channel=None, settled=["r2"], sleep=between_ticks(
        cloud, lambda: cloud.ledger.get("r2").state == "torn_down", released.set))
    cloud.launched("r1", controller)
    seed_running(cloud, "r2")
    cloud.transport.holds[("r1", "evidence")] = released
    controller.supervise()
    assert cloud.transport.held_out == []
    record = cloud.assert_torn_down("r2", "heartbeat_lost")
    due = cloud.game("r2").grace_from + timedelta(seconds=cloud.settings.heartbeat_grace_seconds)
    assert timedelta(0) <= record.teardown_started_at - due <= timedelta(
        seconds=cloud.settings.poll_seconds)
    cloud.assert_torn_down("r1", "succeeded")
    assert cloud.game("r1").results_copy == "copied"


def finishes_once(cloud, run_id, ready):
    """The controller's sleep, which has the run's worker finish once `ready` holds, so the
    run is still supervised in the tick that made it hold."""
    return between_ticks(cloud, ready, lambda: cloud.channel.finish(run_id))


def fail_r1s_reads(cloud):
    """r1's status reads raise; r2's answer as before."""
    report = cloud.channel.report

    def failing(run_id, timeout):
        if run_id == "r1":
            raise RuntimeError("REPORT_FAILED")
        return report(run_id, timeout)

    cloud.channel.report = failing


def test_an_error_in_one_runs_step_tears_down_only_that_run(tmp_path, job_kind):
    cloud = parallel(tmp_path, job_kind)
    controller = cloud.launched("r1", cloud.controller(sleep=finishes_once(
        cloud, "r2", lambda: cloud.ledger.get("r1").state == "torn_down")))
    seed_running(cloud, "r2")
    fail_r1s_reads(cloud)
    with pytest.raises(RuntimeError, match="REPORT_FAILED"):
        controller.supervise()
    cloud.assert_torn_down("r1", "controller_error")
    cloud.assert_torn_down("r2", cloud.finished_reason)


@pytest.mark.parametrize("teardown_stops_it", [True, False],
                         ids=["teardown-stops-the-link", "teardown-leaves-the-link"])
def test_an_error_in_a_model_runs_step_stops_its_link_at_once_and_seals_its_spend(
        tmp_path, teardown_stops_it):
    cloud = parallel(tmp_path, "play")
    links = ModelLinks(cloud.root, cloud.transport,
                       AccessSettings.model_validate(cloud.access_file()), environ=KEYED)
    seen = []

    def r1_failed():
        # Noted once, as soon as r1's failed step has ended: r2 still runs.
        if "r1" in controller.failures and not seen:
            seen.append((links.holds("r1"), [t.signals[:] for t in cloud.transport.tunnels],
                         cloud.ledger.get("r2").state))
        return bool(seen)

    controller = cloud.launched("r1", cloud.controller(
        models=links, sleep=finishes_once(cloud, "r2", r1_failed)), choice=MODEL)
    if not teardown_stops_it:
        # A teardown path that stops no link, as a held create's doesn't, leaves the
        # failed step's own stop to do it.
        controller.teardown.before = lambda record: None
    seed_running(cloud, "r2")
    fail_r1s_reads(cloud)
    with pytest.raises(RuntimeError, match="REPORT_FAILED"):
        controller.supervise()
    assert seen == [(False, [["terminate"]], "running")]
    cloud.assert_torn_down("r1", "controller_error")
    spend = read_spend(spend_path(cloud.root, "r1"))
    assert spend.final and cloud.game("r1").model_spend == totals(spend)
    cloud.assert_torn_down("r2", cloud.finished_reason)


@pytest.mark.parametrize("held", ["push_harness", "evidence"])
def test_a_call_that_returns_after_its_runs_deadline_is_followed_by_the_teardown_alone(
        tmp_path, job_kind, held):
    cloud = parallel(tmp_path, job_kind, max_run_hours=0.001)
    released = threading.Event()
    controller = cloud.controller(channel=None, sleep=between_ticks(
        cloud, lambda: cloud.clock() >= cloud.ledger.get("r1").deadline, released.set))
    if held == "evidence":
        stage = STAGE[job_kind]
        cloud.transport.statuses = [worker_status(stage=stage, beats=1), worker_status(
            "finished", stage, beats=2, evidence=cloud.transport.evidence)]
        cloud.launched("r1", controller)
    else:
        assert controller.launch("r1")["outcome"] == "launched"
    cloud.transport.holds[("r1", held)] = released
    controller.supervise()
    assert cloud.transport.held_out == []
    # The held call succeeded after the deadline, and nothing but the teardown followed it.
    assert calls_of(cloud, "r1")[-1] == held
    # Until its start, the game's limit is its worker's deadline; the controller names either.
    cloud.assert_torn_down("r1", "deadline")


def test_a_held_delete_stops_no_other_runs_teardown(tmp_path, job_kind):
    cloud = parallel(tmp_path, job_kind)
    released = threading.Event()
    controller = cloud.controller(sleep=between_ticks(
        cloud, lambda: cloud.ledger.get("r2").state == "torn_down", released.set))
    cloud.launched("r1", controller)
    seed_running(cloud, "r2")
    (droplet,) = cloud.ledger.get("r1").resource_ids()
    cloud.provider.holds[("delete_droplet", droplet)] = released
    cloud.channel.finish("r1")
    cloud.channel.finish("r2")
    controller.supervise()
    assert cloud.provider.held_out == []
    cloud.assert_torn_down("r1", cloud.finished_reason)
    cloud.assert_torn_down("r2", cloud.finished_reason)


def test_a_teardown_that_raises_in_one_run_leaves_the_other_runs_teardown_alone(tmp_path,
                                                                                job_kind):
    cloud = parallel(tmp_path, job_kind)
    controller = cloud.launched("r1", cloud.controller(sleep=finishes_once(
        cloud, "r2", lambda: cloud.ledger.get("r1").state == "tearing_down")))
    seed_running(cloud, "r2")
    sweep = controller.teardown.sweep

    def sweeping(record, give_up):
        if record.run_id == "r1":
            raise RuntimeError("SWEEP_FAILED")
        return sweep(record, give_up)

    controller.teardown.sweep = sweeping
    cloud.channel.finish("r1")
    with pytest.raises(RuntimeError, match="SWEEP_FAILED"):
        controller.supervise()
    # Its teardown began and was never verified, so it stays live for the reconciler.
    assert cloud.ledger.get("r1").state == "tearing_down"
    cloud.assert_torn_down("r2", cloud.finished_reason)


def test_a_shared_error_tears_down_every_run_it_can_and_raises_once_all_were_tried(tmp_path,
                                                                                  job_kind):
    cloud = parallel(tmp_path, job_kind)
    controller = cloud.launched("r1")
    seed_running(cloud, "r2")
    runs, tear_down, reads = cloud.ledger.runs, controller.resolver.tear_down, []

    def failing_once():
        reads.append(None)
        if len(reads) == 1:
            raise RuntimeError("LEDGER_READ_FAILED")
        return runs()

    def tearing(record, reason):
        if record.run_id == "r1":
            raise RuntimeError("TEARDOWN_FAILED")
        return tear_down(record, reason)

    cloud.ledger.runs, controller.resolver.tear_down = failing_once, tearing
    with pytest.raises(RuntimeError):
        controller.supervise()
    cloud.assert_torn_down("r2", "controller_error")
    # r1's teardown failed: it stays as it was, live, for the reconciler.
    assert cloud.ledger.get("r1").state == "running"


@pytest.mark.parametrize("held", ["push_harness", "status"], ids=["installing", "running"])
def test_a_shared_stop_fences_every_link_and_ends_each_idle_run_before_a_held_step_returns(
        tmp_path, held):
    cloud = parallel(tmp_path, "play", workers=2)
    links = ModelLinks(cloud.root, cloud.transport,
                       AccessSettings.model_validate(cloud.access_file()), environ=KEYED)
    # Each worker's heartbeat count grows with every read.
    cloud.transport.statuses = {run_id: [worker_status(beats=beats) for beats in range(1, 100)]
                                for run_id in ("r1", "r2")}
    released, holding, seen = threading.Event(), threading.Event(), []
    installing = held == "push_harness"
    # The loop's sleeps wait out the steps of these runs, so their states are current
    # there. r1's held step is never among them.
    armed, settled = [installing], ["r2"] if installing else ["r1", "r2"]
    if installing:
        cloud.transport.holds[("r1", held)] = released

    def noting(run_id, step):
        # Called before the call takes its hold, so r1's held call has begun.
        if (run_id, step) in cloud.transport.holds:
            holding.set()

    def failing(seconds):
        # The shared loop fails once r1's held call has begun and r2 runs, its link open.
        cloud.clock.advance(seconds)
        first, second = (cloud.ledger.get(run_id).state for run_id in ("r1", "r2"))
        if not armed[0]:
            if (first, second) == ("running", "running"):
                # Both links are open; r1's next status read is held.
                armed[0] = True
                settled.remove("r1")
                cloud.transport.holds[("r1", held)] = released
        elif second == "running" and holding.wait(HOLD_SECONDS):
            raise RuntimeError("LOOP_FAILED")

    save = cloud.ledger.save

    def saving(record):
        # Noted once r2's teardown is verified, and only then is r1's held call let go: r1's
        # state and last call, each tunnel's signals, whether each link still held has its
        # admission closed, and the holds that timed out.
        save(record)
        if record.run_id == "r2" and record.state == "torn_down" and not seen:
            seen.append((cloud.ledger.get("r1").state, calls_of(cloud, "r1")[-1],
                         sorted(tunnel.signals[:] for tunnel in cloud.transport.tunnels),
                         [link.proxy.book.closed for link in links.links.values()],
                         list(cloud.transport.held_out)))
            released.set()

    controller = cloud.controller(models=links, channel=None, settled=settled, sleep=failing)
    assert [result["outcome"] for result in controller.launch_batch(
        ["r1", "r2"], "play", MODEL)] == ["launched", "launched"]
    cloud.transport.on_call, cloud.ledger.save = noting, saving
    with pytest.raises(RuntimeError, match="LOOP_FAILED"):
        controller.supervise()
    # When r2's teardown was verified, r1's step still waited in its held call, and every
    # link that had opened, r1's own among them, had stopped taking requests.
    if installing:
        assert seen == [("provisioning", held, [["terminate"]], [], [])]
    else:
        assert seen == [("running", held, [["terminate"], ["terminate"]], [True], [])]
    assert cloud.transport.held_out == []
    cloud.assert_torn_down("r2", "controller_error")
    spend = read_spend(spend_path(cloud.root, "r2"))
    assert spend.final and cloud.game("r2").model_spend == totals(spend)
    if installing:
        # Once let go, r1's install found its link refused, and its worker never started.
        assert ("start" not in calls_of(cloud, "r1"), len(cloud.transport.tunnels)) == (True, 1)
        cloud.assert_torn_down("r1", "model_link_unavailable")
    else:
        cloud.assert_torn_down("r1", "controller_error")


def test_a_shared_stop_starts_each_runs_teardown_without_waiting_on_a_held_one(tmp_path):
    cloud = parallel(tmp_path, "play", workers=3)
    runs = ("r1", "r2", "r3")
    # Each worker's heartbeat count grows with every read.
    cloud.transport.statuses = {run_id: [worker_status(beats=beats) for beats in range(1, 100)]
                                for run_id in runs}
    deleting, stepping, holding, seen = (threading.Event(), threading.Event(),
                                         threading.Event(), [])
    # The loop's sleeps wait out the steps of these runs, so their states are current
    # there. r3's held step is never among them.
    stage, settled = [0], list(runs)

    def noting(run_id, step):
        # Called before the call takes its hold, so r3's held call has begun.
        if (run_id, step) in cloud.transport.holds:
            holding.set()

    def failing(seconds):
        # Once all three run, r3's next status read and r1's DELETE are held. The shared
        # loop then fails, once, with r1 and r2 idle and r3's held read begun.
        cloud.clock.advance(seconds)
        if stage[0] == 0 and all(cloud.ledger.get(run_id).state == "running"
                                 for run_id in runs):
            stage[0] = 1
            settled.remove("r3")
            cloud.transport.holds[("r3", "status")] = stepping
            (droplet,) = cloud.ledger.get("r1").resource_ids()
            cloud.provider.holds[("delete_droplet", droplet)] = deleting
        elif stage[0] == 1 and holding.wait(HOLD_SECONDS):
            stage[0] = 2
            raise RuntimeError("LOOP_FAILED")

    save = cloud.ledger.save

    def saving(record):
        # r2's verified teardown lets r3's held read go. Once r3's teardown is verified too,
        # r2's state, the runs whose DELETE was sent and the holds that timed out are
        # noted, and only then is r1's DELETE let go.
        save(record)
        if record.state != "torn_down":
            return
        if record.run_id == "r2":
            stepping.set()
        elif record.run_id == "r3" and not seen:
            deleted = set(cloud.provider.deleted())
            seen.append((cloud.ledger.get("r2").state,
                         [run_id for run_id in runs
                          if deleted & set(cloud.ledger.get(run_id).resource_ids())],
                         list(cloud.provider.held_out), list(cloud.transport.held_out)))
            deleting.set()

    controller = cloud.controller(channel=None, settled=settled, sleep=failing)
    assert [result["outcome"] for result in controller.launch_batch(list(runs))] == [
        "launched"] * 3
    cloud.transport.on_call, cloud.ledger.save = noting, saving
    with pytest.raises(RuntimeError, match="LOOP_FAILED"):
        controller.supervise()
    # While r1's teardown waited at its held DELETE, r2's was sent and verified beside it,
    # r3's step ended, and r3's teardown began and was verified too.
    assert seen == [("torn_down", ["r2", "r3"], [], [])]
    for run_id in runs:
        cloud.assert_torn_down(run_id, "controller_error")
    assert (cloud.provider.held_out, cloud.transport.held_out) == ([], [])


def refusing_threads(monkeypatch):
    """The controller's threads, which start as usual until a count goes in the first list
    returned. Then that many more start and every later start is refused, as when the
    process can start no more threads. Each start tried from then on is noted in the
    second list, by thread name, with whether it started."""
    left, tried = [], []

    class Thread(threading.Thread):
        def start(self):
            if left:
                tried.append((self.name, left[0] > 0))
                if not left[0]:
                    raise RuntimeError("can't start new thread")
                left[0] -= 1
            super().start()

    monkeypatch.setattr(cloud_controller, "threading", SimpleNamespace(Thread=Thread))
    return left, tried


def test_a_shared_stop_tears_down_on_the_loop_each_run_whose_thread_cant_start(
        tmp_path, monkeypatch):
    cloud = parallel(tmp_path, "play", workers=3)
    runs = ("r1", "r2", "r3")
    # Each worker's heartbeat count grows with every read.
    cloud.transport.statuses = {run_id: [worker_status(beats=beats) for beats in range(1, 100)]
                                for run_id in runs}
    left, tried = refusing_threads(monkeypatch)
    deleting, seen = threading.Event(), []

    def failing(seconds):
        # Once all three run, with no step in flight, one more thread may start, and the
        # shared loop fails.
        cloud.clock.advance(seconds)
        if all(cloud.ledger.get(run_id).state == "running" for run_id in runs):
            left.append(1)
            raise RuntimeError("LOOP_FAILED")

    controller = cloud.controller(channel=None, settled=list(runs), sleep=failing)
    assert [result["outcome"] for result in controller.launch_batch(list(runs))] == [
        "launched"] * 3
    (held,) = cloud.ledger.get("r1").resource_ids()
    cloud.provider.holds[("delete_droplet", held)] = deleting
    sweep, save = controller.teardown.sweep, cloud.ledger.save

    def sweeping(record, give_up):
        # r2's teardown, the first on the loop's own thread, notes the starts tried by then
        # and fails before its DELETE.
        if record.run_id == "r2":
            seen.append(list(tried))
            raise RuntimeError("SWEEP_FAILED")
        return sweep(record, give_up)

    def saving(record):
        # Once r3's teardown is verified, the runs whose DELETE was sent are noted, and only
        # then is r1's held DELETE let go.
        save(record)
        if record.run_id == "r3" and record.state == "torn_down" and not deleting.is_set():
            deleted = set(cloud.provider.deleted())
            seen.append([run_id for run_id in runs
                         if deleted & cloud.ledger.get(run_id).resource_ids()])
            deleting.set()

    controller.teardown.sweep, cloud.ledger.save = sweeping, saving
    with pytest.raises(RuntimeError, match="SWEEP_FAILED"):
        controller.supervise()
    # r1's teardown took the one thread left, and its DELETE was held. r2's and r3's starts
    # were both refused before either teardown ran on the loop, which waited on r1's for
    # neither, and r3's DELETE was sent although r2's teardown failed first.
    starts = [("abandon_run-r1", True), ("abandon_run-r2", False), ("abandon_run-r3", False)]
    assert (seen, tried, cloud.provider.held_out) == ([starts, ["r3"]], starts, [])
    cloud.assert_torn_down("r1", "controller_error")
    cloud.assert_torn_down("r3", "controller_error")
    # r2's teardown began and was never verified: it stays live, its Droplet listed and
    # still there, for the reconciler.
    record = cloud.ledger.get("r2")
    (droplet,) = record.resource_ids()
    assert (record.state, cloud.owned_ids("r2")) == ("tearing_down", [droplet])


def test_a_step_started_before_a_start_that_fails_is_waited_on_by_the_shared_stop(
        tmp_path, monkeypatch):
    cloud = parallel(tmp_path, "play", workers=2)
    runs = ("r1", "r2")
    # Each worker's heartbeat count grows with every read.
    cloud.transport.statuses = {run_id: [worker_status(beats=beats) for beats in range(1, 100)]
                                for run_id in runs}
    left, tried = refusing_threads(monkeypatch)
    stepping, seen, settled = threading.Event(), [], list(runs)

    def arming(seconds):
        # Once both run, with no step in flight or left to take in, r1's next status read
        # is held and one more thread may start: r1's next step takes it, and r2's is
        # refused.
        cloud.clock.advance(seconds)
        if not left and not controller.steps and all(
                cloud.ledger.get(run_id).state == "running" for run_id in runs):
            settled.remove("r1")
            cloud.transport.holds[("r1", "status")] = stepping
            left.append(1)

    save = cloud.ledger.save

    def saving(record):
        # Once r2's teardown is verified, r1's state and the holds that timed out are noted,
        # and only then is r1's held read let go.
        save(record)
        if record.run_id == "r2" and record.state == "torn_down" and not seen:
            seen.append((cloud.ledger.get("r1").state, list(cloud.transport.held_out)))
            stepping.set()

    controller = cloud.controller(channel=None, settled=settled, sleep=arming)
    assert [result["outcome"] for result in controller.launch_batch(list(runs))] == [
        "launched"] * 2
    cloud.ledger.save = saving
    with pytest.raises(RuntimeError, match="can't start new thread"):
        controller.supervise()
    # r1's step took the one thread left, and every later start was refused. So r2's
    # teardown ran on the loop while r1's step still waited, and r1's only once it returned.
    assert tried == [("step-r1", True), ("step-r2", False), ("abandon_run-r2", False),
                     ("abandon_run-r1", False)]
    assert seen == [("running", [])]
    for run_id in runs:
        cloud.assert_torn_down(run_id, "controller_error")
    assert cloud.transport.held_out == []


def test_a_single_launch_records_no_batch_and_reads_as_a_batch_of_its_own(cloud):
    assert cloud.controller().launch("r1")["outcome"] == "launched"
    assert "batch_id" not in json.loads((cloud.root / "runs" / "r1.json").read_text())
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    assert [run.get("batch_id") for run in report["runs"]] == ["r1"]


def test_the_reconciler_leaves_a_run_alone_while_a_step_holds_its_lock(cloud):
    cloud.launched("r1")
    cloud.clock.advance(cloud.settings.max_run_hours * 3600)
    path = cloud.root / "locks" / "r1.lock"
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cloud.reconcile()
        assert cloud.ledger.get("r1").state == "running"
    cloud.reconcile()
    cloud.assert_torn_down("r1", "worker_deadline")


def wired(cloud, monkeypatch, sleep=None, settled=()):
    """`bh cloud launch` over the cloud's fakes and clock, its loop's sleeps waiting out the
    steps of the `settled` runs. Its access settings, and the model links the launch's
    process holds."""
    access = AccessSettings.model_validate(cloud.access_file())
    links = ModelLinks(cloud.root, cloud.transport, access, environ=KEYED)
    checkout = cloud.wiring()["checkout"]
    monkeypatch.setattr(cloud_cli, "load_access", lambda path: access)
    monkeypatch.setattr(cloud_cli, "OpenSsh", lambda: cloud.transport)
    monkeypatch.setattr(cloud_cli, "ModelLinks", lambda *arguments: links)
    monkeypatch.setattr(cloud_cli, "Controller", lambda *arguments, **wiring: KindController(
        *arguments, **wiring, kind=cloud.kind, clock=cloud.clock,
        sleep=sleep or cloud.clock.advance, checkout=checkout, settled=settled))
    return access, links


def launch(cloud, *arguments):
    """Run `bh cloud launch` with `arguments`, which its parser must take."""
    try:
        args = build_parser().parse_args(["cloud", "launch", *arguments])
    except SystemExit as refused:
        args = refused.code
    assert isinstance(args, argparse.Namespace)
    return cloud_cli.launch_command(args, cloud.ledger, cloud.settings, cloud.provider)


def test_a_later_create_left_unresolved_waits_for_its_own_step_and_stops_the_creates(
        tmp_path, monkeypatch, capsys):
    # A short boot timeout, which a look for r2's Droplet before supervision would spend.
    # r1's steps are settled, so a slow install doesn't spend it either.
    cloud = parallel(tmp_path, "play", workers=3,
                     boot_timeout_seconds=KEYGEN_SECONDS + REQUEST_SECONDS + 10)
    released = threading.Event()
    wired(cloud, monkeypatch, settled=["r1"], sleep=between_ticks(
        cloud, lambda: cloud.ledger.get("r1").state == "torn_down", released.set))
    cloud.transport.statuses = {"r1": [worker_status("finished", beats=1)]}
    provider = cloud.provider.provider
    create, listing, slow = provider.create_droplet, provider.list_droplets, [run_tag("r2")]

    def create_droplet(spec, **options):
        # r2's answer is lost: its create may have made a Droplet.
        provider.fail_create, provider.fail_create_code = spec.name == "bh-r2", "HTTP_503"
        return create(spec, **options)

    def list_droplets(tag):
        # The first look for r2's Droplet takes as long as the boot timeout.
        if tag in slow:
            slow.remove(tag)
            cloud.clock.advance(cloud.settings.boot_timeout_seconds)
        return listing(tag)

    provider.create_droplet, provider.list_droplets = create_droplet, list_droplets
    cloud.provider.holds[("list_droplets", run_tag("r2"))] = released
    assert launch(cloud, "r1", "r2", "r3") == 1
    first, second, third = launch_lines(capsys.readouterr().out)
    assert (first["outcome"], second["outcome"]) == ("launched", "create_unresolved")
    assert third == {"outcome": "refused", "run_id": "r3", "reasons": ["CREATE_UNRESOLVED"]}
    # The look for r2's Droplet waited on r2's own step until r1 was done, so r1 met its boot
    # deadline and finished.
    assert (cloud.provider.held_out, cloud.provider.holds, slow) == ([], {}, [])
    cloud.assert_torn_down("r1", cloud.finished_reason)
    record = cloud.ledger.get("r2")
    assert (record.state, record.resources, record.reserved_usd) == (
        "create_unresolved", [], cloud.settings.worst_case_usd)
    assert [call[1] for call in cloud.creates()] == ["bh-r1", "bh-r2"]


@pytest.mark.parametrize(("settings", "second"), [
    # A host key, one create request and a poll could take r1 past its boot deadline...
    ({"boot_timeout_seconds": KEYGEN_SECONDS + REQUEST_SECONDS + 1}, "refused"),
    ({"boot_timeout_seconds": KEYGEN_SECONDS + REQUEST_SECONDS + 2}, "launched"),
    # ...or its run deadline.
    ({"max_run_hours": (KEYGEN_SECONDS + REQUEST_SECONDS + 1) / 3600}, "refused"),
], ids=["boot", "boot-with-room", "run"])
def test_a_later_create_waits_for_no_run_past_its_deadline(tmp_path, monkeypatch, capsys,
                                                           settings, second):
    cloud = parallel(tmp_path, "play", workers=2, poll_seconds=1, **settings)
    wired(cloud, monkeypatch)
    cloud.transport.statuses = {run_id: [worker_status("finished", beats=1)]
                                for run_id in ("r1", "r2")}
    code = launch(cloud, "r1", "r2")
    lines = launch_lines(capsys.readouterr().out)
    assert [line["outcome"] for line in lines] == ["launched", second]
    created = [call[1] for call in cloud.creates()]
    if second == "refused":
        assert (code, lines[1]["reasons"], created) == (1, ["DEADLINE_TOO_NEAR"], ["bh-r1"])
    else:
        assert (code, created) == (0, ["bh-r1", "bh-r2"])


def test_a_later_create_that_blocks_is_cut_off_at_one_requests_time_and_held_for_its_step(
        tmp_path):
    # r1's boot timeout has room for a later run's host key, its create's time and a poll,
    # and little more.
    cloud = parallel(tmp_path, "play", workers=3, poll_seconds=1,
                     boot_timeout_seconds=KEYGEN_SECONDS + REQUEST_SECONDS + 10)
    provider = cloud.provider.provider
    create = provider.create_droplet

    def create_droplet(spec, **options):
        # r2's create would block for ten times that, far past r1's boot timeout.
        provider.create_seconds = 10 * REQUEST_SECONDS if spec.name == "bh-r2" else 0
        return create(spec, **options)

    provider.create_droplet = create_droplet
    controller, began = cloud.controller(), cloud.clock()
    results = controller.launch_batch(["r1", "r2", "r3"])
    assert [result["outcome"] for result in results] == [
        "launched", "create_unresolved", "refused"]
    assert results[2]["reasons"] == ["CREATE_UNRESOLVED"]
    # r2's create was cut off at one request's time, and nothing has looked for its Droplet.
    assert cloud.clock() - began == timedelta(seconds=REQUEST_SECONDS)
    assert cloud.provider.calls[-1][:2] == ("create", "bh-r2")
    cloud.channel.finish("r1")
    controller.supervise()
    # So r1's first step came before its boot deadline, and r1 ran to its end.
    cloud.assert_torn_down("r1", cloud.finished_reason)
    record = cloud.ledger.get("r2")
    assert (record.state, record.resources, record.reserved_usd) == (
        "create_unresolved", [], cloud.settings.worst_case_usd)
    assert [call[1] for call in cloud.creates()] == ["bh-r1", "bh-r2"]


def test_a_launch_is_refused_whole_while_a_recovered_run_near_its_deadline_is_supervised(
        tmp_path, monkeypatch, capsys):
    # Room for the recovered run and the whole batch, so no slot refuses it.
    cloud = parallel(tmp_path, "play", workers=3, poll_seconds=1)
    # A dead controller's worker, still running ten seconds before its deadline.
    seed_running(cloud, "r0", deadline=cloud.clock() + timedelta(seconds=10))
    # Were the batch launched, its workers would finish at once. A create would take a minute.
    cloud.transport.statuses = {"r0": [worker_status(beats=beats) for beats in range(1, 100)],
                                "r1": [worker_status("finished", beats=1)],
                                "r2": [worker_status("finished", beats=1)]}
    cloud.provider.provider.create_seconds = 60
    # r0's steps are settled, so its deadline is judged to the poll however slowly one runs.
    wired(cloud, monkeypatch, settled=["r0"])
    assert launch(cloud, "r1", "r2") == 1
    assert launch_lines(capsys.readouterr().out) == [
        {"outcome": "refused", "run_id": run_id, "reasons": ["RECOVERED_RUN_LIVE"]}
        for run_id in ("r1", "r2")]
    # Nothing was recorded or created, and the recovered run was supervised to its deadline.
    assert (cloud.creates(), cloud.ledger.get("r1"), cloud.ledger.get("r2")) == ([], None, None)
    record = cloud.assert_torn_down("r0", "deadline")
    late = record.teardown_started_at - record.deadline
    assert timedelta(0) <= late <= timedelta(seconds=cloud.settings.poll_seconds)


def test_a_later_host_key_that_could_overtake_a_short_deadline_is_never_begun(tmp_path):
    # r1's boot timeout is shorter than a host key's own time limit.
    cloud = parallel(tmp_path, "play", workers=2, poll_seconds=1, boot_timeout_seconds=20)
    keygen, keys = cloud.transport.keygen, []

    def slow_keygen(argv):
        # Every host key after the first takes its whole time limit.
        keys.append(argv)
        if len(keys) > 1:
            cloud.clock.advance(KEYGEN_SECONDS)
        return keygen(argv)

    cloud.transport.keygen = slow_keygen
    controller = cloud.controller()
    results = controller.launch_batch(["r1", "r2"])
    assert results[1] == {"outcome": "refused", "run_id": "r2",
                          "reasons": ["DEADLINE_TOO_NEAR"]}
    # r2's key was never made or pinned, and nothing of it recorded.
    assert (len(keys), known_hosts_path(cloud.root, "r2").exists(), cloud.ledger.get("r2")) == (
        1, False, None)
    cloud.channel.finish("r1")
    controller.supervise()
    # So r1's first step came before its boot deadline, and r1 ran to its end.
    cloud.assert_torn_down("r1", cloud.finished_reason)


def assert_closed_unsent(cloud, run_id):
    """The run's create made nothing, so its run ended at once, settled at no cost, without
    an unresolved hold, and nothing looked for a Droplet of its."""
    record = cloud.ledger.get(run_id)
    assert (record.state, record.teardown_reason, record.settled_usd, record.resources) == (
        "torn_down", "create_not_sent", 0.0, [])
    assert [entry.state for entry in record.history] == ["provisioning", "torn_down"]
    assert not [call for call in cloud.provider.calls
                if call[0] in ("list", "name") and call[1] in (run_tag(run_id), f"bh-{run_id}")]
    assert "actions" not in [call[0] for call in cloud.provider.calls]


def test_a_record_write_that_stalls_past_a_deadline_sends_no_create_and_the_run_steps_next(
        tmp_path):
    # r1's boot timeout has room for a later run's host key, its create's time and a poll.
    cloud = parallel(tmp_path, "play", workers=3, poll_seconds=1,
                     boot_timeout_seconds=KEYGEN_SECONDS + REQUEST_SECONDS + 6)
    save, slow = cloud.ledger.save, ["r2"]

    def saving(record):
        # r2's record write stalls for all of r1's boot timeout. Local work has no bound, so
        # nothing cuts it short.
        if record.run_id in slow:
            slow.remove(record.run_id)
            cloud.clock.advance(cloud.settings.boot_timeout_seconds)
        return save(record)

    cloud.ledger.save = saving
    controller = cloud.controller()
    results = controller.launch_batch(["r1", "r2", "r3"])
    assert results[1:] == [
        {"outcome": "refused", "run_id": "r2", "state": "torn_down", "batch_id": "r1",
         "reasons": ["DEADLINE_TOO_NEAR"]},
        {"outcome": "refused", "run_id": "r3", "reasons": ["DEADLINE_TOO_NEAR"]}]
    # r2's create was never sent: the batch's last provider call was r1's create. r1's boot
    # deadline passed during the stall.
    calls, ended = len(cloud.provider.calls), cloud.clock()
    assert cloud.provider.calls[-1][:2] == ("create", "bh-r1")
    assert ended >= boot_deadline(cloud.ledger.get("r1"), cloud.settings)
    controller.supervise()
    # r1's first step came next, at once, and ended it as it ends any run past its boot
    # deadline. Its teardown made the first provider call after r1's create.
    record = cloud.assert_torn_down("r1", "boot_failed")
    assert (record.teardown_started_at, cloud.provider.calls[calls][:2]) == (
        ended, ("list", run_tag("r1")))
    assert_closed_unsent(cloud, "r2")
    assert [call[1] for call in cloud.creates()] == ["bh-r1"]
    # r2 holds no slot, reservation or alert.
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    assert (report["workers"]["live"], report["alerts"], report["launches"]) == (
        0, [], "ALLOWED")


@pytest.mark.parametrize("model", [False, True], ids=["heuristic", "model"])
def test_a_later_create_whose_every_attempt_was_turned_away_ends_its_run_unsent(tmp_path,
                                                                                 model):
    cloud = parallel(tmp_path, "play", workers=3, poll_seconds=1)
    links = ModelLinks(cloud.root, cloud.transport,
                       AccessSettings.model_validate(cloud.access_file()), environ=KEYED)
    provider = cloud.provider.provider
    create = provider.create_droplet

    def create_droplet(spec, **options):
        # The API answers each of r2's attempts 429, before acting, until its create's time
        # is gone; the fake then finds none left for another attempt.
        if spec.name == "bh-r2":
            cloud.clock.advance(REQUEST_SECONDS)
        return create(spec, **options)

    provider.create_droplet = create_droplet
    controller, began = cloud.controller(models=links), cloud.clock()
    # A model batch's cap has room for all three runs.
    choice = EpisodeChoice("luna6", LUNA, True, 1.0, 3.0) if model else None
    results = controller.launch_batch(["r1", "r2", "r3"], "play", choice)
    assert results[1:] == [
        {"outcome": "refused", "run_id": "r2", "state": "torn_down", "batch_id": "r1",
         "reasons": ["NO_TIME_LEFT"]},
        {"outcome": "refused", "run_id": "r3", "reasons": ["NO_TIME_LEFT"]}]
    assert cloud.clock() - began == timedelta(seconds=REQUEST_SECONDS)
    # A model run's key and token went with its run, and r1 still holds its own.
    assert (links.holds("r1"), links.holds("r2")) == (model, False)
    cloud.channel.finish("r1")
    controller.supervise()
    cloud.assert_torn_down("r1", cloud.finished_reason)
    assert_closed_unsent(cloud, "r2")
    assert [call[1] for call in cloud.creates()] == ["bh-r1", "bh-r2"]


def test_an_error_that_escapes_the_creates_tears_down_each_run_created_and_is_raised(
        tmp_path):
    cloud = parallel(tmp_path, "play", workers=3)
    save, provider, free = cloud.ledger.save, cloud.provider.provider, []
    delete = provider.delete_droplet

    def saving(record):
        # r2's first durable write fails once r1 is created.
        if record.run_id == "r2":
            raise OSError("NO_SPACE")
        return save(record)

    def deleting(droplet_id):
        free.append(ledger_free(cloud))
        return delete(droplet_id)

    cloud.ledger.save, provider.delete_droplet = saving, deleting
    with pytest.raises(OSError, match="NO_SPACE"):
        cloud.controller().launch_batch(["r1", "r2", "r3"])
    # r1 was torn down once the ledger lock was let go, and no other create was sent.
    cloud.assert_torn_down("r1", "controller_error")
    assert free == [True]
    assert (cloud.ledger.get("r2"), cloud.ledger.get("r3")) == (None, None)
    assert [call[1] for call in cloud.creates()] == ["bh-r1"]


def crashed_and_restarted(tmp_path, monkeypatch, capsys, crash):
    """Launch r1 and r2 as model runs until `crash`, which it sets up, kills the process in
    r2's create; then restart. r1's line alone was printed, and the restart tears r1 down
    and opens no model link: the dead process's key, tokens and links went with it. The
    cloud, and the status read before the restart."""
    cloud = Cloud(tmp_path / "cloud",
                  settings=cloud_settings().model_copy(update={"max_concurrent_workers": 2}))
    access, links = wired(cloud, monkeypatch)
    crash(cloud)
    with pytest.raises(SimulatedCrash):
        launch(cloud, "r1", "r2", "--agent", "luna6", "--config", LUNA, "--allow-paid",
               "--max-episode-cost-usd", "1", "--max-batch-cost-usd", "2")
    assert launch_lines(capsys.readouterr().out) == [
        {"batch_id": "r1", "outcome": "launched", "run_id": "r1", "state": "provisioning"}]
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    links.close_all()
    fresh = ModelLinks(cloud.root, cloud.transport, access, environ=KEYED)
    cloud.restarted(models=fresh).recover()
    cloud.assert_torn_down("r1", "restart_while_provisioning")
    assert (fresh.prepared, fresh.links, cloud.transport.tunnels) == ({}, {}, [])
    return cloud, report


def test_a_crash_before_the_second_runs_record_leaves_it_never_created(tmp_path, monkeypatch,
                                                                       capsys):
    def before_its_record(cloud):
        save = cloud.ledger.save

        def saving(record):
            # The process dies just before r2's first durable write.
            if record.run_id == "r2":
                raise SimulatedCrash("before_record")
            return save(record)

        cloud.ledger.save = saving

    cloud, report = crashed_and_restarted(tmp_path, monkeypatch, capsys, before_its_record)
    assert report["workers"] == {"live": 1, "max": 2}
    assert [(run["run_id"], run["batch_id"], run["model"]["cap_usd"])
            for run in report["runs"]] == [("r1", "r1", 1.0)]
    # A create is sent only once its run is recorded, so r2's never was.
    assert cloud.ledger.get("r2") is None
    assert [call[1] for call in cloud.creates()] == ["bh-r1"]


def test_a_crash_once_the_second_create_may_have_succeeded_holds_it_and_never_sends_it_again(
        tmp_path, monkeypatch, capsys):
    def after_its_create(cloud):
        create = cloud.provider.create_droplet

        def create_droplet(spec, **options):
            # r2's Droplet is made, and listed nowhere yet; the process dies before the
            # answer is read.
            if spec.name == "bh-r2":
                cloud.provider.crash_at.add("after_create")
                cloud.provider.listing_lag, cloud.provider.pending_creates = 10**9, True
            return create(spec, **options)

        cloud.provider.create_droplet = create_droplet

    cloud, report = crashed_and_restarted(tmp_path, monkeypatch, capsys, after_its_create)
    assert report["workers"] == {"live": 2, "max": 2}
    assert [(run["run_id"], run["batch_id"], run["model"]["cap_usd"])
            for run in report["runs"]] == [("r1", "r1", 1.0), ("r2", "r1", 1.0)]
    # The restart holds r2 with its reservation, and its Droplet stands until it is seen.
    record = cloud.ledger.get("r2")
    assert (record.state, record.resources, record.reserved_usd) == (
        "create_unresolved", [], cloud.settings.worst_case_usd)
    assert len(cloud.owned_ids("r2")) == 1
    assert [call[1] for call in cloud.creates()] == ["bh-r1", "bh-r2"]


def test_two_runs_spend_books_settle_apart_and_one_sealed_only_in_memory_never_reads_final(
        tmp_path):
    root = tmp_path / "cloud"
    for run_id in ("r1", "r2"):
        Controller(Ledger(root), None, cloud_settings()).persist_new(run_id,
                                                                     model_run=MODEL_RUN)
    first, second = (SpendBook(spend_path(root, run_id), run_id, MODEL_RUN.model, 1_000_000)
                     for run_id in ("r1", "r2"))
    write = first._write

    def unsynced():
        # r1's final snapshot can't be written: its seal is held only in memory.
        if first.spend.final:
            raise OSError("NO_SPACE")
        write()

    first._write = unsynced
    together = threading.Barrier(2)

    def settle(book, attempt, measured):
        book.admit(attempt, 400_000)
        book.dispatched(attempt)
        if measured is None:
            # No usage came back, so the attempt keeps its whole reservation.
            book.expose(attempt)
        else:
            book.measure(attempt, measured)
        together.wait(HOLD_SECONDS)
        try:
            book.finalize()
        except OSError:
            pass

    threads = [threading.Thread(target=settle, args=(first, "a" * 32, None)),
               threading.Thread(target=settle, args=(second, "b" * 32, 250_000))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert first.spend.final
    kept = [read_spend(spend_path(root, run_id)) for run_id in ("r1", "r2")]
    assert [(list(spend.attempts), spend.final) for spend in kept] == [
        (["a" * 32], False), (["b" * 32], True)]
    assert [(totals(spend).measured_usd, totals(spend).exposure_usd) for spend in kept] == [
        (0.0, 0.4), (0.25, 0.0)]
    report = status_report(Ledger(root), cloud_settings(), utc_now())
    assert [run["model"]["spend"]["final"] for run in report["runs"]] == [False, True]

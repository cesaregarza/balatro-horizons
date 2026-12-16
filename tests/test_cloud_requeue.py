"""A live run requeues a game that failed in play, once its worker is retired. Synthetic seeds
and provider traffic only."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from test_cloud_pool import deployment
from test_cloud_redo import attempts, fail, finish, run

from balatro_horizons.cloud import pool


@pytest.fixture
def live(monkeypatch, capsys):
    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        yield launch


def settings_with(launch, **fields):
    text = launch.settings_path.read_text()
    launch.settings_path.write_text(text + "".join(f"{k}: {v}\n" for k, v in fields.items()))


def failing_in_play(launch, monkeypatch, fails, *, first_move=False, archive=True, replay_at=None):
    """Each attempt whose claim index, counted across every run, is in `fails` fails in play
    after seven moves, once its worker is running."""
    from balatro_horizons.cloud.pool import Queue

    claims, failing = [], {}
    assign = Queue.assign

    def counted(self, worker):
        game = assign(self, worker)
        if game is not None:
            if len(claims) in fails:
                failing[game.game_id] = len(claims)
            claims.append(game.game_id)
        return game

    original = launch.transport.run

    def terminal(argv, **options):
        reply = original(argv, **options)
        for name in failing:
            if f"/games/{name}/status.json" not in argv[-1]:
                continue
            status = json.loads(reply.stdout)
            worker = launch.ledger.get(launch.ledger.get_game(name).worker_id)
            if worker.state == "provisioning":
                status.update(state="running", actions=0)
                del status["evidence_archive"]
            elif first_move:
                status.update(state="failed", actions=0, boundary="crossed")
            elif replay_at is not None and failing[name] > 0:
                status.update(state="failed", actions=replay_at)
                status.pop("boundary", None)
            else:
                status.update(state="failed", actions=7)
                if not archive:
                    del status["evidence_archive"]
            reply.stdout = json.dumps(status).encode()
        return reply

    monkeypatch.setattr(Queue, "assign", counted)
    monkeypatch.setattr(launch.transport, "run", terminal)


def played(launch, monkeypatch, fails, spends=(300_000, 200_000, 100_000, 50_000, 40_000)):
    """A signed one-agent, one-worker run in which each attempt whose claim index is in
    `fails` fails in play after seven moves, once its worker is running."""
    failing_in_play(launch, monkeypatch, fails)
    _, result = run(launch, "a", "2", spends=list(spends))
    assert result["outcome"] == "launched", result
    physical, = pool.pools(launch.ledger)
    return physical


def retries(physical):
    return [(e.game, e.reason) for e in physical.history if e.action == "retry"]


def scores(launch):
    from balatro_horizons.cloud.scores import benchmark_scores

    score, = benchmark_scores(launch.data)
    return score["rows"][0], [p["games"][0] for p in score["positions"]]


def test_a_failure_in_play_queues_a_redo_that_a_new_worker_plays(live, monkeypatch):
    physical = played(live, monkeypatch, {0})
    ledger = live.ledger
    original, redo = physical.order[0], physical.order[-1]
    # One redo at the back of the queue, recorded as a retry of position 1.
    assert len(physical.order) == 4 and retries(physical) == [(redo, "1")]
    # The retired worker never takes it: the run starts a second worker under its own name.
    assert physical.workers == pool.worker_ids(physical.key, 2)
    assert ledger.get_game(original).worker_id == physical.workers[0]
    assert ledger.get_game(redo).worker_id == physical.workers[1]
    assert all(ledger.get_game(name).ended for name in physical.order)
    assert all(not w.live for w in ledger.runs())

    # The import confirms an infrastructure failure, so the redo fills the position.
    fail(ledger, original, 7)
    finish(ledger, redo, "WIN", 40)
    row, games = scores(live)
    assert row["planned"] == 3 and [g["result"] for g in games][0] == "win"
    assert [g["actions"] for g in games][0] == 40
    previous = attempts(live, 1)
    assert [(a["outcome"], a["actions"]) for a in previous] == [("INFRASTRUCTURE_FAILURE", 7)]


def test_worker_without_an_archive_hands_off_only_to_its_own_position(live, monkeypatch):
    from balatro_horizons.cloud.model_run import ModelLinks

    original = ModelLinks.start_link
    assigned = {}

    def capture(self, worker, game, private_seed):
        result = original(self, worker, game, private_seed)
        assigned[game.game_id] = self.links[game.game_id].proxy.progress
        return result

    monkeypatch.setattr(ModelLinks, "start_link", capture)
    failing_in_play(live, monkeypatch, {0}, archive=False)
    run(live, "a", "2", spends=[100_000])
    physical, = pool.pools(live.ledger)
    first, second, third, redo = physical.order
    failure = live.ledger.get_game(first)
    machine = live.ledger.get(failure.worker_id)
    assert failure.model_spend.final and not failure.import_pending and not failure.seeded_summary
    event, = [event for event in physical.history if event.action == "retry"]
    assert event.at >= machine.verified_at and event.game == redo
    assert assigned[first] is not assigned[redo]
    assert assigned[first].position is assigned[redo].position
    assert len({assigned[name].position for name in [first, second, third]}) == 3
    finish(live.ledger, redo, "WIN", 54)
    assert scores(live)[1][0]["result"] == "win"


def refuse_first_replay(monkeypatch, fault):
    """The fourth claim is the first position's retry, followed by its fresh attempt."""
    from balatro_horizons.cloud.model_run import ModelLinks

    original = ModelLinks.start_link
    opened = []
    contract, state = "a" * 64, "b" * 64

    def inject(self, worker, game, private_seed):
        result = original(self, worker, game, private_seed)
        proxy = self.links[game.game_id].proxy
        session = proxy.progress
        if session in opened:
            return result
        opened.append(session)
        if len(opened) == 1:
            session.begin({"contract": contract})
            for _ in range(2):
                session.position.append({"state": state, "contract": contract})
        if len(opened) == 4:
            assert session.position is opened[0].position
            with pytest.raises(ValueError, match="PROGRESS_MISMATCH"):
                session.exchange({"contract": "c" * 64 if fault == "contract" else contract}, proxy.book)
                session.exchange({"state": state, "decision": 0}, proxy.book)
                session.exchange({"state": "d" * 64, "decision": 1}, proxy.book)
        if len(opened) == 5:
            assert opened[0].position.stream.closed
            assert session.position is not opened[0].position
            assert session.begin({"contract": contract})["steps"] == 0
            assert session.observe({"state": state, "decision": 0}) == {"move": None}
        return result

    monkeypatch.setattr(ModelLinks, "start_link", inject)
    return opened


@pytest.mark.parametrize(("fault", "limit"), [("contract", 2), ("state", 2), ("contract", 1)])
def test_failed_replay_fences_the_prefix_and_keeps_the_position_retryable(
        live, monkeypatch, fault, limit):
    from test_cloud_redo import redo

    from balatro_horizons.cloud.continuation import failed_attempt

    settings_with(live, max_dnf_redos_per_position=limit)
    opened = refuse_first_replay(monkeypatch, fault)
    at = int(fault == "state")
    failing_in_play(live, monkeypatch, {0, 3}, replay_at=at)
    run(live, "a", "2", spends=[100_000])
    ledger = live.ledger
    physical, = pool.pools(ledger)
    first, _, _, refused, *fresh = physical.order
    assert len(opened) == 3 + limit and not stops(physical)
    assert retries(physical) == [(name, "1") for name in [refused, *fresh]]
    fail(ledger, first, 7)
    fail(ledger, refused, at)
    failed = ledger.get_game(refused)
    assert failed.replay_failed and not failed.replayed and failed_attempt(failed)
    assert failed.model_spend.paid_calls == 0
    if limit == 1:
        check = redo(live, physical.history[0].at.isoformat(), [1], check=True)
        assert check["outcome"] == "eligible"
    else:
        finish(ledger, fresh[0], "GAME_LOSS", 38)
        assert scores(live)[1][0]["actions"] == 38
        assert len(attempts(live, 1)) == 2


def test_loss_at_the_first_paid_move_can_be_replaced_without_a_commit(live, monkeypatch):
    from balatro_horizons.cloud.continuation import failed_attempt, recorded

    failing_in_play(live, monkeypatch, {0}, first_move=True)
    run(live, "a", "2", spends=[300_000])
    physical, = pool.pools(live.ledger)
    original, redo = physical.order[0], physical.order[-1]
    assert retries(physical) == [(redo, "1")]
    fail(live.ledger, original, 0)
    failed = live.ledger.get_game(original)
    assert failed_attempt(failed) and not recorded(failed)
    assert not failed_attempt(failed.model_copy(update={"worker_status": None}))
    free = failed.model_spend.model_copy(update={"paid_calls": 0})
    assert not failed_attempt(failed.model_copy(update={"model_spend": free}))
    finish(live.ledger, redo, "GAME_LOSS", 31)
    row, games = scores(live)
    assert row["planned"] == 3 and games[0]["actions"] == 31


def test_a_valid_original_stands_and_the_redo_is_an_unscored_extra(live, monkeypatch):
    physical = played(live, monkeypatch, {0})
    ledger = live.ledger
    original, redo = physical.order[0], physical.order[-1]
    # The import shows the game was lost, not failed: the original stands.
    finish(ledger, original, "GAME_LOSS", 7)
    finish(ledger, redo, "WIN", 40)
    row, games = scores(live)
    assert row["planned"] == 3 and row["wins"] == 0
    assert (games[0]["result"], games[0]["actions"]) == ("game_loss", 7)
    # Cloud Workers still lists the redo, with its own outcome.
    assert [(a["outcome"], a["actions"]) for a in attempts(live, 1)] == [("WIN", 40)]


def test_a_redo_that_fails_is_requeued_up_to_the_bound(live, monkeypatch):
    settings_with(live, max_dnf_redos_per_position=1)
    physical = played(live, monkeypatch, {0, 3})
    # The first redo failed too; a bound of one queues no second.
    assert len(physical.order) == 4 and [r for _, r in retries(physical)] == ["1"]


def test_the_default_bound_redoes_a_position_twice(live, monkeypatch):
    physical = played(live, monkeypatch, {0, 3, 4})
    assert len(physical.order) == 5 and [r for _, r in retries(physical)] == ["1", "1"]


def test_zero_turns_requeue_off(live, monkeypatch):
    settings_with(live, max_dnf_redos_per_position=0)
    physical = played(live, monkeypatch, {0})
    assert len(physical.order) == 3 and not retries(physical)
    # The failed worker still retires, and its replacement plays the positions left.
    assert physical.workers == pool.worker_ids(physical.key, 2)
    assert [live.ledger.get_game(n).worker_id for n in physical.order] == [
        physical.workers[0], physical.workers[1], physical.workers[1]]


def test_cloud_workers_lists_a_redo_still_playing(live, monkeypatch):
    from balatro_horizons.cloud.status import attempt

    physical = played(live, monkeypatch, {0})
    redo = live.ledger.get_game(physical.order[-1])
    playing = redo.model_copy(update={"state": "playing", "result": None, "model_spend": None,
                                      "seeded_summary": None, "actions_seen": 12})
    shown = attempt(playing, 2, "extra", {redo.worker_id: 2})
    assert shown == {"attempt": 2, "role": "extra", "worker": 2, "state": "playing", "outcome": None, "ending": None,
                     "actions": 12, "paid_calls": 0, "model_usd": 0.0, "exposure_usd": 0.0}


def test_a_redo_no_worker_can_take_stops_the_run_and_the_operator_can_still_redo(live, monkeypatch):
    from test_cloud_redo import redo as operator_redo
    from test_cloud_redo import redone

    from balatro_horizons.cloud import gate

    with monkeypatch.context() as refusing:
        refusing.setattr(gate, "launch_refusals", lambda *_args, **_kw: ["CONCURRENCY_LIMIT"])
        physical = played(live, monkeypatch, {0})
    ledger = live.ledger
    original, queued = physical.order[0], physical.order[-1]
    assert physical.state == "stopped" and len(physical.workers) == 1
    assert [e.reason for e in physical.history if e.action == "stop"] == ["REPLACEMENT_WORKER_REFUSED"]
    assert ledger.get_game(queued) is None
    # The position shows its failed original; the redo that never started is void, kept on
    # record as never started.
    fail(ledger, original, 7)
    assert [(a["attempt"], a["ending"]) for a in attempts(live, 1)] == [(2, "never_started")]
    _, games = scores(live)
    assert games[0]["result"] == "not_scored"
    result = operator_redo(live, physical.history[0].at.isoformat(), [1], spends=[20_000],
                           check=False)
    assert result["outcome"] == "launched", result
    tail, = redone(ledger)
    finish(ledger, tail.order[0], "WIN", 33)
    _, games = scores(live)
    assert (games[0]["result"], games[0]["actions"]) == ("win", 33)
    assert [(a["outcome"], a["ending"]) for a in attempts(live, 1)] == [
        ("INFRASTRUCTURE_FAILURE", None), (None, "never_started")]


def test_a_continuation_numbers_its_redo_by_the_run_position(tmp_path):
    from datetime import UTC, datetime

    from balatro_horizons.cloud.ledger import Ledger
    from balatro_horizons.cloud.retry import live_position

    ledger = Ledger(tmp_path / "cloud")
    ledger.root.mkdir(parents=True)
    at = datetime(2030, 1, 1, tzinfo=UTC)

    def made(order, workers, **fields):
        made = pool.Pool(order=order, workers=workers, model_cap_usd=2, worker_reserve_usd=1,
                         **fields)
        made.record(ledger, at, "admitted")
        return made

    made(["g-1", "g-2", "g-3"], ["w-1"])
    tail = made(["g-5", "g-6"], ["w-2"], continuation_of="g-1")
    assert [live_position(ledger, tail, name) for name in tail.order] == [2, 3]
    tail.order.append("r-1")
    tail.record(ledger, at, "retry", game="r-1", reason="3")
    assert live_position(ledger, tail, "r-1") == 3 and live_position(ledger, tail, "g-5") == 2


def test_a_position_whose_earlier_attempt_has_a_result_is_never_requeued(live, monkeypatch):
    from types import SimpleNamespace

    from balatro_horizons.cloud.retry import requeue
    from balatro_horizons.cloud.settings import read_settings

    physical = played(live, monkeypatch, {0})
    ledger = live.ledger
    original, redo = ledger.get_game(physical.order[0]), ledger.get_game(physical.order[-1])
    settings, _ = read_settings(live.settings_path)
    queue = SimpleNamespace(harness=redo.harness, certificate=redo.certificate_used)

    def again():
        return requeue(ledger, settings, pool.read(ledger, physical.key), queue, redo,
                       physical.history[-1].at)

    # The original's import found a real loss, so a failure of its redo queues nothing.
    finish(ledger, original.game_id, "GAME_LOSS", 7)
    assert again() is None
    assert pool.read(ledger, physical.key).order == physical.order
    # Had the import confirmed an infrastructure failure, the redo's own failure is requeued.
    fail(ledger, original.game_id, 7)
    assert again() in pool.read(ledger, physical.key).order[4:]


def test_cloud_workers_names_each_other_attempt_replaced_or_extra(live, monkeypatch):
    physical = played(live, monkeypatch, {0})
    ledger = live.ledger
    finish(ledger, physical.order[0], "GAME_LOSS", 7)
    finish(ledger, physical.order[-1], "WIN", 40)
    assert [(a["attempt"], a["role"]) for a in attempts(live, 1)] == [(2, "extra")]
    fail(ledger, physical.order[0], 7)
    assert [(a["attempt"], a["role"]) for a in attempts(live, 1)] == [(1, "replaced")]


def test_a_second_failure_after_a_redo_is_requeued_by_its_own_position(live, monkeypatch):
    physical = played(live, monkeypatch, {0, 1})
    # Position 1 failed, its redo went to the back, then position 2 failed too.
    assert [r for _, r in retries(physical)] == ["1", "2"]


@pytest.mark.parametrize(("change", "code"), [
    (lambda game: {"config": "configs/another.yaml"}, "REDO_CONFIG_DRIFT"),
    (lambda game: {"model_run": game.model_run.model_copy(update={"provider": "another"})},
     "REDO_CONFIG_DRIFT"),
    (lambda game: {"harness": None}, "REDO_TERMS_UNKNOWN"),
])
def test_a_failure_whose_terms_differ_from_the_live_pool_is_not_requeued(live, monkeypatch,
                                                                         change, code):
    from types import SimpleNamespace

    from balatro_horizons.cloud.retry import requeue
    from balatro_horizons.cloud.settings import read_settings

    physical = played(live, monkeypatch, set())
    ledger = live.ledger
    game = ledger.get_game(physical.order[1])
    other = game.model_copy(update=change(game))
    settings, _ = read_settings(live.settings_path)
    queue = SimpleNamespace(harness=game.harness, certificate=game.certificate_used)
    live_pool = pool.read(ledger, physical.key)
    assert requeue(ledger, settings, live_pool, queue, other, physical.history[-1].at) is None
    # The position stays unqueued, the refusal is on the record, and nothing stops the run.
    after = pool.read(ledger, physical.key)
    assert after.order == physical.order and not retries(after)
    assert [(e.action, e.game, e.reason) for e in after.history[len(physical.history):]] == [
        ("requeue_refused", game.game_id, code)]



def aged(launch, monkeypatch, minutes, worker_hours, cut=(), silent=False):
    """A signed one-agent, one-worker run on workers that live `worker_hours`, in which the
    attempt claimed `n`th takes `minutes[n]` of the clock, the last entry for any later one.
    An attempt whose claim index is in `cut` is still playing when that time is up. The
    controller reads the test's clock, so moving it on moves every deadline check."""
    from balatro_horizons.cli import cloud as cloud_cli
    from balatro_horizons.cloud.pool import Queue

    settings_with(launch, max_worker_hours=worker_hours)
    controller = cloud_cli.Controller
    monkeypatch.setattr(cloud_cli, "Controller",
                        lambda *arguments, **wiring: controller(*arguments, **wiring,
                                                                clock=launch.clock))
    claims, reads = [], {}
    assign = Queue.assign

    def counted(self, worker):
        game = assign(self, worker)
        if game is not None:
            claims.append(game.game_id)
        return game

    original = launch.transport.run

    def slow(argv, **options):
        reply = original(argv, **options)
        for index, name in enumerate(claims):
            if f"/games/{name}/status.json" not in argv[-1]:
                continue
            status = json.loads(reply.stdout)
            worker = launch.ledger.get(launch.ledger.get_game(name).worker_id)
            if worker.state == "provisioning":
                status.update(state="running", actions=0)
                del status["evidence_archive"]
            elif index in cut:
                # A read with moves made, then one once the game's time is up, still playing.
                reads[name] = reads.get(name, 0) + 1
                if reads[name] > 1:
                    launch.clock.advance(minutes[min(index, len(minutes) - 1)] * 60)
                status.update(state="running", actions=45 if silent else 45 * reads[name], beats=2)
                del status["evidence_archive"]
            elif name not in reads:
                reads[name] = 1
                launch.clock.advance(minutes[min(index, len(minutes) - 1)] * 60)
            reply.stdout = json.dumps(status).encode()
        return reply

    monkeypatch.setattr(Queue, "assign", counted)
    monkeypatch.setattr(launch.transport, "run", slow)
    _, result = run(launch, "a", "2", spends=[300_000, 200_000, 100_000, 50_000, 40_000])
    assert result["outcome"] == "launched", result
    physical, = pool.pools(launch.ledger)
    return physical, claims


def test_a_short_lease_is_replaced_before_spending_on_the_next_position(live, monkeypatch):
    physical, claims = aged(live, monkeypatch, [50, 25, 12], 1.5)
    first, second, third = claims
    old, fresh = physical.workers
    assert [live.ledger.get_game(n).worker_id for n in claims] == [old, fresh, fresh]
    assert claims == physical.order and not retries(physical)
    assert [(e.worker, e.reason) for e in physical.history if e.action == "retire"] == [
        (old, "short_lease")]
    assert all(not w.live for w in live.ledger.runs())


def test_keep_the_worker_if_the_gate_would_refuse_the_replacement(live, monkeypatch):
    from balatro_horizons.cloud import gate

    monkeypatch.setattr(gate, "launch_refusals", lambda *_: ["INVENTORY_UNVERIFIED"])
    physical, claims = aged(live, monkeypatch, [50, 12, 10], 1.5)
    assert claims == physical.order and len(claims) == 3
    assert len(physical.workers) == 1 and not retries(physical) and not stops(physical)


def test_keep_the_worker_when_there_is_no_spare_reservation(live, monkeypatch):
    from balatro_horizons.cloud import gate

    monkeypatch.setattr(gate, "exposure_usd", lambda *_: 1)
    physical, claims = aged(live, monkeypatch, [50, 12, 10], 1.5)
    assert claims == physical.order and len(claims) == 3
    assert len(physical.workers) == 1 and not retries(physical)


def test_heartbeat_loss_requeues_only_after_verified_deletion(live, monkeypatch):
    from balatro_horizons.cloud.scores import benchmark_scores
    from balatro_horizons.cloud.settings import read_settings
    from balatro_horizons.cloud.status import status_report

    physical, claims = aged(live, monkeypatch, [10, 3, 3], 1.5, cut={0}, silent=True)
    failed = live.ledger.get_game(claims[0])
    lost = live.ledger.get(failed.worker_id)
    assert failed.result == "heartbeat_lost" and failed.actions_seen == 45
    assert lost.verified_at and failed.model_spend.final
    settings, _ = read_settings(live.settings_path)
    for field in ("verified_at", "settled_usd"):
        pending = lost.model_copy(update={field: None})
        assert not pool.retryable(pending, failed, "heartbeat_lost", settings)
    assert not pool.retryable(lost, failed.model_copy(update={"results_copy": "copied"}),
                              "heartbeat_lost", settings)
    event, = [e for e in physical.history if e.action == "retry"]
    assert event.at >= lost.verified_at and event.reason == "1" and event.game == claims[-1]
    assert claims == physical.order and len(claims) == 4 and not stops(physical)
    assert live.ledger.get_game(event.game).worker_id != lost.run_id
    for name in claims[1:-1]:
        finish(live.ledger, name, "GAME_LOSS", 20)
    assert benchmark_scores(live.data)[0]["state"] == "stopped"
    finish(live.ledger, event.game, "GAME_LOSS", 120)
    row, games = scores(live)
    assert row["planned"] == 3 and games[0]["actions"] == 120
    assert [(a["role"], a["ending"]) for a in attempts(live, 1)] == [
        ("replaced", "heartbeat_lost")]
    status, = status_report(live.ledger, settings, physical.history[-1].at)["benchmarks"]
    assert status["state"] == benchmark_scores(live.data)[0]["state"] == "complete"
    assert pool.read(live.ledger, physical.key).state == "stopped"
    # Even a fully recovered older run keeps its original reason in history.
    physical.record(live.ledger, physical.history[-1].at, "stop", reason="GAME_FAILED")
    status, = status_report(live.ledger, settings, physical.history[-1].at)["benchmarks"]
    assert (status["state"], status["reason"]) == ("complete", "GAME_FAILED")


def test_a_game_its_worker_cut_off_is_requeued_and_fresh_workers_play_the_rest(live, monkeypatch):
    from datetime import timedelta

    from balatro_horizons.cloud.ledger import WorkerStatus

    # A one-hour game limit on workers of an hour and a half. The worker's first game takes
    # forty minutes, so its second, given the fifty minutes left, is cut off at the worker's
    # deadline while still playing, with one position still to claim.
    physical, claims = aged(live, monkeypatch, [40, 55, 10], 1.5, cut={1})
    ledger = live.ledger
    first, second, third = physical.order[:3]
    # Nothing stops the run: it settles once its last worker is gone.
    assert not [e.reason for e in physical.history if e.action == "stop"], " ".join(
        f"{e.action}:{e.reason}" for e in physical.history)
    # The cut-off is redone at the back of the queue, as a retry of position 2.
    redo = physical.order[-1]
    assert len(physical.order) == 4 and retries(physical) == [(redo, "2")]
    assert ledger.get_game(second).result == "deadline"
    # A fresh worker replaces the first and plays the last position and the redo.
    assert physical.workers == pool.worker_ids(physical.key, 2)
    assert [ledger.get_game(n).worker_id for n in (first, second, third, redo)] == [
        physical.workers[0], physical.workers[0], physical.workers[1], physical.workers[1]]
    assert all(ledger.get_game(n).ended for n in physical.order)
    assert all(not w.live for w in ledger.runs())
    # Cloud Workers names the cut-off by how it ended, with no result, as it names a failure
    # in play that brought nothing home.
    assert [(a["role"], a["ending"], a["actions"]) for a in attempts(live, 2)] == [
        ("replaced", "deadline", 45)]
    finish(ledger, redo, "GAME_LOSS", 86)
    replacement = ledger.get_game(redo)
    start = replacement.start_sent_at
    replacement.worker_status = WorkerStatus(
        stage="episode", state="finished", started_at={"episode": start},
        finished_at=start + timedelta(minutes=10))
    ledger.save_game(replacement)
    row, games = scores(live)
    assert games[1]["actions"] == 86 and games[1]["play_seconds"] == 600
    assert row["timed_games"] == 1 and row["median_play_seconds"] == 600


def test_a_first_game_at_its_worker_deadline_ends_as_its_own_limit(live, monkeypatch):
    # Workers live one game limit, so a worker's first game is bounded by its lifetime by
    # design: one still playing when that time is up ends the run as it always did.
    physical, _ = aged(live, monkeypatch, [70], 1, cut={0})
    assert physical.state == "stopped" and len(physical.workers) == 1 and not retries(physical)
    assert [e.reason for e in physical.history if e.action == "stop"] == ["GAME_FAILED"]
    assert live.ledger.get_game(physical.order[0]).result == "deadline"


def test_a_replacement_over_the_infrastructure_cap_stops_the_run(live, monkeypatch):
    from balatro_horizons.cloud import gate

    exposure = gate.exposure_usd

    def settled_dear(worker, settings, now):
        # A settled worker's charge fills the run's infrastructure cap.
        return exposure(worker, settings, now) + (1000 if worker.state == "torn_down" else 0)

    monkeypatch.setattr(gate, "exposure_usd", settled_dear)
    physical, _ = aged(live, monkeypatch, [40, 55, 10], 1.5, cut={1})
    assert physical.state == "stopped" and len(physical.workers) == 1
    assert [e.reason for e in physical.history if e.action == "stop"] == [
        "REPLACEMENT_WORKER_REFUSED"]
    # The cut-off's redo is queued and never claimed, and the last position never started.
    redo = physical.order[-1]
    assert retries(physical) == [(redo, "2")] and live.ledger.get_game(redo) is None


def beside_a_live_worker(launch, monkeypatch, released):
    """A signed two-worker run in which the first claim fails in play, while the worker that
    made the second keeps playing it, a move more on each read, until `released(passes)`:
    `passes` holds, for each pass at a replacement so far, whether it started one and how
    many replacements were then owed."""
    from balatro_horizons.cloud.pool import Queue, replacements_owed

    failing_in_play(launch, monkeypatch, {0})
    claims, reads, passes = [], [0], []
    assign, replenish = Queue.assign, Queue.replenish

    def counted(self, worker):
        game = assign(self, worker)
        if game is not None:
            claims.append(game.game_id)
        return game

    def watched(self):
        started = replenish(self)
        ledger = self.controller.ledger
        now = pool.read(ledger, self.key)
        passes.append((started is not None,
                       replacements_owed(ledger, now, [ledger.get(w) for w in now.workers])))
        return started

    original = launch.transport.run

    def held(argv, **options):
        reply = original(argv, **options)
        if len(claims) > 1 and f"/games/{claims[1]}/status.json" in argv[-1]:
            worker = launch.ledger.get(launch.ledger.get_game(claims[1]).worker_id)
            # A bound on the hold, so a pass that never comes fails the test, not hangs it.
            if worker.state == "provisioning" or (not released(passes) and reads[0] < 200):
                reads[0] += worker.state != "provisioning"
                status = json.loads(reply.stdout)
                status.update(state="running", actions=reads[0])
                status.pop("evidence_archive", None)
                reply.stdout = json.dumps(status).encode()
        return reply

    monkeypatch.setattr(Queue, "assign", counted)
    monkeypatch.setattr(Queue, "replenish", watched)
    monkeypatch.setattr(launch.transport, "run", held)
    _, result = run(launch, "a", "2", spends=[300_000, 200_000], workers=2)
    assert result["outcome"] == "launched", result
    physical, = pool.pools(launch.ledger)
    return physical, passes


def stops(physical):
    return [e.reason for e in physical.history if e.action == "stop"]


def test_a_replacement_over_the_cap_waits_while_another_worker_plays_on(live, monkeypatch):
    from balatro_horizons.cloud import gate

    exposure = gate.exposure_usd

    def settled_dear(worker, settings, now):
        return exposure(worker, settings, now) + (1000 if worker.state == "torn_down" else 0)

    monkeypatch.setattr(gate, "exposure_usd", settled_dear)
    physical, passes = beside_a_live_worker(
        live, monkeypatch, lambda passes: any(not started and owed > 0 for started, owed in passes))
    ledger = live.ledger
    # The replacement the failed worker was owed was refused while the second worker played:
    # nothing stops the run, and no third worker starts.
    assert (False, 1) in passes
    assert not stops(physical) and physical.workers == pool.worker_ids(physical.key, 2)
    # The live worker plays on, through the last position and the failure's redo.
    first, second, third = physical.order[:3]
    redo = physical.order[-1]
    assert retries(physical) == [(redo, "1")]
    assert [ledger.get_game(n).worker_id for n in (first, second, third, redo)] == [
        physical.workers[0], physical.workers[1], physical.workers[1], physical.workers[1]]
    assert all(ledger.get_game(n).ended for n in physical.order)
    assert all(not w.live for w in ledger.runs())


def test_a_replacement_refused_for_concurrency_starts_once_a_later_pass_clears(live, monkeypatch):
    from balatro_horizons.cloud import gate

    busy = ["CONCURRENCY_LIMIT"]
    refusals = gate.launch_refusals

    def once_busy(*arguments, **options):
        # The launch reads the gate it imported; only a replacement pass reads it from here.
        return [busy.pop()] if busy else refusals(*arguments, **options)

    monkeypatch.setattr(gate, "launch_refusals", once_busy)
    physical, passes = beside_a_live_worker(
        live, monkeypatch, lambda passes: any(started for started, _ in passes))
    ledger = live.ledger
    assert not busy and (False, 1) in passes and (True, 0) in passes
    assert not stops(physical) and physical.workers == pool.worker_ids(physical.key, 3)
    assert [e.worker for e in physical.history if e.action == "worker"] == physical.workers[2:]
    assert all(ledger.get_game(n).ended for n in physical.order)
    assert all(not w.live for w in ledger.runs())


def test_a_worker_that_never_reached_a_game_is_not_replaced(live, monkeypatch):
    from balatro_horizons.cloud.pool import Queue

    def refused(self, worker):
        # The pool refuses the claim, as for a cancelled worker: it never reaches a game.
        return None

    monkeypatch.setattr(Queue, "assign", refused)
    _, result = run(live, "a", "2", spends=[300_000])
    assert result["outcome"] == "launched", result
    physical, = pool.pools(live.ledger)
    assert physical.workers == pool.worker_ids(physical.key, 1)
    assert not live.ledger.get(physical.workers[0]).games

def test_a_continuation_requeues_its_own_tail_failure_and_the_joined_run_reads(monkeypatch,
                                                                              capsys):
    from test_cloud_redo import charge
    from test_cloud_run_budget import manual_batch

    from balatro_horizons.cloud.settings import read_settings
    from balatro_horizons.cloud.status import status_report

    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        ledger = launch.ledger
        # The prefix plays position 1 and stops: its worker can't be reset for another game.
        launch.transport.fail_reset = True
        first, result = manual_batch(launch, "a", "2")
        charge(first, result["run_id"], [350_000])
        first.supervise()
        parent, = pool.pools(ledger)
        assert parent.state == "stopped" and len(parent.order) == 3
        launch.transport.fail_reset = False
        # The continuation plays positions 2 and 3; its first game fails in play.
        failing_in_play(launch, monkeypatch, {0})
        second, result = manual_batch(launch, "c", "1.65", parent.key, skip=1)
        assert result["outcome"] == "launched", result
        charge(second, result["run_id"], [200_000, 100_000, 50_000])
        second.supervise()
        tail, = [p for p in pool.pools(ledger) if p.continuation_of]
        original, redo = tail.order[0], tail.order[-1]
        assert retries(tail) == [(redo, "2")]

        # The joined run reads: three positions, one attempt chain at position 2, and every
        # game's spend counted once. Only the first worker of each run is charged here: the
        # prefix's game and the failed original, which the run still pays for.
        fail(ledger, original, 7)
        finish(ledger, redo, "WIN", 40)
        settings, _ = read_settings(launch.settings_path)
        now = max(p.history[-1].at for p in pool.pools(ledger))
        status, = status_report(ledger, settings, now)["benchmarks"]
        assert len(status["games"]) == 3 and status["model_usd"] == 0.55
        assert [len(row.get("previous", [])) for row in status["games"]] == [0, 1, 0]
        assert [(a["role"], a["outcome"], a["model_usd"]) for a in attempts(launch, 2)] == [
            ("replaced", "INFRASTRUCTURE_FAILURE", 0.2)]
        row, games = scores(launch)
        assert row["planned"] == 3
        assert (games[1]["result"], games[1]["actions"]) == ("win", 40)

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


def failing_in_play(launch, monkeypatch, fails):
    """Each attempt whose claim index, counted across every run, is in `fails` fails in play
    after seven moves, once its worker is running."""
    from balatro_horizons.cloud.pool import Queue

    claims, failing = [], set()
    assign = Queue.assign

    def counted(self, worker):
        game = assign(self, worker)
        if game is not None:
            if len(claims) in fails:
                failing.add(game.game_id)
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
            else:
                status.update(state="failed", actions=7)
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
    assert len(physical.order) == 3 and len(physical.workers) == 1
    assert not retries(physical)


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
    assert [e.reason for e in physical.history if e.action == "stop"] == ["REDO_WORKER_REFUSED"]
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

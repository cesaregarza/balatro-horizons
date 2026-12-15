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


def played(launch, monkeypatch, fails, spends=(300_000, 200_000, 100_000, 50_000, 40_000)):
    """A signed one-agent, one-worker run in which each attempt whose claim index is in
    `fails` fails in play after seven moves, once its worker is running."""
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

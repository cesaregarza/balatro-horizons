"""Redo a stopped run's infrastructure failures in their own positions. Synthetic seeds and
provider traffic only."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from test_cloud_pool import deployment

from balatro_horizons.cloud import pool

VARIANT = {"preset": "luna", "effort": "low"}


def run(launch, token, cap, *, variants=(VARIANT,), spends=(), prior=None, skip=0, positions=None):
    """A one-worker benchmark run on the shared run cap, keeping its request ID as a signed
    dashboard launch does. Each played game measures its spend from `spends`, in order."""
    from balatro_horizons.cli.cloud import launch_controller
    from balatro_horizons.cloud.access import load_access
    from balatro_horizons.cloud.launch.benchmark import Panel, quote
    from balatro_horizons.cloud.launch.records import PrepareItem
    from balatro_horizons.cloud.settings import read_settings

    settings, sha = read_settings(launch.settings_path)
    ctl = launch_controller(launch.ledger, launch.provider, settings, load_access(launch.access_path))
    request = PrepareItem(preset="fixed", count=1, stake="GOLD", preview_hash="0" * 64,
                          request_id=token * 32, ledger_id=launch.ledger_id,
                          benchmark={"variants": list(variants), "model_cap": cap,
                                     "cap_scope": "run"})
    terms, reasons = quote(settings, sha, launch.ledger.read(), ctl.clock(), launch.ledger_id, request)
    assert not reasons
    terms["run_ids"] = terms["run_ids"][skip:]
    if positions:
        terms["run_ids"] = terms["run_ids"][:len(positions)]
    plan = Panel(settings, launch.ledger, terms, continuation_of=prior,
                 redo=positions and {"of": None, "positions": positions, "inputs": None})
    result, = ctl.launch_batch(terms["run_ids"], choice=plan.choices[0], workers=1, panel=plan)
    if result["outcome"] != "launched":
        return ctl, result
    charge(ctl, result["run_id"], list(spends))
    ctl.supervise()
    return ctl, result


def charge(ctl, worker, spends):
    """Step one worker and charge each game's proxy once, while that game plays."""
    charged = set()
    while spends and ctl.ledger.get(worker).live:
        ctl.step(worker)
        for name, link in list(ctl.models.links.items()):
            if name in charged or not spends:
                continue
            charged.add(name)
            spent = spends.pop(0)
            link.proxy.book.admit(name, spent)
            link.proxy.book.dispatched(name)
            link.proxy.book.measure(name, spent)


def fail(ledger, name, actions):
    """An imported native game that ended in an infrastructure failure."""
    from balatro_horizons.cloud.ledger import SeededSummary

    game = ledger.get_game(name)
    game.result = "worker_failed:episode"
    game.seeded_summary = SeededSummary(evidence="native", actions=actions,
                                        outcome="INFRASTRUCTURE_FAILURE")
    ledger.save_game(game)


def no_result(ledger, name, *, pending=False):
    """A game that ended when its worker could not be reset: nothing imported and, unless
    `pending`, nothing copied home to import later."""
    game = ledger.get_game(name)
    game.result, game.seeded_summary, game.store_import = "worker_reset_failed", None, None
    game.results_copy = "copied" if pending else None
    ledger.save_game(game)


def finish(ledger, name, outcome, actions):
    from balatro_horizons.cloud.ledger import SeededSummary

    game = ledger.get_game(name)
    game.seeded_summary = SeededSummary(evidence="native", outcome=outcome, actions=actions)
    ledger.save_game(game)


def redo(launch, created_at, positions, spends=(), **options):
    from balatro_horizons.cli.cloud import launch_controller
    from balatro_horizons.cloud.access import load_access
    from balatro_horizons.cloud.retry import retry_dnf
    from balatro_horizons.cloud.settings import read_settings

    settings, _ = read_settings(launch.settings_path)
    ctl = launch_controller(launch.ledger, launch.provider, settings, load_access(launch.access_path))
    supervise = ctl.supervise

    def charged():
        live = [w for p in redone(launch.ledger) for w in p.workers if launch.ledger.get(w).live]
        charge(ctl, live[0], list(spends))
        supervise()

    ctl.supervise = charged
    return retry_dnf(launch.ledger, settings, created_at, positions, ctl.clock(),
                     start=lambda: ctl, **options)


def redone(ledger):
    return [p for p in pool.pools(ledger) if p.redo_of]


@pytest.fixture
def stopped(monkeypatch, capsys):
    """A finished signed run whose first and third games were infrastructure failures."""
    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        _, result = run(launch, "a", "2", spends=[300_000, 200_000, 100_000])
        assert result["outcome"] == "launched", result
        original, = pool.pools(launch.ledger)
        fail(launch.ledger, original.order[0], 40)
        finish(launch.ledger, original.order[1], "GAME_LOSS", 30)
        fail(launch.ledger, original.order[2], 50)
        yield launch, original, original.history[0].at.isoformat()


def test_redos_of_a_stopped_run_fill_their_positions_and_keep_the_failed_spend(stopped, capsys):
    from seeded_support import SEEDS

    from balatro_horizons.cloud.scores import benchmark_scores
    from balatro_horizons.cloud.settings import read_settings
    from balatro_horizons.cloud.status import status_report

    launch, original, created_at = stopped
    ledger = launch.ledger
    checked = redo(launch, created_at, [1, 3], check=True)
    assert checked["outcome"] == "eligible" and checked["positions"] == [1, 3]
    assert not redone(ledger)
    result = redo(launch, created_at, [1, 3], check=False)
    assert result["outcome"] == "launched" and result["positions"] == [1, 3], result
    tail, = redone(ledger)
    # The redo pool keeps the signed run's link, spends only what the run had left, and
    # plays only the two positions.
    assert tail.redo_of == original.key and tail.request_id == original.request_id
    assert tail.state == "complete" and len(tail.order) == 2 and len(tail.workers) == 1
    assert tail.model_cap_usd == pytest.approx(2 - 0.6)
    assert pool.read(ledger, original.key) == original
    finish(ledger, tail.order[0], "WIN", 60)
    finish(ledger, tail.order[1], "GAME_LOSS", 70)

    score, = benchmark_scores(launch.data)
    row, = score["rows"]
    assert row["planned"] == 3 and row["valid"] == 3 and row["wins"] == 1 and row["retries"] == 2
    assert row["model_usd"] == pytest.approx(0.6)
    games = [p["games"][0] for p in score["positions"]]
    assert [g["result"] for g in games] == ["win", "game_loss", "game_loss"]
    assert [g["actions"] for g in games] == [60, 30, 70]
    assert games[0]["replayed"] == [{"ending": "worker_failed:episode", "model_usd": 0.3, "held_usd": 0.0}]
    assert games[1]["replayed"] == []
    assert games[2]["replayed"] == [{"ending": "worker_failed:episode", "model_usd": 0.1, "held_usd": 0.0}]
    settings, _ = read_settings(launch.settings_path)
    status, = status_report(ledger, settings, original.history[-1].at)["benchmarks"]
    assert len(status["games"]) == 3 and status["model_usd"] == pytest.approx(0.6)
    assert [len(g.get("previous", [])) for g in status["games"]] == [1, 0, 1]
    assert status["games"][0]["previous"][0]["actions"] == 40
    shown = str([checked, result, score, status]) + capsys.readouterr().out
    assert all(seed not in shown for seed in SEEDS)


def test_a_redo_never_spends_past_what_the_run_has_left(stopped):
    launch, _, created_at = stopped
    for options in ({"model_cap_usd": 1.41}, {"infrastructure_cap_usd": 1.0}):
        with pytest.raises(ValueError, match="RETRY_OVER_BALANCE"):
            redo(launch, created_at, [1], check=False, **options)
    assert not redone(launch.ledger)
    assert redo(launch, created_at, [1], check=True, model_cap_usd=1.4)["outcome"] == "eligible"


def test_a_failed_redo_is_redone_and_its_position_shows_the_last_attempt(stopped):
    from balatro_horizons.cloud.scores import benchmark_scores

    launch, _, created_at = stopped
    ledger = launch.ledger
    redo(launch, created_at, [1, 3], spends=[150_000, 50_000], check=False)
    first, = redone(ledger)
    fail(ledger, first.order[0], 20)
    finish(ledger, first.order[1], "WIN", 80)
    # The third position's redo stands, so only the first can be redone again.
    with pytest.raises(ValueError, match="RETRY_ALREADY_RECORDED"):
        redo(launch, created_at, [3], check=True)
    with pytest.raises(ValueError, match="RETRY_POSITION_INVALID"):
        redo(launch, created_at, [4], check=True)
    assert redo(launch, created_at, [1], check=False)["outcome"] == "launched"
    second = next(p for p in redone(ledger) if p.key != first.key)
    finish(ledger, second.order[0], "WIN", 90)
    score, = benchmark_scores(launch.data)
    position = score["positions"][0]["games"][0]
    assert (position["result"], position["actions"]) == ("win", 90)
    assert [a["model_usd"] for a in position["replayed"]] == [0.3, 0.15]
    assert score["rows"][0]["retries"] == 3


def test_redo_is_refused_for_more_than_one_agent(monkeypatch, capsys):
    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        both = [VARIANT, {"preset": "luna", "effort": "medium"}]
        _, result = run(launch, "a", "2", variants=both)
        original, = pool.pools(launch.ledger)
        fail(launch.ledger, original.order[0], 40)
        with pytest.raises(ValueError, match="RETRY_VARIANTS_UNSUPPORTED"):
            redo(launch, original.history[0].at.isoformat(), [1], check=True)


def test_a_redone_run_cannot_be_continued(monkeypatch, capsys):
    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        launch.transport.fail_reset = True
        run(launch, "a", "2", spends=[300_000])
        launch.transport.fail_reset = False
        original, = pool.pools(launch.ledger)
        assert original.state == "stopped"
        fail(launch.ledger, original.order[0], 40)
        redo(launch, original.history[0].at.isoformat(), [1], check=False)
        assert len(redone(launch.ledger)) == 1
        _, refused = run(launch, "b", "1.7", prior=original.key, skip=1)
        assert refused["reasons"] == ["BENCHMARK_CONTINUATION_INVALID"]


def manual_queue(launch, positions, cap, token="b", infrastructure=0.99):
    """A manual queue replaying `positions` on its own: no request, no link and, as the
    operator found one, no recorded agent."""
    from balatro_horizons.cloud.durable import durable_json

    before = {p.key for p in pool.pools(launch.ledger)}
    _, result = run(launch, token, cap, positions=positions, spends=[10_000] * len(positions))
    assert result["outcome"] == "launched", result
    queue, = [p for p in pool.pools(launch.ledger) if p.key not in before]
    # Its machine cap, like its model cap, is within what the original run has left.
    queue.request_id, queue.variants, queue.infrastructure_cap_usd = None, [], infrastructure
    durable_json(pool.location(launch.ledger, queue.key), queue.model_dump(mode="json"), private=True)
    return queue


def link(launch, created_at, queue, positions, check):
    from balatro_horizons.cloud.redo_link import link_redo
    from balatro_horizons.cloud.settings import read_settings

    settings, _ = read_settings(launch.settings_path)
    return link_redo(launch.ledger, settings, created_at, queue.history[0].at.isoformat(),
                     positions, queue.history[-1].at, check=check)


def pool_bytes(ledger):
    return {path.name: path.read_bytes() for path in (ledger.root / "pools").iterdir()}


def test_a_manual_queue_that_replayed_the_failures_is_linked_once(stopped):
    from balatro_horizons.cloud.scores import benchmark_scores

    launch, original, created_at = stopped
    ledger = launch.ledger
    queue = manual_queue(launch, [1, 3], "1.4")
    assert len(benchmark_scores(launch.data)) == 1  # A queue with no agent shows no scores.
    finish(ledger, queue.order[0], "WIN", 60)
    assert link(launch, created_at, queue, [1, 3], check=True)["outcome"] == "eligible"
    assert pool.read(ledger, queue.key) == queue
    assert link(launch, created_at, queue, [1, 3], check=False)["outcome"] == "linked"
    linked = pool.read(ledger, queue.key)
    assert linked.redo_of == original.key and linked.request_id is None
    assert [(e.game, e.reason) for e in linked.history if e.action == "retry"] == [
        (queue.order[0], "1"), (queue.order[1], "3")]
    score, = benchmark_scores(launch.data)
    games = [p["games"][0] for p in score["positions"]]
    assert [g["result"] for g in games][0] == "win"
    assert [len(g["replayed"]) for g in games] == [1, 0, 1]
    assert score["rows"][0]["model_usd"] == pytest.approx(0.62)
    with pytest.raises(ValueError, match="LINK_QUEUE_INVALID"):
        link(launch, created_at, queue, [1, 3], check=True)


@pytest.mark.parametrize(("change", "code"), [
    ("positions", "LINK_SEED_CHANGED"),
    ("agent", "LINK_AGENT_CHANGED"),
    ("harness", "LINK_HARNESS_CHANGED"),
    ("cap", "LINK_OVER_BALANCE"),
    ("count", "LINK_POSITIONS_MISMATCH"),
    ("request", "LINK_QUEUE_INVALID"),
])
def test_a_queue_that_differs_in_any_check_is_refused_and_nothing_is_written(stopped, change, code):
    launch, _, created_at = stopped
    ledger = launch.ledger
    queue = manual_queue(launch, [1, 3], "1.41" if change == "cap" else "1.4")
    game = ledger.get_game(queue.order[0])
    if change == "agent":
        game.model_run.reasoning_effort = "medium"
    if change == "harness":
        game.harness = game.harness.model_copy(update={"commit": "0" * 40})
    ledger.save_game(game)
    if change == "request":
        # Signed by another request: linked, it would break every read of the run.
        from balatro_horizons.cloud.durable import durable_json

        queue.request_id = "f" * 32
        durable_json(pool.location(ledger, queue.key), queue.model_dump(mode="json"), private=True)
    positions = {"positions": [3, 1], "count": [1]}.get(change, [1, 3])
    before = pool_bytes(ledger)
    with pytest.raises(ValueError, match=code):
        link(launch, created_at, queue, positions, check=False)
    assert pool_bytes(ledger) == before


def test_an_attempt_that_ended_with_no_result_is_replaced(stopped):
    from balatro_horizons.cloud.scores import benchmark_scores

    launch, _, created_at = stopped
    ledger = launch.ledger
    redo(launch, created_at, [1, 3], spends=[150_000, 50_000], check=False)
    first, = redone(ledger)
    no_result(ledger, first.order[0])
    finish(ledger, first.order[1], "WIN", 80)
    assert redo(launch, created_at, [1], spends=[20_000], check=False)["outcome"] == "launched"
    second = next(p for p in redone(ledger) if p.key != first.key)
    finish(ledger, second.order[0], "GAME_LOSS", 90)
    score, = benchmark_scores(launch.data)
    position = score["positions"][0]["games"][0]
    assert (position["result"], position["actions"]) == ("game_loss", 90)
    assert position["replayed"] == [
        {"ending": "worker_failed:episode", "model_usd": 0.3, "held_usd": 0.0},
        {"ending": "worker_reset_failed", "model_usd": 0.15, "held_usd": 0.0}]
    assert score["rows"][0]["model_usd"] == pytest.approx(0.3 + 0.15 + 0.2 + 0.1 + 0.05 + 0.02)


def test_an_attempt_whose_import_is_still_pending_is_never_replaced(stopped):
    launch, _, created_at = stopped
    ledger = launch.ledger
    redo(launch, created_at, [1], spends=[150_000], check=False)
    first, = redone(ledger)
    no_result(ledger, first.order[0], pending=True)
    before = pool_bytes(ledger)
    with pytest.raises(ValueError, match="RETRY_ATTEMPT_UNSETTLED"):
        redo(launch, created_at, [1], check=False)
    assert pool_bytes(ledger) == before


def test_links_extend_a_chain_in_the_order_the_queues_ran(stopped):
    from balatro_horizons.cloud.scores import benchmark_scores

    launch, original, created_at = stopped
    ledger = launch.ledger
    earlier = manual_queue(launch, [1, 3], "1.4")
    finish(ledger, earlier.order[0], "WIN", 60)
    no_result(ledger, earlier.order[1])
    # A second queue replays the earlier queue's third-position game on its own.
    later = manual_queue(launch, [3], "1.3", token="c", infrastructure=0.5)
    finish(ledger, later.order[0], "GAME_LOSS", 70)
    before = pool_bytes(ledger)
    with pytest.raises(ValueError, match="LINK_EARLIER_QUEUE_UNLINKED"):
        link(launch, created_at, later, [3], check=False)
    assert pool_bytes(ledger) == before
    assert link(launch, created_at, earlier, [1, 3], check=False)["outcome"] == "linked"
    assert link(launch, created_at, later, [3], check=False)["outcome"] == "linked"
    assert pool.read(ledger, later.key).redo_of == original.key
    score, = benchmark_scores(launch.data)
    position = score["positions"][2]["games"][0]
    assert (position["result"], position["actions"]) == ("game_loss", 70)
    assert [a["ending"] for a in position["replayed"]] == ["worker_failed:episode", "worker_reset_failed"]
    assert score["rows"][0]["retries"] == 3

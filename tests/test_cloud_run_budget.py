"""One signed model budget across parallel games. Only synthetic provider traffic."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import pytest
from test_cloud_pool import deployment, issue

from balatro_horizons.cloud import pool
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.model_spend import RunBudget, SpendBook, SpendRefused

VARIANTS = [{"preset": "luna", "effort": level} for level in ("low", "medium")]


def manual_batch(launch, token, cap, prior=None, *, stake="GOLD", skip=0, change_seed=False):
    from seeded_support import SEEDS

    from balatro_horizons.cli.cloud import launch_controller
    from balatro_horizons.cloud.access import load_access
    from balatro_horizons.cloud.launch.benchmark import Panel, quote
    from balatro_horizons.cloud.launch.records import PrepareItem
    from balatro_horizons.cloud.settings import read_settings

    ledger = launch.ledger
    settings, sha = read_settings(launch.settings_path)
    ctl = launch_controller(ledger, launch.provider, settings, load_access(launch.access_path))
    request = PrepareItem(preset="fixed", count=1, stake=stake, preview_hash="0" * 64,
                          request_id=token * 32, ledger_id=launch.ledger_id,
                          benchmark={"variants": VARIANTS[:1], "model_cap": cap,
                                     "cap_scope": "run"})
    terms, reasons = quote(settings, sha, ledger.read(), ctl.clock(), launch.ledger_id, request)
    assert not reasons
    names = terms["run_ids"] = terms["run_ids"][skip:]
    plan = Panel(settings, ledger, terms, continuation_of=prior)
    plan.request_id = None
    if change_seed:
        plan.seeds[0] = SEEDS[0]
    result, = ctl.launch_batch(names, choice=plan.choices[0], workers=1, panel=plan)
    return ctl, result


@pytest.mark.parametrize("held", [0, 17_634])
def test_manual_continuation_preserves_the_played_prefix_and_the_shared_budget(
        monkeypatch, capsys, held):
    import hashlib
    import json

    from seeded_support import SEEDS

    from balatro_horizons.cloud.ledger import LedgerDamaged, SeededSummary
    from balatro_horizons.cloud.retry import retry_dnf
    from balatro_horizons.cloud.scores import benchmark_scores
    from balatro_horizons.cloud.seeded import run_seed
    from balatro_horizons.cloud.settings import read_settings
    from balatro_horizons.cloud.status import status_report

    with TemporaryDirectory() as short:
        launch, queue_path = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        ledger = launch.ledger
        settings, _ = read_settings(launch.settings_path)

        manual = partial(manual_batch, launch)
        launch.transport.fail_reset = True
        first, result = manual("a", "2")
        assert result["outcome"] == "launched"
        assert first.step(result["run_id"]) is None
        book, = (link.proxy.book for link in first.models.links.values())
        book.admit("a", 400_000)
        book.dispatched("a")
        book.measure("a", 350_000 - held)
        if held:
            book.admit("unknown", held)
            book.dispatched("unknown")
            book.expose("unknown")
        first.supervise()
        parent, = pool.pools(ledger)
        assert parent.state == "stopped"
        launch.transport.fail_reset = False
        if held:
            game = ledger.get_game(parent.order[0])
            game.result = "worker_failed:episode"
            game.seeded_summary = SeededSummary(evidence="excluded", actions=99,
                                                outcome="INFRASTRUCTURE_FAILURE")
            ledger.save_game(game)
            _, refused = manual("b", "1.65", parent.key, skip=1)
            assert refused["reasons"] == ["BENCHMARK_CONTINUATION_INVALID"]
            game.seeded_summary.evidence = "native"
            ledger.save_game(game)
        for cap, skip, options in [("2", 1, {}), ("1.65", 2, {}), ("1.65", 1, {"stake": "WHITE"}),
                                    ("1.65", 1, {"change_seed": True})]:
            _, refused = manual("b", cap, parent.key, skip=skip, **options)
            assert refused["reasons"] == ["BENCHMARK_CONTINUATION_INVALID"]
        # Replace only the scored seed and repin that queue under its original name.
        original, config = queue_path.read_bytes(), launch.settings_path.read_text()
        queue_path.write_text(json.dumps({"seeds": [SEEDS[4], *SEEDS[1:3]]}))
        digest = hashlib.sha256(queue_path.read_bytes()).hexdigest()
        launch.settings_path.write_text(config.replace(settings.benchmarks["fixed"].sha256, digest))
        _, refused = manual("b", "1.65", parent.key, skip=1)
        assert refused.get("reasons") == ["BENCHMARK_CONTINUATION_INVALID"], refused
        queue_path.write_bytes(original)
        launch.settings_path.write_text(config)
        assert len(launch.creates()) == 1
        second, result = manual("c", "1.65", parent.key, skip=1)
        assert result["outcome"] == "launched", result
        status, = status_report(ledger, settings, second.clock())["benchmarks"]
        assert status["model_cap_usd"] == 2 and status["model_usd"] == (350_000 - held) / 1e6
        assert status["exposure_usd"] == held / 1e6
        assert not status["reason"] and status["live"] == 1
        assert [row["state"] for row in status["games"]] == ["ended", "assigned", "queued"]
        if held:
            assert second.step(result["run_id"]) is None
            book, = (link.proxy.book for link in second.models.links.values())
            book.admit("unknown", held)
            book.dispatched("unknown")
            book.expose("unknown")

            def retry(position, check=False):
                return retry_dnf(ledger, settings, status["created_at"], [position],
                                 second.clock(), check=check)

            with pytest.raises(ValueError, match="NO_LIVE_CONTROLLER"):
                retry(1)
            with ledger.controller_lock():
                with pytest.raises(ValueError, match="RETRY_REQUIRES_IMPORTED_DNF"):
                    retry(2)
                # One ineligible position refuses the whole request, with nothing queued.
                queue = {path.name: path.read_bytes() for path in (ledger.root / "pools").iterdir()}
                with pytest.raises(ValueError, match="RETRY_REQUIRES_IMPORTED_DNF"):
                    retry_dnf(ledger, settings, status["created_at"], [1, 2], second.clock(),
                              check=False)
                assert {path.name: path.read_bytes()
                        for path in (ledger.root / "pools").iterdir()} == queue
                # A live redo runs with the live pool's recorded terms, or not at all.
                running, = [p for p in pool.pools(ledger) if p.state == "running"]
                live = ledger.get_game(running.key)
                for change, code in (({"config": "configs/variant.yaml"}, "REDO_CONFIG_DRIFT"),
                                     ({"certificate_used": None}, "REDO_TERMS_UNKNOWN")):
                    ledger.save_game(live.model_copy(update=change))
                    with pytest.raises(ValueError, match=f"^{code}$"):
                        retry(1, check=True)
                    with pytest.raises(ValueError, match=f"^{code}$"):
                        retry(1)
                    ledger.save_game(live)
                # A source of the published comparison refuses before anything is queued.
                # The receipt names every pool, so the run's own key among them.
                receipt = ledger.root / "score-comparison.json"
                receipt.write_text(json.dumps({
                    "sources": [p.key for p in pool.pools(ledger)], "columns": [["a"], ["b"]],
                    "study": None, "study_effort": None, "digest": ""}))
                receipt.chmod(0o600)
                queue = {path.name: path.read_bytes() for path in (ledger.root / "pools").iterdir()}
                for check in (True, False):
                    with pytest.raises(ValueError, match="^REDO_SOURCE_PUBLISHED$"):
                        retry(1, check=check)
                assert {path.name: path.read_bytes()
                        for path in (ledger.root / "pools").iterdir()} == queue
                receipt.unlink()
                assert retry(1, check=True)["outcome"] == "eligible"
                assert retry(1) == {"outcome": "queued", "ahead": 1, "positions": [1],
                                    "stake": "GOLD", "new_workers": 0}
                with pytest.raises(ValueError, match="RETRY_ALREADY_RECORDED"):
                    retry(1)
            updated, = status_report(ledger, settings, second.clock())["benchmarks"]
            assert updated["games"][0]["state"] == "queued"
            assert updated["games"][0]["previous"][0]["actions"] == 99
            assert updated["model_usd"] == status["model_usd"]
            assert len(updated["games"]) == 3
        second.supervise()
        assert pool.read(ledger, parent.key) == parent
        expected = SEEDS[1:3] + (SEEDS[:1] if held else [])
        assert len(launch.creates()) == 2 and len(launch.transport.starts) == 1 + len(expected)
        assert len(launch.transport.resets) == len(expected)
        tail, = [p for p in pool.pools(ledger) if p.continuation_of]
        if held:
            assert not pool.cleared(ledger.get_game(tail.key).model_spend)
            status, = status_report(ledger, settings, second.clock())["benchmarks"]
            assert status["exposure_usd"] == (2 * held) / 1e6
        assert [run_seed(settings, ledger.root, g) for g in tail.order] == expected
        score, = benchmark_scores(launch.data)
        assert score["state"] == "complete" and score["rows"][0]["planned"] == 3
        if held:
            assert score["rows"][0]["valid"] == 0
            assert ledger.get_game(parent.key) == game
            last = ledger.get_game(tail.order[-1])
            last.seeded_summary = SeededSummary(evidence="native", outcome="WIN", actions=43)
            ledger.save_game(last)
            score, = benchmark_scores(launch.data)
            row, = score["rows"]
            assert score["finished"] == row["planned"] == 3
            assert row["wins"] == row["valid"] == 1
            assert row["mean_actions"] == 43
            assert row["model_usd"] == row["held_usd"] == 0
            assert row["paired_model_usd_per_game_range"] == {"low": 0, "high": 0}
            # Cloud Workers still accounts for every charge and reservation.
            assert status["model_usd"] == (350_000 - held) / 1e6
            assert status["exposure_usd"] == 2 * held / 1e6
            assert status["games"][0]["previous"][0]["actions"] == 99
        assert score["infrastructure_usd"] == round(sum(w.settled_usd for w in ledger.runs()), 6)
        assert all(seed not in str([status, score]) for seed in SEEDS)
        _, refused = manual("d", "1.65", parent.key, skip=1)
        assert refused["reasons"] == ["BENCHMARK_CONTINUATION_INVALID"]
        for hidden in (parent, tail):
            (ledger.root / "score-archive.json").write_text(
                json.dumps({"pools": [hidden.key], "studies": []}))
            assert benchmark_scores(launch.data) == []
            history, = status_report(ledger, settings, second.clock())["benchmarks"]
            assert history["archived"] and len(history["games"]) == 3
        tail.stake = "WHITE"
        tail.record(ledger, second.clock(), "complete")
        with pytest.raises(LedgerDamaged, match="POOL_DAMAGED"):
            benchmark_scores(launch.data)


def test_second_continuation_checks_the_first_pools_deck(monkeypatch, capsys):
    from balatro_horizons.cloud.launch import benchmark
    from balatro_horizons.cloud.seeded import run_start
    from balatro_horizons.cloud.settings import load_settings

    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        manual = partial(manual_batch, launch)
        launch.transport.fail_reset = True
        first, _ = manual("a", "2")
        first.supervise()
        original, = pool.pools(launch.ledger)
        second, _ = manual("b", "2", original.key, skip=1)
        second.supervise()
        prior, = [p for p in pool.pools(launch.ledger) if p.continuation_of]
        launch.transport.fail_reset = False
        settings = load_settings(launch.settings_path)
        _, pair = run_start(settings, launch.ledger.root, original.key)
        read = benchmark.panel_inputs

        def changed_deck(*args, **kwargs):
            inputs, *rest = read(*args, **kwargs)
            inputs[0]["deck"] = "RED" if pair.deck != "RED" else "BLUE"
            return inputs, *rest

        with monkeypatch.context() as patch:
            patch.setattr(benchmark, "panel_inputs", changed_deck)
            _, refused = manual("c", "2", prior.key, skip=2)
            assert refused["reasons"] == ["BENCHMARK_CONTINUATION_INVALID"]
        assert len(launch.creates()) == 2
        final, result = manual("d", "2", prior.key, skip=2)
        assert result["outcome"] == "launched"
        final.supervise()
        assert len(launch.transport.starts) == 3


def test_only_a_sealed_fully_charged_reservation_can_advance(tmp_path):
    from types import SimpleNamespace

    book = SpendBook(tmp_path / "exposed", "g", "gpt", 100, budget=RunBudget(100))
    book.admit("a", 70)
    book.dispatched("a")
    book.expose("a")
    game = SimpleNamespace(game_id="g", model_run=True, model_spend=book.totals())
    assert not pool.charged(book.budget, game)
    book.finalize()
    game.model_spend = book.totals()
    assert pool.charged(book.budget, game)
    assert not pool.cleared(game.model_spend)
    assert book.budget.committed == 70
    for change in ({"open_usd": 0.01}, {"reservation_exceeded": True}, {"exposure_usd": 0.001}):
        game.model_spend = book.totals().model_copy(update=change)
        assert not pool.charged(book.budget, game)
    game.model_spend = book.totals()
    assert not pool.charged(RunBudget(100), game)
    assert not pool.charged(None, game)


@pytest.mark.parametrize("moves, remaining", [(0, 4), (99, 0)])
def test_failed_episode_retires_only_its_worker_after_play_and_copy(monkeypatch, capsys,
                                                                   moves, remaining):
    import json

    class FailedEpisode(Controller):
        def supervise(self):
            # Observe the failure before the peer can claim a third game.
            first, peer = pool.read(self.ledger, self.queue.key).workers
            original = self.transport.run

            def terminal(argv, **kwargs):
                reply = original(argv, **kwargs)
                if f"/games/{self.queue.key}/status.json" in argv[-1]:
                    status = json.loads(reply.stdout)
                    if self.ledger.get(first).state == "provisioning":
                        status.update(state="running", actions=0)
                        del status["evidence_archive"]
                    else:
                        status.update(state="failed", actions=moves)
                    reply.stdout = json.dumps(status).encode()
                return reply

            monkeypatch.setattr(self.transport, "run", terminal)
            assert self.step(first) is None
            assert self.step(first) is None
            assert self.ledger.get_game(self.queue.key).actions_seen == 0
            assert self.step(first) is None
            assert not self.ledger.get(first).live
            assert self.ledger.get(peer).live
            assert self.ledger.get_game(self.queue.key).actions_seen == moves
            super().supervise()

    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        with launch.browser() as client:
            issue(launch, client, VARIANTS, cap="1.50", cap_scope="run")
            launch.controller_class = FailedEpisode
            launch.started("--allow-provider-calls")
            result, = pool.pools(launch.ledger)
            assert len(result.unclaimed()) == remaining
            assert launch.ledger.get(result.workers[0]).games == result.order[:1]
            assert launch.ledger.get_game(result.key).result == "worker_failed:episode"
            assert all(not w.live for w in launch.ledger.runs())


def test_signed_run_budget_replaces_episode_prices_and_stops_future_claims(monkeypatch, capsys):
    class ChargeWorkers(Controller):
        def supervise(self):
            for worker in self.ledger.runs():
                assert self.step(worker.run_id) is None
            first, second = (link.proxy.book for link in self.models.links.values())
            assert first.budget is second.budget is self.queue.budget
            first.admit("a", 1_200_000)
            first.dispatched("a")
            first.measure("a", 1_100_000)
            second.admit("b", 400_000)
            second.dispatched("b")
            second.measure("b", 350_000)
            with pytest.raises(SpendRefused, match="MODEL_RUN_CAP"):
                first.admit("c", 50_001)
            super().supervise()

    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        with launch.browser() as client:
            key = issue(launch, client, VARIANTS, cap="1.50", cap_scope="run")
            terms = launch.view(client, key)["terms"]
            assert terms["count"] == 6 and terms["benchmark"]["cap_scope"] == "run"
            assert terms["benchmark"]["model_reserve_usd"] == 1.5
            launch.controller_class = ChargeWorkers
            launch.started("--allow-provider-calls")
            result, = pool.pools(launch.ledger)
            assert result.state == "stopped" and len(result.unclaimed()) == 4
            status, = client.get("/api/cloud/status").json()["benchmarks"]
            assert (status["cap_scope"], status["model_cap_usd"]) == ("run", 1.5)
            assert (status["model_usd"], status["reason"]) == (1.45, "MODEL_RUN_CAP")
            assert all(not w.live for w in launch.ledger.runs())


def test_only_signed_opted_in_run_caps_within_the_queue_limit(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys, allow_run_cap=True)
    with launch.browser() as client:
        body = {"preset": "fixed", "count": 2, "benchmark": {
            "variants": VARIANTS, "cap_scope": "run", "model_cap": "6"}}
        url = "/api/cloud/launch/benchmark"
        preview = client.post(url, json=body).json()
        assert not preview["refusals"]
        for field, value in [("cap_scope", "game"), ("model_cap", "5")]:
            changed = body["benchmark"] | {field: value}
            assert launch.start(client, preview | body, benchmark=changed).status_code == 409
        for cap in ("0", "0.287075", "6.000001"):
            body["benchmark"]["model_cap"] = cap
            refused = client.post(url, json=body).json()
            assert refused["refusals"] == ["BENCHMARK_MODEL_CAP"]
            assert refused["terms"]["benchmark"]["minimum_cap_usd"] == 0.287076
        assert not launch.clients and not launch.inbox()


def test_run_budget_requires_queue_permission(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as client:
        body = {"preset": "fixed", "count": 1, "benchmark": {
            "variants": VARIANTS, "cap_scope": "run", "model_cap": "1"}}
        assert client.post("/api/cloud/launch/benchmark", json=body).status_code == 400


@pytest.mark.parametrize("action", ["measure", "exposure", "close"])
def test_concurrent_claims_wait_for_settlement_or_close(tmp_path, monkeypatch, action):
    budget = RunBudget(100)
    first = SpendBook(tmp_path / "a", "a", "gpt", 100, budget=budget)
    second = SpendBook(tmp_path / "b", "b", "claude", 100, budget=budget)
    first.admit("1", 80)
    first.dispatched("1")
    waiting = Event()
    wait = budget.changed.wait

    def observe(timeout):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(budget.changed, "wait", observe)
    with ThreadPoolExecutor(1) as workers:
        attempt = workers.submit(second.admit, "2", 60)
        assert waiting.wait(3)
        assert not attempt.done() and not second.spend.attempts
        if action == "measure":
            first.measure("1", 40)
            attempt.result(timeout=3)
            assert (budget.committed, budget.pending) == (40, 60)
            second.release("2")
            assert budget.pending == 0
        elif action == "exposure":
            first.finalize()
            with pytest.raises(SpendRefused, match="MODEL_RUN_CAP"):
                attempt.result(timeout=3)
            assert (budget.committed, budget.pending) == (80, 0)
        else:
            second.close()
            with pytest.raises(SpendRefused, match="MODEL_RUN_CLOSED"):
                attempt.result(timeout=3)
            assert not second.spend.attempts


def test_closed_games_hold_spend_and_excess_stops_other_workers(tmp_path):
    budget = RunBudget(100)
    for run, amount in [("first", 60), ("later", 40)]:
        book = SpendBook(tmp_path / run, run, "model", 100, budget=budget)
        book.admit("one", amount)
        book.dispatched("one")
        book.measure("one", 30 if run == "first" else 41)
        book.finalize()
    assert budget.committed == 71 and not budget.pending
    other = SpendBook(tmp_path / "other", "other", "model", 100, budget=budget)
    with pytest.raises(SpendRefused, match="MODEL_RESERVATION_EXCEEDED"):
        other.admit("attempt", 1)


def test_failed_settlement_cannot_fund_another_worker(tmp_path, monkeypatch):
    from balatro_horizons.cloud import model_spend

    budget = RunBudget(100)
    first = SpendBook(tmp_path / "a", "a", "model", 100, budget=budget)
    second = SpendBook(tmp_path / "b", "b", "model", 100, budget=budget)
    first.admit("one", 80)
    first.dispatched("one")

    def failed_write(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(model_spend, "durable_json", failed_write)
    with pytest.raises(OSError):
        first.measure("one", 10)
    with pytest.raises(SpendRefused, match="MODEL_SPEND_UNAVAILABLE"):
        second.admit("two", 60)
    assert budget.pending == 80 and not second.spend.attempts

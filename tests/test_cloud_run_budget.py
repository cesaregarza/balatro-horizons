"""One signed model budget across parallel games. Only synthetic provider traffic."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import pytest
from test_cloud_pool import deployment, issue

from balatro_horizons.cloud import pool
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.model_spend import RunBudget, SpendBook, SpendRefused

VARIANTS = [{"preset": "luna", "effort": level} for level in ("low", "medium")]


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

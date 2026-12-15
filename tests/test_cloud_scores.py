"""Synthetic ledger fixtures for score arithmetic and the read-only boundary."""

from fastapi.testclient import TestClient
from seeded_support import SEEDS
from test_cloud_pool import setup as launch_pool

from balatro_horizons.api import create_app
from balatro_horizons.cloud import pool
from balatro_horizons.cloud.homecoming import evidence
from balatro_horizons.cloud.ledger import ModelRun, ModelSpend, SeededSummary
from balatro_horizons.cloud.scores import benchmark_scores, mark_frontier, paired_cost
from balatro_horizons.cloud.seeded import seeded_run
from balatro_horizons.storage.journal import Store


def test_scores_pair_only_shared_valid_positions_and_show_coverage(tmp_path):
    cloud, ctl, order = launch_pool(tmp_path, 2, 6)
    ledger = cloud.ledger
    data = ledger.root.parent
    start, = benchmark_scores(data)
    assert start["rows"][0]["planned"] == 6 and start["rows"][0]["win_rate"] is None
    assert start["rows"][0]["paired_model_usd_per_game_range"] is None
    assert start["rows"][0]["on_frontier"] is None
    assert paired_cost([ledger.get_game(order[0])], {0}) == {"low": 0, "high": 0}
    ctl.supervise()
    launch, = pool.pools(ledger)
    launch.queue = "comparison"
    launch.variants = [pool.Agent(preset="sample", agent="sample", model="example",
                                  effort=effort, per_game_cap_usd=1)
                       for effort in ("low", "high")]
    launch.record(ledger, ctl.clock(), "complete")
    # Fabricate the *projection* after import, independently of native gameplay.
    for i, outcome in enumerate(("WIN", "GAME_LOSS", "AGENT_ABORT", "WIN", "WIN", "WIN")):
        game = ledger.get_game(order[i])
        game.model_run = ModelRun(agent="sample", model="example", max_episode_cost_usd=1,
                                  max_batch_cost_usd=6, reasoning_effort=launch.variants[i % 2].effort)
        game.model_spend = ModelSpend(cap_usd=1, measured_usd=0.1, exposure_usd=0,
                                      open_usd=0, paid_calls=2, count_calls=2, final=True)
        game.seeded_summary = SeededSummary(evidence="native", outcome=outcome, ante=i + 1,
                                            actions=10 * i, rounds=None)
        if i >= 4:
            game.model_spend.measured_usd = 0.7  # unpaired, still part of total spend
        if i == 5:
            game.soul_check = "no-soul-v1"  # no marker, so position 3 isn't paired
        ledger.save_game(game)

    assert paired_cost([ledger.get_game(order[0])], {0}, {0: ledger.get_game(order[4])}) == {
        "low": 0.8, "high": 0.8}
    with TestClient(create_app(data, view_only=True)) as client:
        path = "/api/cloud/scores"
        assert client.get(path).status_code == 403
        client.headers.update({"X-BH-Operator": client.get("/api/bootstrap").json()["operator_token"]})
        response = client.get(path)
        private = seeded_run(cloud.settings.seeded_root, game.game_id)
        for secret in [*SEEDS, *order, *launch.workers, str(data), private.seed_ref]:
            assert secret not in response.text
        result, = response.json()
        assert result["paired"] == 2 and result["queue"] == "comparison"
        assert result["infrastructure_usd"] == round(sum(w.settled_usd for w in ledger.runs()), 6)
        low, high = result["rows"]
        assert low["valid"] == 3 and low["win_rate"] == 2 / 3 and low["other_endings"] == 1
        assert low["mean_ante"] == 3 and low["mean_actions"] == 20 and low["mean_rounds"] is None
        assert high["valid"] == 2 and high["win_rate"] == 0.5 and high["game_losses"] == 1
        assert high["paired_wins"] == low["paired_wins"] == 1
        assert low["model_usd"] == high["model_usd"] == 0.9
        assert low["paired_win_rate"] == high["paired_win_rate"] == 0.5
        # Every paired game cleared: the two ends are equal.
        assert low["paired_model_usd_per_game_range"] == {"low": 0.1, "high": 0.1}
        assert high["paired_model_usd_per_game_range"] == {"low": 0.1, "high": 0.1}
        assert low["on_frontier"] and high["on_frontier"]

        # A final spend holding a charge no usage priced: a range, not a withheld column.
        # The high end adds that exposure over the paired positions.
        game = ledger.get_game(order[0])
        game.model_spend.exposure_usd = 0.04
        ledger.save_game(game)
        held = client.get(path).json()[0]["rows"]
        assert held[0]["paired_model_usd_per_game_range"] == {"low": 0.1, "high": 0.12}
        assert held[0]["held_usd"] == 0.04
        # Ranked on the high end: equal wins at a higher worst case is dominated.
        assert [row["on_frontier"] for row in held] == [False, True]
        for change in ({"final": False}, {"open_usd": 0.01}, {"reservation_exceeded": True}):
            game.model_spend = game.model_spend.model_copy(update=change)
            ledger.save_game(game)
            unsettled = client.get(path).json()[0]["rows"][0]
            assert unsettled["paired_model_usd_per_game_range"] is None, change
            assert unsettled["on_frontier"] is None
            game.model_spend = ModelSpend(cap_usd=1, measured_usd=0.1, exposure_usd=0,
                                          open_usd=0, paid_calls=2, count_calls=2, final=True)
            ledger.save_game(game)

        game = ledger.get_game(order[0])
        game.model_spend.final = False
        ledger.save_game(game)
        pending = client.get(path).json()[0]["rows"][0]
        assert pending["paired_model_usd_per_game_range"] is None
        assert pending["on_frontier"] is None
        assert pending["paired_win_rate"] == 0.5
        game.model_spend = None
        ledger.save_game(game)
        assert client.get(path).json()[0]["rows"][0]["on_frontier"] is None

        game = ledger.get_game(order[1])
        game.model_run.reasoning_effort = "low"
        ledger.save_game(game)
        assert client.get(path).json()[0]["paired"] == 1
        pool.location(ledger, launch.key).write_text(SEEDS[0])
        failure = client.get(path)
        assert failure.status_code == 503 and SEEDS[0] not in failure.text


def test_native_import_checks_private_binding_and_eligibility(tmp_path):
    cloud, _, order = launch_pool(tmp_path, 1, 1)
    game = cloud.ledger.get_game(order[0])
    store = Store(tmp_path / "test-store", private=True)
    manifest = {"agent": "heuristic", "evidence_kind": "NATIVE", "evaluation_eligible": True}
    for i, extra in enumerate(({}, {"assistance": True}, {"agent": "other"},
                               {"evaluation_eligible": False}, {"parent_episode_id": "test"})):
        eid = f"{i:032x}"
        store.create(manifest | extra, {"seed": SEEDS[0]}, eid=eid)
        assert evidence(store, eid, game, SEEDS[0]) == ("excluded" if extra else "native")
        assert evidence(store, eid, game, SEEDS[1]) == "excluded"

    game.model_run = ModelRun(agent="sample", model="example", reasoning_effort="high",
                              max_episode_cost_usd=1, max_batch_cost_usd=1)
    for i, level in enumerate(("high", "low"), 10):
        eid = f"{i:032x}"
        config = {"models": {"sample": {"model": "example", "settings": {"reasoning_effort": level}}}}
        store.create(manifest | {"agent": "sample", "config": config}, {"seed": SEEDS[0]}, eid=eid)
        assert evidence(store, eid, game, SEEDS[0]) == ("native" if level == "high" else "excluded")


def test_pareto_front_handles_ties_and_strict_dominance_without_reordering_agents():
    points = [(0.6, 2), (0.4, 3), (0.2, 2), (0, 0), (0.4, 4), (0.4, 4),
              (0.6, 4), (0.8, 5), (None, 7)]
    rows = [{"paired_model_usd_per_game_range": None if cost is None else
             {"low": cost, "high": cost}, "paired_wins": wins, "on_frontier": None}
            for cost, wins in points]
    mark_frontier(rows)
    assert [r["on_frontier"] for r in rows] == [
        False, False, True, True, True, True, False, True, None]


def test_the_front_ranks_overlapping_ranges_on_their_high_end():
    # A's measured cost is lower, but its held charges could make it the dearer of the two.
    a = {"paired_model_usd_per_game_range": {"low": 0.1, "high": 0.5}, "paired_wins": 3,
         "on_frontier": None}
    b = {"paired_model_usd_per_game_range": {"low": 0.2, "high": 0.3}, "paired_wins": 3,
         "on_frontier": None}
    c = {"paired_model_usd_per_game_range": {"low": 0.4, "high": 0.45}, "paired_wins": 4,
         "on_frontier": None}
    mark_frontier([a, b, c])
    assert (a["on_frontier"], b["on_frontier"], c["on_frontier"]) == (False, True, True)

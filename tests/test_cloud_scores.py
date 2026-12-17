"""Synthetic ledger fixtures for score arithmetic and the read-only boundary."""

import json
from threading import Event, current_thread

from cloud_support import EPISODE_ID, packed, store_members
from fastapi.testclient import TestClient
from seeded_support import SEEDS
from test_cloud_pool import setup as launch_pool

from balatro_horizons.api import create_app
from balatro_horizons.cloud import homecoming, pool
from balatro_horizons.cloud.homecoming import evidence
from balatro_horizons.cloud.ledger import ModelRun, ModelSpend, SeededSummary
from balatro_horizons.cloud.scores import benchmark_scores, mark_frontier, paired_cost
from balatro_horizons.cloud.seeded import seeded_run
from balatro_horizons.cloud.status import status_report
from balatro_horizons.storage.journal import Store


def test_live_score_on_a_reused_worker_before_teardown(tmp_path, monkeypatch):
    cloud, ctl, names = launch_pool(tmp_path, 1, 2)
    # Synthetic archive with the shape of eligible evidence for only the first seed.
    store = Store(tmp_path / "fixture", private=True)
    store.create({"agent": "heuristic", "evidence_kind": "NATIVE", "evaluation_eligible": True},
                 {"seed": SEEDS[0]}, eid=EPISODE_ID)
    store.append(EPISODE_ID, "observation", {"observation_id": 1})
    store.finish(EPISODE_ID, {"episode_id": EPISODE_ID, "outcome": "WIN",
                              "reason": "VERIFIED_ENGINE_TERMINAL"})
    cloud.transport.evidence = packed(store_members(tmp_path / "fixture"))
    imported = Event()
    verify, sleep = ctl.home.import_run, ctl.sleep
    live = []

    def notify(game):
        verify(game)
        if game.game_id == names[0]:
            imported.set()

    def observe(seconds):
        game = cloud.ledger.get_game(names[1])
        if game and game.state == "playing" and not live:
            assert imported.wait(5)
            scores, = benchmark_scores(cloud.ledger.root.parent)
            status, = status_report(cloud.ledger, cloud.settings, ctl.clock())["benchmarks"]
            assert scores["playing"] == status["live"] == 1
            assert scores["state"] == "running" and scores["infrastructure_usd"] is None
            assert scores["rows"][0]["wins"] == 1 and status["games"][0]["scored"]
            assert not any(seed in json.dumps([scores, status]) for seed in SEEDS[:2])
            live.append(scores["positions"][0])
        sleep(seconds)

    monkeypatch.setattr(ctl.home, "import_run", notify)
    monkeypatch.setattr(ctl, "sleep", observe)
    ctl.supervise()
    final, = benchmark_scores(cloud.ledger.root.parent)
    assert live == final["positions"][:1]
    assert final["rows"][0]["valid"] == 1  # The same archive on another seed is excluded.


def test_slow_verification_never_holds_a_worker_or_erases_cleanup(tmp_path, monkeypatch):
    cloud, ctl, names = launch_pool(tmp_path, 1, 2)
    importing, settled = Event(), Event()
    original, teardown = homecoming.import_store, ctl.resolver.tear_down
    seen = []

    def blocked(path, root, name, *args, **kwargs):
        if name == names[0]:
            importing.set()
            seen.append(settled.wait(5))
        return original(path, root, name, *args, **kwargs)

    def finish(worker, reason):
        assert importing.wait(5)
        ended = teardown(worker, reason)
        settled.set()
        return ended

    monkeypatch.setattr(homecoming, "import_store", blocked)
    monkeypatch.setattr(ctl.resolver, "tear_down", finish)
    ctl.supervise()
    assert seen == [True]
    run = seeded_run(cloud.settings.seeded_root, names[0])
    assert run.attempt and run.files_gone and run.episode


def test_failed_live_import_is_recovered_at_idle(tmp_path, monkeypatch):
    cloud, ctl, names = launch_pool(tmp_path, 1, 2)
    original = ctl.home.import_run
    supervisor = current_thread()
    live = []

    def defer_once(game):
        if game.game_id == names[0]:
            live.append(current_thread() is not supervisor)
            if len(live) == 1:
                raise OSError("temporary")
        original(game)

    monkeypatch.setattr(ctl.home, "import_run", defer_once)
    ctl.supervise()
    assert live == [True, False]
    assert all(cloud.ledger.get_game(name).store_import == "imported" for name in names)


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
            game.model_spend.measured_usd = 0.7  # unpaired, scored only for low
        if i == 5:
            game.soul_check = "no-soul-v1"  # no marker, so position 3 isn't paired
        ledger.save_game(game)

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
        assert low["model_usd"] == 0.9 and high["model_usd"] == 0.2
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


GAME_FIELDS = {"state", "result", "ending", "ante", "rounds", "actions", "model_usd", "held_usd",
               "settled", "play_seconds"}


def per_game_launch(tmp_path):
    """A two-agent launch over four positions, seed-major, built straight from records: a
    win and a loss holding a charge; an agent stop and a replay of a failed worker; a failed
    worker no one replayed and a game in play; then one assigned and one not yet claimed."""
    from datetime import UTC, datetime

    from balatro_horizons.cloud.ledger import GameRecord, Ledger

    ledger = Ledger(tmp_path / "cloud")
    variants = [pool.Agent(preset="sample", agent="sample", model="example", effort=effort,
                           per_game_cap_usd=1) for effort in ("low", "high")]
    started = datetime(2030, 1, 1, tzinfo=UTC)

    def game(name, effort, state="ended", outcome=None, ante=None, rounds=None, actions=None,
             measured=0.0, held=0.0, result="succeeded", evidence="native"):
        record = GameRecord(game_id=name, worker_id="worker-1", state=state, result=result,
                            start_sent_at=None if state == "assigned" else started,
                            classification="seeded", store_import="imported",
                            model_run=ModelRun(agent="sample", model="example",
                                               reasoning_effort=effort, max_episode_cost_usd=1,
                                               max_batch_cost_usd=8))
        # Nothing is reserved before a game starts, so an assigned game has no spend record.
        if state != "assigned":
            record.model_spend = ModelSpend(cap_usd=1, measured_usd=measured, exposure_usd=held,
                                            open_usd=0, paid_calls=1, count_calls=1,
                                            final=state == "ended")
        if outcome:
            record.seeded_summary = SeededSummary(evidence=evidence, outcome=outcome, ante=ante,
                                                  rounds=rounds, actions=actions)
        return record

    games = [
        game("game-1", "low", outcome="WIN", ante=8, rounds=24, actions=300, measured=0.2),
        game("game-2", "high", outcome="GAME_LOSS", ante=4, rounds=11, actions=90, measured=0.1,
             held=0.02),
        game("game-3", "low", outcome="AGENT_ABORT", ante=2, rounds=5, actions=40, measured=0.05),
        game("game-4", "high", outcome="INFRASTRUCTURE_FAILURE", ante=1, actions=12,
             measured=0.04, held=0.01, result="worker_failed:episode"),
        game("game-5", "low", result="worker_failed:episode", measured=0.03),
        game("game-6", "high", state="playing", result=None, measured=0.01),
        game("game-7", "low", state="assigned", result=None),
        game("replay-4", "high", outcome="WIN", ante=8, rounds=25, actions=310, measured=0.3),
    ]
    # The import confirmed game-4 failed for infrastructure, so its replay takes the position.
    games[3].results_copy = "copied"
    at = datetime(2030, 1, 1, tzinfo=UTC)
    order = [f"game-{n}" for n in range(1, 9)]
    view = pool.Pool(order=order, workers=["worker-1"], state="running", model_cap_usd=8,
                     worker_reserve_usd=1, queue="paired", stake="GOLD", variants=variants,
                     history=[pool.Event(at=at, action="create"),
                              pool.Event(at=at, action="retry", game="replay-4", reason="4")])
    return ledger, view, {g.game_id: g for g in games}


def test_each_position_lists_every_agents_game_from_the_ledger_once(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    result = compare(ledger, view, games, {})
    ended = {"state": "ended", "settled": True, "play_seconds": None}
    assert result["positions"] == [
        {"position": 1, "games": [
            ended | {"result": "win", "ending": None, "ante": 8, "rounds": 24, "actions": 300,
                     "model_usd": 0.2, "held_usd": 0},
            ended | {"result": "game_loss", "ending": None, "ante": 4, "rounds": 11,
                     "actions": 90, "model_usd": 0.1, "held_usd": 0.02}]},
        {"position": 2, "games": [
            ended | {"result": "other", "ending": "AGENT_ABORT", "ante": 2, "rounds": 5,
                     "actions": 40, "model_usd": 0.05, "held_usd": 0},
            # A replacement looks exactly like an ordinary game.
            ended | {"result": "win", "ending": None, "ante": 8, "rounds": 25,
                     "actions": 310, "model_usd": 0.3, "held_usd": 0}]},
        {"position": 3, "games": [
            ended | {"result": "not_scored", "ending": "worker_failed:episode", "ante": None,
                     "rounds": None, "actions": None, "model_usd": 0.03, "held_usd": 0},
            {"state": "playing", "result": None, "ending": None, "ante": None, "rounds": None,
             "actions": None, "model_usd": 0.01, "held_usd": 0, "settled": False,
             "play_seconds": None}]},
        {"position": 4, "games": [
            {"state": "queued", "result": None, "ending": None, "ante": None, "rounds": None,
             "actions": None, "model_usd": None, "held_usd": None, "settled": False,
             "play_seconds": None},
            {"state": "queued", "result": None, "ending": None, "ante": None, "rounds": None,
             "actions": None, "model_usd": None, "held_usd": None, "settled": False,
             "play_seconds": None}]},
    ]
    # The cards read the same games: the replay's position counts once.
    assert [row["valid"] for row in result["rows"]] == [2, 2]


def test_play_time_uses_each_scored_episode_once_on_a_reused_worker(tmp_path):
    from datetime import timedelta

    from balatro_horizons.cloud.ledger import WorkerStatus
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    for index, (name, minutes) in enumerate([
        ("game-2", 20), ("game-4", 100), ("game-5", 200), ("game-6", 300), ("replay-4", 80),
    ]):
        game = games[name]
        start = game.start_sent_at + timedelta(hours=index * 6, minutes=5)
        game.worker_status = WorkerStatus(
            stage="episode", state="finished", started_at={"episode": start},
            finished_at=start + timedelta(minutes=minutes))
    result = compare(ledger, view, games, {})
    low, high = result["rows"]
    assert high["timed_games"] == high["valid"] == 2
    assert high["median_play_seconds"] == 50 * 60 and high["longest_play_seconds"] == 80 * 60
    assert low["timed_games"] == 0 and low["valid"] == 2
    assert low["median_play_seconds"] is low["longest_play_seconds"] is None
    assert [[g["play_seconds"] for g in p["games"]] for p in result["positions"]] == [
        [None, 1200], [None, 4800], [None, None], [None, None]]
    assert "2030-" not in json.dumps(result["positions"])


def test_incomplete_or_reversed_clock_never_changes_the_score(tmp_path):
    from datetime import timedelta

    from balatro_horizons.cloud.ledger import WorkerStatus
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    start = games["game-1"].start_sent_at
    good = WorkerStatus(stage="episode", state="finished", started_at={"episode": start},
                        finished_at=start + timedelta(seconds=42))
    games["game-1"].worker_status = good
    for change in ({"finished_at": None}, {"started_at": {}}, {"stage": "reset"},
                   {"finished_at": start}, {"finished_at": start - timedelta(seconds=1)},
                   {"state": "running"}, {"state": "failed"}):
        games["game-3"].worker_status = good.model_copy(update=change)
        result = compare(ledger, view, games, {})
        low = result["rows"][0]
        assert low["timed_games"] == 1 and low["valid"] == 2
        assert low["median_play_seconds"] == low["longest_play_seconds"] == 42
        assert result["positions"][1]["games"][0]["play_seconds"] is None


def test_restart_scores_like_a_clean_game_even_with_held_charges(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    result = compare(ledger, view, games, {})
    row = result["rows"][1]
    assert row["model_usd"] == 0.4 and row["held_usd"] == 0.02
    assert row["paired_model_usd_per_game_range"] == {"low": 0.2, "high": 0.21}
    assert row["win_rate"] == 0.5 and row["mean_actions"] == 200
    clean = view.model_copy(update={"history": view.history[:1]})
    assert compare(ledger, clean, {**games, "game-4": games["replay-4"]}, {}) == result
    # An unclaimed replacement must not fall back to the DNF or its spend.
    del games["replay-4"]
    queued = compare(ledger, view, games, {})
    assert queued["positions"][1]["games"][1]["state"] == "queued"
    assert queued["rows"][1]["valid"] == 1 and queued["rows"][1]["model_usd"] == 0.1


def test_resumed_game_counts_its_played_prefix_once_without_charging_it_again(tmp_path):
    from datetime import timedelta

    from balatro_horizons.cloud.ledger import Replayed, WorkerStatus
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    game = games["replay-4"]
    spend = game.model_spend.model_copy(deep=True)
    game.replayed = Replayed(actions=12, measured=100_000, held=20_000, seconds=600,
                             replay_seconds=20)
    game.worker_status = WorkerStatus(
        stage="episode", state="finished", started_at={"episode": game.start_sent_at},
        finished_at=game.start_sent_at + timedelta(minutes=3))
    result = compare(ledger, view, games, {})
    row = result["rows"][1]
    assert row["model_usd"] == 0.5 and row["held_usd"] == 0.04
    assert row["paired_model_usd_per_game_range"] == {"low": 0.25, "high": 0.27}
    entry = result["positions"][1]["games"][1]
    assert entry["play_seconds"] == row["median_play_seconds"] == 760
    assert entry["model_usd"] == 0.4 and game.model_spend == spend


def test_per_game_entries_hold_only_the_listed_fields_and_no_identifier(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    result = compare(ledger, view, games, {})
    for entry in result["positions"]:
        assert set(entry) == {"position", "games"}
        for each in entry["games"]:
            assert set(each) == GAME_FIELDS
    shown = json.dumps(result["positions"])
    for name in [*games, "worker-1", "GOLD", str(ledger.root)]:
        assert name not in shown


def test_a_replacement_uses_its_own_settlement_once_the_failure_it_replaces_is_closed(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    games["game-1"].model_spend.reservation_exceeded = True
    games["game-3"].model_run = games["game-3"].model_spend = None  # a heuristic: no charge
    first, second, *_ = compare(ledger, view, games, {})["positions"]
    assert [g["settled"] for g in first["games"] + second["games"]] == [False, True, True, True]
    assert second["games"][1]["result"] == "win"
    # Until its charge closes, the failed attempt could still bill, so nothing replaces it.
    games["game-4"].model_spend.open_usd = 0.01
    _, second, *_ = compare(ledger, view, games, {})["positions"]
    assert (second["games"][1]["result"], second["games"][1]["settled"]) == ("not_scored", False)


def test_a_position_that_never_started_is_queued_only_while_the_launch_can_start_it(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    unstarted = {"result": None, "ending": None, "ante": None, "rounds": None, "actions": None,
                 "settled": False, "play_seconds": None}
    # Still running: the assigned game and the unclaimed slot will be played.
    queued = compare(ledger, view, games, {})["positions"][3]["games"]
    assert [g["state"] for g in queued] == ["queued", "queued"]
    for closed in ("draining", "stopped", "complete"):
        view.state = closed
        never = compare(ledger, view, games, {})["positions"][3]["games"]
        # Final and unplayed: not run and not scored, with no ending or charge made up for it.
        assert never[0] == unstarted | {"state": "not_run", "result": "not_scored",
                                        "model_usd": None, "held_usd": None}, closed
        assert never[1] == unstarted | {"state": "not_run", "result": "not_scored",
                                        "model_usd": None, "held_usd": None}, closed


def test_a_game_that_ended_before_it_started_is_not_run_under_its_own_reason(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    reset = games["game-5"]
    # It never started, so nothing was reserved for it either.
    reset.result, reset.start_sent_at, reset.model_spend = "worker_reset_failed", None, None
    entry = compare(ledger, view, games, {})["positions"][2]["games"][0]
    assert (entry["state"], entry["result"], entry["ending"]) == (
        "not_run", "not_scored", "worker_reset_failed")


def test_an_ending_that_isnt_a_lowercase_code_is_never_shown(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    games["game-5"].result = "ABCD1234 free text"
    entry = compare(ledger, view, games, {})["positions"][2]["games"][0]
    assert entry["ending"] == "unknown"


def test_a_game_awaiting_import_is_not_yet_judged(tmp_path):
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    copied = games["game-5"]
    copied.results_copy, copied.store_import, copied.result = "copied", None, "succeeded"
    entry = compare(ledger, view, games, {})["positions"][2]["games"][0]
    assert (entry["state"], entry["result"], entry["ending"]) == ("awaiting_import", None, None)


def panel_launches(tmp_path):
    """One launch over three positions, then a second on the same games: a copy of the
    first's private records under the second launch's names, so nothing new is played."""
    from datetime import timedelta

    import yaml

    from balatro_horizons.cloud.pool import Event, Pool, location

    cloud, ctl, order = launch_pool(tmp_path, 1, 3)
    ledger = cloud.ledger
    first, = pool.pools(ledger)
    first.variants = [pool.Agent(preset="sample", agent="sample", model="example", effort="low",
                                 per_game_cap_usd=1)]
    first.stake = "GOLD"
    first.record(ledger, ctl.clock(), "complete")
    root = cloud.settings.seeded_root
    names = [f"again-{n}" for n in range(3)]
    for old, new in zip(order, names, strict=True):
        record = seeded_run(root, old).model_copy(update={"run_id": new})
        (root / "runs" / f"{new}.json").write_text(record.model_dump_json())
    later = first.history[0].at + timedelta(days=1)
    second = Pool(order=names, workers=["again-worker"], state="complete", model_cap_usd=3,
                  worker_reserve_usd=1, variants=first.variants, stake="GOLD",
                  history=[Event(at=later, action="create")])
    location(ledger, second.key).write_text(second.model_dump_json())
    settings = tmp_path / "cloud.yaml"
    settings.write_text(yaml.safe_dump(cloud.settings.model_dump(mode="json")))
    return cloud, ledger, order, names, second, settings


def groups(data, settings):
    return {run["created_at"]: run["group"] for run in benchmark_scores(data, settings)}


def test_two_launches_on_one_panel_and_stake_group_under_the_first_launch(tmp_path, monkeypatch):
    from balatro_horizons.cloud import scores

    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    reads = []
    monkeypatch.setattr(scores, "seeded_run", lambda *args: reads.append(args) or seeded_run(*args))
    found = groups(ledger.root.parent, settings)
    first_at = min(found)
    assert list(found.values()) == [
        {"label": first_at, "stake": "GOLD", "games": 3, "verified": True}] * 2
    # Each launch's records are read once per process, however often the page asks.
    assert len(reads) == 6
    assert groups(ledger.root.parent, settings) == found and len(reads) == 6


def test_a_changed_position_or_another_stake_splits_the_group(tmp_path):
    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    root = cloud.settings.seeded_root
    one, two = (root / "runs" / f"{names[i]}.json" for i in (0, 1))
    a, b = seeded_run(root, names[0]), seeded_run(root, names[1])
    one.write_text(a.model_copy(update={"seed_ref": b.seed_ref}).model_dump_json())
    two.write_text(b.model_copy(update={"seed_ref": a.seed_ref}).model_dump_json())
    found = groups(ledger.root.parent, settings)
    assert sorted(group["label"] for group in found.values()) == sorted(found)
    assert all(group["verified"] for group in found.values())



def test_another_stake_on_the_same_games_is_its_own_group(tmp_path):
    from balatro_horizons.cloud.pool import location

    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    second.stake = "BLUE"
    location(ledger, second.key).write_text(second.model_dump_json())
    found = groups(ledger.root.parent, settings)
    assert sorted(group["label"] for group in found.values()) == sorted(found)
    assert {group["stake"] for group in found.values()} == {"GOLD", "BLUE"}


def test_an_unreadable_root_or_no_settings_leaves_each_launch_ungrouped_and_answers(tmp_path):
    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    data = ledger.root.parent
    for run_at, group in groups(data, None).items():
        assert group == {"label": run_at, "stake": "GOLD", "games": 3, "verified": False}
    (cloud.settings.seeded_root / "runs" / f"{names[1]}.json").unlink()
    found = groups(data, settings)
    assert [group["verified"] for group in found.values()] == [False, True]
    settings.write_text("seeded_root: [unclosed")
    assert not any(group["verified"] for group in groups(data, settings).values())
    with TestClient(create_app(data, view_only=True, cloud_config=settings)) as client:
        client.headers.update({"X-BH-Operator": client.get("/api/bootstrap").json()["operator_token"]})
        response = client.get("/api/cloud/scores")
        assert response.status_code == 200 and len(response.json()) == 2


def tree(root):
    """Every path under a root with its size and modification time."""
    return {(str(path), path.stat().st_size, path.stat().st_mtime_ns) for path in root.rglob("*")}


def test_a_root_without_its_marker_leaves_launches_ungrouped_and_writes_nothing(tmp_path):
    from balatro_horizons.storage.private import ROOT_MARKER

    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    root = cloud.settings.seeded_root
    (root / ROOT_MARKER).unlink()
    before = tree(root)
    assert not any(group["verified"] for group in groups(ledger.root.parent, settings).values())
    assert tree(root) == before and not (root / ROOT_MARKER).exists()


def test_a_group_is_kept_only_while_the_configured_root_still_verifies(tmp_path):
    import yaml

    from balatro_horizons.cloud.seeded import confirm_marker

    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    data = ledger.root.parent
    assert all(group["verified"] for group in groups(data, settings).values())
    values = cloud.settings.model_dump(mode="json")
    # Pointed elsewhere without a restart: a missing root, then a safe one with no bindings.
    other = tmp_path / "other-private"
    for elsewhere in (tmp_path / "missing", other):
        if elsewhere == other:
            other.mkdir(mode=0o700)
            other.chmod(0o700)
            confirm_marker(other)
        settings.write_text(yaml.safe_dump(values | {"seeded_root": str(elsewhere)}))
        assert not any(group["verified"] for group in groups(data, settings).values()), elsewhere
    settings.write_text(yaml.safe_dump(values))
    assert all(group["verified"] for group in groups(data, settings).values())


def test_the_grouped_response_holds_no_seed_binding_or_panel_digest(tmp_path):
    cloud, ledger, order, names, second, settings = panel_launches(tmp_path)
    data = ledger.root.parent
    with TestClient(create_app(data, view_only=True, cloud_config=settings)) as client:
        client.headers.update({"X-BH-Operator": client.get("/api/bootstrap").json()["operator_token"]})
        response = client.get("/api/cloud/scores")
    assert all(run["group"]["verified"] for run in response.json())
    root = cloud.settings.seeded_root
    records = [seeded_run(root, name) for name in [*order, *names]]
    refs = [r.seed_ref for r in records]
    decks = [r.configuration.deck for r in records if r.configuration]
    from balatro_horizons.cloud.scores import panel_key

    digests = [panel_key(cloud.settings, ledger.root, view) for view in pool.pools(ledger)]
    assert len(set(digests)) == 1 and None not in digests
    for secret in [*SEEDS, *refs, *decks, *digests, *order, *names, str(root), str(settings)]:
        assert secret not in response.text


def test_an_imported_result_from_before_start_timestamps_reads_as_played(tmp_path):
    """Some imported games predate the start timestamp. Their result shows as played, in
    the state and in the finished count, and nothing is written to their records."""
    from balatro_horizons.cloud.scores import compare

    ledger, view, games = per_game_launch(tmp_path)
    before = compare(ledger, view, games, {})
    loss = games["game-2"]
    loss.start_sent_at = None
    record = loss.model_dump_json()
    result = compare(ledger, view, games, {})
    entry = result["positions"][0]["games"][1]
    assert (entry["state"], entry["result"], entry["ante"]) == ("ended", "game_loss", 4)
    assert result["finished"] == before["finished"]
    assert loss.model_dump_json() == record
    # A worker failure with no timestamp still spent money, so it was played, and is unscored.
    failed = games["game-5"]
    failed.start_sent_at = None
    entry = compare(ledger, view, games, {})["positions"][2]["games"][0]
    assert (entry["state"], entry["result"], entry["model_usd"]) == ("ended", "not_scored", 0.03)
    # With no timestamp, no spend record and no import, it was never played.
    failed.model_spend, failed.store_import = None, None
    entry = compare(ledger, view, games, {})["positions"][2]["games"][0]
    assert entry["state"] == "not_run"

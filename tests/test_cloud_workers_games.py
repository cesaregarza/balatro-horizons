"""Workers and games. A worker's record owns the machine and the money; its game's record owns
what the game plays and how it ended. These tests pin each record's deadline, the order of
their writes, what a crash between two writes leaves, the hold on a worker whose game can't
be read, and records in the shape before workers."""

import hashlib
import json
import math
import threading
from concurrent.futures import wait
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cloud_support import Cloud, cloud_settings, worker_invocations
from pydantic import ValidationError
from seeded_support import private_record
from test_cloud_alert import AlertTimer
from test_cloud_clear_unmatched import clear, gone_by_hand, watched, watched_owner_only
from test_cloud_play import finishes
from test_cloud_seeded_played import CLEAN, attempt, reads, running, spend_of, status
from worker_support import START

from balatro_horizons.cli.cloud import sealed_spend
from balatro_horizons.cloud import games, install, teardown
from balatro_horizons.cloud import played as played_module
from balatro_horizons.cloud import reconcile as reconcile_module
from balatro_horizons.cloud.access import Bundle
from balatro_horizons.cloud.launch.launcher import Launcher
from balatro_horizons.cloud.ledger import (
    GAME_FIELDS,
    GameRecord,
    Harness,
    LedgerBusy,
    LedgerDamaged,
    ModelRun,
    RunRecord,
    WorkerStatus,
)
from balatro_horizons.cloud.model_run import cap_micro_usd
from balatro_horizons.cloud.model_spend import SpendBook, read_spend, spend_path
from balatro_horizons.cloud.played import judgment
from balatro_horizons.cloud.seeded import SeededRun
from balatro_horizons.cloud.status import status_report
from balatro_horizons.cloud.worker import worker

HOURS = 3600
GAME_HOURS = timedelta(hours=2)


@pytest.fixture
def long_lived(tmp_path):
    """A cloud whose workers live four hours, twice a game's two."""
    return Cloud(tmp_path / "long", settings=cloud_settings(max_worker_hours=4))


def settled_tick(controller):
    controller.tick()
    wait(list(controller.steps.values()))
    controller.collect()


def until_live_ends(cloud, controller, run_id="r1"):
    for _ in range(5):
        settled_tick(controller)
        if not cloud.ledger.get(run_id).live:
            return


def raw(cloud, *parts):
    return cloud.root.joinpath(*parts).read_bytes()


def worker_record(cloud, run_id="r1", state="running", games_=None, **fields):
    """A worker as some process left it, created two hours ago and due now."""
    now = cloud.clock()
    record = RunRecord(run_id=run_id, state=state, games=games_,
                       created_at=now - timedelta(hours=2), deadline=now,
                       reserved_usd=cloud.settings.worst_case_usd, **fields)
    record.move(state, now)
    cloud.ledger.save(record)
    return record


# Settings


def test_settings_without_worker_hours_reserve_and_end_a_worker_as_a_run_did(cloud):
    settings = cloud_settings()
    assert settings.max_worker_hours is None
    assert settings.worker_hours == settings.max_run_hours == 2
    assert settings.worst_case_usd == pytest.approx(2 * settings.hourly_price_usd)
    cloud.launched()
    worker_, game = cloud.ledger.get("r1"), cloud.game()
    assert worker_.reserved_usd == pytest.approx(settings.worst_case_usd)
    assert worker_.deadline == worker_.created_at + GAME_HOURS
    # The game's two hours from its start would pass its worker's deadline.
    assert game.deadline == worker_.deadline


def test_worker_hours_set_the_reservation_and_the_worker_deadline_and_a_game_keeps_its_own(
        long_lived):
    assert long_lived.settings.worst_case_usd == pytest.approx(
        4 * long_lived.settings.hourly_price_usd)
    long_lived.launched()
    worker_, game = long_lived.ledger.get("r1"), long_lived.game()
    assert worker_.reserved_usd == pytest.approx(long_lived.settings.worst_case_usd)
    assert worker_.deadline == worker_.created_at + timedelta(hours=4)
    assert game.deadline == game.start_sent_at + GAME_HOURS < worker_.deadline


def test_worker_hours_below_a_games_hours_are_refused():
    with pytest.raises(ValidationError, match="WORKER_HOURS_BELOW_RUN_HOURS"):
        cloud_settings(max_worker_hours=1)


# A worker the controller no longer supervises


def test_reconcile_leaves_a_worker_whose_game_ended_until_its_own_deadline(long_lived):
    cloud = long_lived
    cloud.launched()
    # The game ended; the controller stopped before its worker's teardown began.
    games.end(cloud.ledger, cloud.game(), "store_not_imported", cloud.clock())
    worker_ = cloud.ledger.get("r1")
    cloud.clock.advance((cloud.game().deadline - cloud.clock()).total_seconds() + 1)
    assert cloud.reconcile()["runs"] == []
    assert cloud.ledger.get("r1").state == "running" and cloud.owned_ids("r1")
    cloud.clock.advance((worker_.deadline - cloud.clock()).total_seconds())
    cloud.reconcile()
    torn = cloud.ledger.get("r1")
    assert (torn.state, torn.teardown_reason) == ("torn_down", "worker_deadline")
    assert torn.settled_usd is not None and cloud.owned_ids("r1") == []
    assert cloud.game().result == "store_not_imported"
    settled = raw(cloud, "runs", "r1.json"), raw(cloud, "games", "r1.json")
    cloud.reconcile()
    assert (raw(cloud, "runs", "r1.json"), raw(cloud, "games", "r1.json")) == settled


def test_reconcile_ends_a_cancelled_workers_unended_game_as_cancelled(cloud):
    cloud.launched()
    worker_ = cloud.ledger.get("r1")
    worker_.cancel_requested = True
    cloud.ledger.save(worker_)
    cloud.reconcile()
    cloud.assert_torn_down("r1", "cancelled")


# The start and a stop


def test_the_start_is_recorded_under_the_run_lock_before_it_is_sent(long_lived):
    cloud, seen = long_lived, []

    def at_start(run_id, step):
        if step == "start":
            game = cloud.game(run_id)
            try:
                with cloud.ledger.run_lock(run_id):
                    held = False
            except LedgerBusy:
                held = True
            seen.append((game.state, game.start_sent_at is not None, held))

    cloud.transport.on_call = at_start
    cloud.launched()
    assert seen == [("started", True, True)]


def test_the_start_runs_the_game_to_its_limit_and_its_unit_to_the_worker_deadline(long_lived):
    cloud, sent_at = long_lived, []

    def at_start(run_id, step):
        if step == "start":
            sent_at.append(cloud.clock())

    cloud.transport.on_call = at_start
    cloud.launched()
    worker_, game = cloud.ledger.get("r1"), cloud.game()
    [command] = [call[1][-1] for call in cloud.transport.calls if call[0] == "start"]
    outer, _, played = worker_invocations(command)
    assert worker.parse_job(played[1:]).deadline == game.deadline
    seconds = math.floor((worker_.deadline - sent_at[0]).total_seconds())
    assert f"--property=RuntimeMaxSec={seconds}" in outer
    assert seconds > (game.deadline - sent_at[0]).total_seconds()


def test_the_controller_ends_a_game_at_its_limit_before_its_worker_deadline(long_lived):
    cloud = long_lived
    controller = cloud.launched()
    cloud.clock.advance((cloud.game().deadline - cloud.clock()).total_seconds())
    settled_tick(controller)
    assert cloud.clock() < cloud.ledger.get("r1").deadline
    cloud.assert_torn_down("r1", "deadline")


def test_a_stop_that_takes_the_run_first_sends_no_start(cloud):
    controller = cloud.controller()
    assert controller.launch("r1")["outcome"] == "launched"
    controller.cancel("r1")
    until_live_ends(cloud, controller)
    assert "start" not in cloud.transport.steps()
    assert cloud.game().start_sent_at is None
    cloud.assert_torn_down("r1", "cancelled")


def test_a_stop_that_waits_on_the_start_ends_a_started_game(cloud):
    stops = []

    def at_start(run_id, step):
        if step == "start" and not stops:
            stop = threading.Thread(target=cloud.restarted().cancel, args=(run_id,))
            stop.start()
            stops.append(stop)

    cloud.transport.on_call = at_start
    controller = cloud.controller()
    assert controller.launch("r1")["outcome"] == "launched"
    settled_tick(controller)
    stops[0].join(30)
    assert not stops[0].is_alive()
    sent = cloud.game().start_sent_at
    assert sent is not None and cloud.ledger.get("r1").cancel_requested
    until_live_ends(cloud, controller)
    cloud.assert_torn_down("r1", "cancelled")
    assert cloud.game().start_sent_at == sent
    assert [entry.state for entry in cloud.game().history] == ["assigned", "started", "ended"]


# A crash between two writes


def test_a_game_with_no_worker_is_not_admitted_ends_refused_and_holds_nothing(cloud):
    games.assign(cloud.ledger, "r2", "r2", cloud.clock())
    report = status_report(cloud.ledger, cloud.settings, cloud.clock())
    assert (report["runs"], report["not_admitted"], report["launches"]) == (
        [], ["r2"], "ALLOWED")
    controller = cloud.controller()
    refusal = controller.launch("r2")
    assert (refusal["outcome"], refusal["reasons"]) == ("refused", ["RUN_ID_EXISTS"])
    cloud.reconcile()
    game = cloud.ledger.get_game("r2")
    assert (game.state, game.result) == ("ended", "refused")
    assert cloud.provider.deleted() == [] and cloud.ledger.get("r2") is None
    assert status_report(cloud.ledger, cloud.settings, cloud.clock())["not_admitted"] == ["r2"]
    assert controller.launch("r3")["outcome"] == "launched"


@pytest.mark.parametrize("state", ["started", "playing"])
def test_a_game_past_its_admission_with_no_worker_is_held_by_every_pass(cloud, state):
    game = games.assign(cloud.ledger, "g9", "w9", cloud.clock())
    games.start(cloud.ledger, cloud.settings,
                SimpleNamespace(deadline=cloud.clock() + timedelta(hours=4)), game, cloud.clock())
    if state == "playing":
        games.playing(cloud.ledger, game, cloud.clock())
    written = raw(cloud, "games", "g9.json")
    passes = {"reconcile": cloud.reconcile, "recover": lambda: cloud.restarted().recover(),
              "status": lambda: status_report(cloud.ledger, cloud.settings, cloud.clock()),
              "launch": lambda: cloud.restarted().launch("r2")}
    for name, run in passes.items():
        with pytest.raises(LedgerDamaged, match="LEDGER_DAMAGED"):
            run()
        assert raw(cloud, "games", "g9.json") == written, name
    assert cloud.provider.deleted() == [] and cloud.creates() == []
    assert cloud.ledger.get_game("g9").state == state


def test_clear_unmatched_still_clears_a_watch_beside_a_worker_and_its_game(cloud):
    cloud.launched()
    droplet = watched_owner_only(cloud)
    cloud.clock.advance(30)
    gone_by_hand(cloud, droplet)
    deletes = list(cloud.provider.deleted())
    assert clear(cloud, droplet.id)["evidence"]["by_id"]["status"] == 404
    assert watched(cloud) == [] and cloud.provider.deleted() == deletes
    assert cloud.ledger.get("r1").state == "running" and cloud.game().state == "playing"


def test_a_live_worker_whose_game_ended_is_torn_down_as_game_ended(cloud):
    cloud.launched()
    games.end(cloud.ledger, cloud.game(), "store_not_imported", cloud.clock())
    settled_tick(cloud.restarted())
    torn = cloud.ledger.get("r1")
    assert (torn.state, torn.teardown_reason) == ("torn_down", "game_ended")
    assert cloud.game().result == "store_not_imported" and cloud.owned_ids("r1") == []


def test_reconcile_ends_a_game_its_torn_down_worker_left_unended_and_judges_none(
        cloud, monkeypatch):
    judged = []
    monkeypatch.setattr(games, "judge_attempt",
                        lambda root, settings, game: judged.append(game.game_id))
    game = games.assign(cloud.ledger, "r1", "r1", cloud.clock())
    games.start(cloud.ledger, cloud.settings, worker_record(cloud, state="provisioning",
                                                            games_=["r1"]),
                game, cloud.clock())
    games.playing(cloud.ledger, game, cloud.clock())
    worker_record(cloud, state="torn_down", games_=["r1"], teardown_reason="worker_deadline",
                  verified_at=cloud.clock(), settled_usd=0.0)
    cloud.reconcile()
    cloud.reconcile()
    assert (cloud.game().state, cloud.game().result) == ("ended", "worker_deadline")
    # Its spend may not be sealed yet: only recovery judges, after its seal.
    assert judged == []


# A live worker whose game can't be read


def missing(cloud):
    cloud.root.joinpath("games", "r1.json").rename(cloud.root.parent / "set-aside.json")


def damaged(cloud):
    cloud.root.joinpath("games", "r1.json").write_text("{not json")


DAMAGE = {"missing": missing, "damaged": damaged}


@pytest.fixture(params=sorted(DAMAGE))
def unreadable(cloud, request):
    """A running worker whose game file is gone or can't be parsed."""
    cloud.launched()
    DAMAGE[request.param](cloud)
    return cloud


def test_reconcile_and_status_stop_on_an_unreadable_game_and_delete_nothing(unreadable):
    cloud = unreadable
    with pytest.raises(LedgerDamaged, match="LEDGER_DAMAGED"):
        cloud.reconcile()
    with pytest.raises(LedgerDamaged, match="LEDGER_DAMAGED"):
        status_report(cloud.ledger, cloud.settings, cloud.clock())
    assert cloud.provider.deleted() == [] and cloud.ledger.get("r1").state == "running"


def test_the_controller_a_restart_and_a_launch_hold_the_worker(unreadable):
    cloud = unreadable
    with pytest.raises(LedgerDamaged, match="LEDGER_DAMAGED"):
        cloud.restarted().supervise()
    with pytest.raises(LedgerDamaged, match="LEDGER_DAMAGED"):
        cloud.restarted().recover()
    creates = cloud.creates()
    # Another process's live worker refuses a launch before the games are read.
    launch = cloud.restarted().launch("r2")
    assert (launch["outcome"], launch["reasons"]) == ("refused", ["RECOVERED_RUN_LIVE"])
    assert cloud.creates() == creates
    assert cloud.provider.deleted() == [] and cloud.ledger.get("r1").state == "running"


def ended_then(cloud, damage):
    cloud.launched()
    cloud.restarted().cancel("r1", now=True)
    cloud.assert_torn_down("r1", "cancelled")
    damage(cloud)


def test_a_launch_beside_a_game_file_that_wont_parse_stops_and_creates_nothing(cloud):
    ended_then(cloud, damaged)
    creates = cloud.creates()
    with pytest.raises(LedgerDamaged, match="LEDGER_DAMAGED"):
        cloud.restarted().launch("r2")
    assert cloud.creates() == creates


def test_a_torn_down_worker_whose_game_file_is_gone_holds_nothing(cloud):
    # Only a live worker's game is checked for: a worker torn down has nothing left to end.
    ended_then(cloud, missing)
    assert cloud.restarted().launch("r2")["outcome"] == "launched"
    report = status_report(cloud.ledger, cloud.settings, cloud.clock())
    assert [(row["run_id"], row["result"]) for row in report["runs"]] == [
        ("r1", None), ("r2", None)]


def test_an_error_on_the_shared_loop_still_tears_a_held_worker_down(unreadable, monkeypatch):
    cloud = unreadable
    controller = cloud.restarted()

    def broken():
        raise RuntimeError("the loop broke")

    # The held worker's step returns its damage; the loop's own error comes after it.
    monkeypatch.setattr(controller, "seal_idle", broken)
    with pytest.raises(RuntimeError, match="the loop broke"):
        controller.supervise()
    # The last resort ends every supervised worker, held ones too.
    torn = cloud.ledger.get("r1")
    assert (torn.state, torn.teardown_reason) == ("torn_down", "controller_error")
    assert cloud.owned_ids("r1") == []


def test_the_alert_posts_an_unreadable_game_as_an_unreadable_ledger(tmp_path, monkeypatch,
                                                                     capsys):
    timer = AlertTimer(tmp_path, monkeypatch, capsys)
    worker_record(timer.cloud, games_=["r1"])
    assert timer.run() == (0, {"alert": "SENT", "keys": ["CLOUD_LEDGER_UNREADABLE"]})
    assert timer.phone.bodies() == ["Balatro cloud: 1 alert\nCLOUD_LEDGER_UNREADABLE"]


# Records in the shape before workers


def legacy(cloud, state="running", **fields):
    return worker_record(cloud, state=state, worker_started_at=cloud.clock(), config="a.yaml",
                         **fields)


def test_a_legacy_record_saves_back_byte_for_byte_and_reads_as_its_own_game(cloud):
    record = legacy(cloud)
    written = raw(cloud, "runs", "r1.json")
    assert "games" not in json.loads(written)
    cloud.ledger.save(cloud.ledger.get("r1"))
    assert raw(cloud, "runs", "r1.json") == written
    game = cloud.ledger.game_of(record)
    assert (game.game_id, game.worker_id, game.state, game.deadline, game.config) == (
        "r1", "r1", "playing", record.deadline, "a.yaml")
    assert not cloud.root.joinpath("games").exists()


def test_a_saved_game_wins_over_a_legacy_records_view(cloud):
    record = legacy(cloud)
    saved = GameRecord(game_id="r1", worker_id="r1", state="ended", result="succeeded")
    saved.move("ended", cloud.clock(), "succeeded")
    cloud.ledger.save_game(saved)
    assert cloud.ledger.game_of(record) == saved
    assert cloud.ledger.games() == [saved]


@pytest.mark.parametrize("state", ["running", "tearing_down"])
def test_a_legacy_teardown_keeps_the_game_fields_as_written(cloud, state):
    fields = {"teardown_reason": "worker_deadline"} if state == "tearing_down" else {}
    legacy(cloud, state=state, **fields)
    before = json.loads(raw(cloud, "runs", "r1.json"))
    cloud.reconcile()
    after = json.loads(raw(cloud, "runs", "r1.json"))
    assert after["state"] == "torn_down"
    assert {name: after.get(name) for name in GAME_FIELDS} == {
        name: before.get(name) for name in GAME_FIELDS}
    assert not cloud.root.joinpath("games").exists()


@pytest.mark.parametrize("job_kind", ["play"])
def test_a_legacy_import_writes_the_game_file_and_leaves_the_run_file(cloud):
    controller = finishes(cloud)
    cloud.assert_torn_down("r1", "import_pending")
    # The same run, as a release before workers would have left it.
    record, game = cloud.ledger.get("r1"), cloud.game()
    for name in GAME_FIELDS:
        setattr(record, name, getattr(game, name))
    record.games = None
    cloud.ledger.save(record)
    cloud.root.joinpath("games", "r1.json").rename(cloud.root.parent / "set-aside.json")
    written = raw(cloud, "runs", "r1.json")
    controller.home.import_stores()
    assert raw(cloud, "runs", "r1.json") == written
    imported = cloud.ledger.get_game("r1")
    assert (imported.store_import, imported.result) == ("imported", "succeeded")
    report = status_report(cloud.ledger, cloud.settings, cloud.clock())
    assert [(row["run_id"], row["result"]) for row in report["runs"]] == [("r1", "succeeded")]
    assert report["not_admitted"] == []
    # The settled worker appears once in history, even after the game gets its own file.
    assert report["budget_usd"]["remaining"] == cloud.settings.infrastructure_budget_usd
    assert report["budget_usd"]["historical_settled"] == pytest.approx(cloud.ledger.get("r1").settled_usd)


# A game whose ID is not its worker's


def test_status_joins_a_worker_to_a_game_of_another_id(cloud):
    worker_record(cloud, games_=["g7"])
    game = games.assign(cloud.ledger, "g7", "r1", cloud.clock())
    games.end(cloud.ledger, game, "cancelled", cloud.clock())
    report = status_report(cloud.ledger, cloud.settings, cloud.clock())
    assert [(row["run_id"], row["result"]) for row in report["runs"]] == [("r1", "cancelled")]
    assert report["not_admitted"] == []


def test_a_seeded_attempt_is_judged_on_its_games_own_spend():
    game = GameRecord.model_construct(
        game_id="g7", worker_id="r1",
        model_run=ModelRun(agent="luna6", model="gpt-6-luna", max_episode_cost_usd=1.0,
                           max_batch_cost_usd=5.0),
        worker_status=WorkerStatus.model_validate(status("failed", "bh run exit 1")))
    run = SeededRun(run_id="g7", seed_ref="0" * 32, slot=0, start_sent=True)
    assert judgment(game, run, spend_of(run_id="g7")) == ("unplayed", "both_marks_absent")
    # A spend file of the worker's ID is another game's.
    assert judgment(game, run, spend_of(run_id="r1")) == ("played", "spend_not_final")


def test_the_start_names_the_worker_for_its_unit_and_the_game_for_its_game():
    data = b"stand-in"
    digest = hashlib.sha256(data).hexdigest()
    bundle = Bundle(path=Path("/stand-in") / "bundle.tar", name="bundle.tar", bytes=len(data),
                    sha256=digest)
    harness = Harness(commit="5eed" * 10, bytes=len(data), sha256=digest,
                      native_fingerprint="0" * 64)
    game = GameRecord(game_id="g7", worker_id="w1", state="assigned")
    command = install.start_command(bundle, START + GAME_HOURS, "certify", harness, game=game,
                                    seconds=2 * HOURS, memory=(2048, 256))
    outer, setup, played = worker_invocations(command)
    assert any("bh-worker-w1" in word for word in outer)
    assert worker.parse_setup(setup[1:]).worker_id == "w1"
    parsed = worker.parse_job(played[1:])
    assert (parsed.game_id, parsed.worker_id) == ("g7", "w1")


# A settled worker's judgment


UNMARKED = ("unplayed", "worker_mark_absent")


def fenced(cloud, controller):
    """The seeded worker reports a failure before its mark, and its teardown follows."""
    reads(cloud, controller, status("failed", "seed_not_applied", cleanup=CLEAN))
    cloud.assert_torn_down("r1", "seed_not_applied")


def judged_by_recovery(cloud, root, expected=UNMARKED):
    """A restart judges the attempt, and a second leaves the judgment as it was."""
    cloud.restarted(channel=None).recover()
    assert attempt(root) == expected if expected else attempt(root)[0] is not None
    first = private_record(root, "r1").model_dump()
    cloud.restarted(channel=None).recover()
    assert private_record(root, "r1").model_dump() == first


def test_a_crash_after_the_worker_settles_and_before_its_judgment_is_judged_on_restart(
        tmp_path, monkeypatch):
    cloud, root, controller = running(tmp_path)
    monkeypatch.setattr(teardown, "judge_attempt", lambda *arguments: None)
    fenced(cloud, controller)
    assert cloud.game().ended and attempt(root) == (None, None)
    monkeypatch.undo()
    judged_by_recovery(cloud, root)


def test_a_crash_after_recovery_ends_the_game_and_before_its_judgment_is_judged_next_time(
        tmp_path, monkeypatch):
    cloud, root, _ = running(tmp_path)
    # The reconciler tears the cancelled worker down, which settles; the game's end and its
    # judgment are both left out, as by a crash.
    worker_ = cloud.ledger.get("r1")
    worker_.cancel_requested = True
    cloud.ledger.save(worker_)
    for module in (teardown, reconcile_module):
        for name in ("end_unended", "judge_attempt", "settle_games"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, lambda *arguments: None)
    cloud.reconcile()
    monkeypatch.undo()
    assert cloud.ledger.get("r1").state == "torn_down" and not cloud.game().ended

    def crash(*arguments, **options):
        raise RuntimeError("crashed before the judgment")

    monkeypatch.setattr(games, "judge_attempt", crash)
    with pytest.raises(RuntimeError, match="crashed before the judgment"):
        cloud.restarted(channel=None).recover()
    monkeypatch.undo()
    assert cloud.game().result == "cancelled" and attempt(root) == (None, None)
    judged_by_recovery(cloud, root, expected=None)


def test_a_judgment_whose_write_failed_is_judged_on_the_next_pass(tmp_path, monkeypatch):
    cloud, root, controller = running(tmp_path)

    def unwritable(*arguments):
        raise OSError("disk full")

    monkeypatch.setattr(played_module, "save_run", unwritable)
    fenced(cloud, controller)
    monkeypatch.undo()
    assert attempt(root) == (None, None)
    judged_by_recovery(cloud, root)


def test_a_restart_leaves_an_earlier_releases_unjudged_record_as_it_is(tmp_path, monkeypatch):
    cloud, root, controller = running(tmp_path)
    monkeypatch.setattr(teardown, "judge_attempt", lambda *arguments: None)
    fenced(cloud, controller)
    monkeypatch.undo()
    # The same run as an earlier release recorded it: one record, its game's fields its own.
    record, game = cloud.ledger.get("r1"), cloud.game()
    for name in GAME_FIELDS:
        setattr(record, name, getattr(game, name))
    record.games = None
    cloud.ledger.save(record)
    cloud.root.joinpath("games", "r1.json").rename(cloud.root.parent / "set-aside.json")
    cloud.restarted(channel=None).recover()
    assert attempt(root) == (None, None)


LUNA = ModelRun(agent="luna6", model="gpt-6-luna", max_episode_cost_usd=1.0,
                max_batch_cost_usd=5.0)
SEALED = ("unplayed", "both_marks_absent")


def unsealed(cloud, controller, ended=True):
    """The seeded game as a model game whose worker settled before its proxy finished the
    spend file, which holds no mark and isn't final, and whose judgment a crash left out;
    unless `ended`, the crash came between the worker's save and its game's end."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(teardown, "judge_attempt", lambda *arguments: None)
        fenced(cloud, controller)
    game = cloud.game()
    game.model_run = LUNA
    if not ended:
        game.history = [step for step in game.history if step.state != "ended"]
        game.state, game.result = game.history[-1].state, None
    cloud.ledger.save_game(game)
    SpendBook(spend_path(cloud.root, "r1"), "r1", LUNA.model,
              cap_micro_usd(LUNA.max_episode_cost_usd), seeded=True)
    assert not read_spend(spend_path(cloud.root, "r1")).final


@pytest.mark.parametrize(("ended", "reconciled"), [(True, False), (False, False),
                                                   (False, True)],
                         ids=["game-ended", "game-unended", "reconciled-first"])
def test_an_unsealed_model_game_is_judged_after_the_seal_the_same_at_every_cut(
        tmp_path, ended, reconciled):
    cloud, root, controller = running(tmp_path)
    unsealed(cloud, controller, ended)
    if reconciled:
        cloud.reconcile()
        assert cloud.game().ended and attempt(root) == (None, None)
    judged_by_recovery(cloud, root, expected=SEALED)


def test_a_teardown_during_recovery_leaves_an_unsealed_model_game_to_the_seal(tmp_path):
    cloud, root, controller = running(tmp_path)
    unsealed(cloud, controller)
    # The worker's teardown was cut short of its settlement: recovery takes it up again.
    record = cloud.ledger.get("r1")
    record.move("tearing_down", cloud.clock(), record.teardown_reason)
    record.verified_at = record.settled_usd = None
    cloud.ledger.save(record)
    judged_by_recovery(cloud, root, expected=SEALED)
    assert cloud.ledger.get("r1").state == "torn_down"


def test_a_spend_file_the_seal_cant_finalize_is_judged_not_final_once_after_it(
        tmp_path, monkeypatch):
    cloud, root, controller = running(tmp_path)
    unsealed(cloud, controller, ended=False)

    def unwritable(book):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(SpendBook, "_write", unwritable)
    cloud.reconcile()
    assert cloud.game().ended and attempt(root) == (None, None)
    judged_by_recovery(cloud, root, expected=("played", "spend_not_final"))
    assert not read_spend(spend_path(cloud.root, "r1")).final


def test_a_live_settlement_left_pending_is_judged_by_the_next_ticks_seal(tmp_path):
    cloud, root, controller = running(tmp_path)
    unsealed(cloud, controller)
    controller.tick()
    assert attempt(root) == SEALED and read_spend(spend_path(cloud.root, "r1")).final


def test_the_reconcile_commands_seal_judges_a_pending_game_only_when_it_gets_the_lock(
        tmp_path):
    cloud, root, controller = running(tmp_path)
    unsealed(cloud, controller)
    with cloud.ledger.controller_lock():
        assert sealed_spend(cloud.ledger, cloud.settings) == {"skipped": "CONTROLLER_BUSY"}
    assert attempt(root) == (None, None)
    assert sealed_spend(cloud.ledger, cloud.settings)["sealed"] == ["r1"]
    assert attempt(root) == SEALED


def test_a_launch_request_waits_on_a_started_game_with_no_worker_and_not_on_a_refused_one(
        cloud):
    saved = []
    launcher = SimpleNamespace(ledger=cloud.ledger, clock=cloud.clock,
                               files=SimpleNamespace(save=saved.append))
    for game_id in ("g8", "g9"):
        games.assign(cloud.ledger, game_id, game_id, cloud.clock())
    games.start(cloud.ledger, cloud.settings,
                SimpleNamespace(deadline=cloud.clock() + timedelta(hours=4)),
                cloud.ledger.get_game("g9"), cloud.clock())
    started = SimpleNamespace(run_ids=["g8", "g9"], runs=[], state="launched", final_at=None)
    assert Launcher.finish(launcher, started) is False
    assert saved == [] and started.final_at is None
    # A game whose admission never finished counts as refused, and resolves the request.
    refused = SimpleNamespace(run_ids=["g8"], runs=[], state="launched", final_at=None)
    assert Launcher.finish(launcher, refused) is True
    assert saved == [refused] and refused.final_at == cloud.clock()


def test_an_ordinary_game_is_never_judged(cloud, monkeypatch):
    calls = []
    monkeypatch.setattr(played_module, "judgment", lambda *arguments: calls.append(arguments))
    cloud.launched()
    cloud.restarted().cancel("r1", now=True)
    cloud.restarted().recover()
    cloud.assert_torn_down("r1", "cancelled")
    assert calls == []

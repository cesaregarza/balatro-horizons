"""Redo a stopped run's infrastructure failures in their own positions. Synthetic seeds and
provider traffic only."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from test_cloud_pool import deployment

from balatro_horizons.cloud import pool

VARIANT = {"preset": "luna", "effort": "low"}


def run(launch, token, cap, *, variants=(VARIANT,), spends=(), prior=None, skip=0, workers=1):
    """A benchmark run on `workers` workers and the shared run cap, keeping its request ID as
    a signed dashboard launch does. Each game the first worker plays measures its spend from
    `spends`, in order."""
    from balatro_horizons.cli.cloud import launch_controller
    from balatro_horizons.cloud.access import load_access
    from balatro_horizons.cloud.launch.benchmark import Panel, quote
    from balatro_horizons.cloud.launch.records import PrepareItem
    from balatro_horizons.cloud.settings import read_settings

    settings, sha = read_settings(launch.settings_path)
    ctl = launch_controller(launch.ledger, launch.provider, settings, load_access(launch.access_path))
    request = PrepareItem(preset="fixed", count=workers, stake="GOLD", preview_hash="0" * 64,
                          request_id=token * 32, ledger_id=launch.ledger_id,
                          benchmark={"variants": list(variants), "model_cap": cap,
                                     "cap_scope": "run"})
    terms, reasons = quote(settings, sha, launch.ledger.read(), ctl.clock(), launch.ledger_id, request)
    assert not reasons
    terms["run_ids"] = terms["run_ids"][skip:]
    plan = Panel(settings, launch.ledger, terms, continuation_of=prior)
    result, *_ = ctl.launch_batch(terms["run_ids"], choice=plan.choices[0], workers=workers,
                                  panel=plan)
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


def redo(launch, created_at, positions, spends=(), during=None, started=None, **options):
    from balatro_horizons.cli.cloud import launch_controller
    from balatro_horizons.cloud.access import load_access
    from balatro_horizons.cloud.retry import retry_dnf
    from balatro_horizons.cloud.settings import read_settings

    settings, _ = read_settings(launch.settings_path)
    ctl = launch_controller(launch.ledger, launch.provider, settings, load_access(launch.access_path))
    supervise = ctl.supervise

    def charged():
        # A machine whose creation never finished has no record.
        live = [w for p in redone(launch.ledger) for w in p.workers
                if (record := launch.ledger.get(w)) and record.live]
        charge(ctl, live[0], list(spends))
        if during:
            during()
        supervise()

    ctl.supervise = charged
    def start():
        # The redo has passed its early checks and is about to admit its pool.
        if started:
            started()
        return ctl

    return retry_dnf(launch.ledger, settings, created_at, positions, ctl.clock(),
                     start=start, **options)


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


def test_redos_of_a_stopped_run_fill_their_positions_and_cloud_workers_keeps_the_failed_spend(stopped, capsys):
    from seeded_support import SEEDS

    from balatro_horizons.cloud.scores import benchmark_scores
    from balatro_horizons.cloud.settings import read_settings
    from balatro_horizons.cloud.status import status_report

    launch, original, created_at = stopped
    ledger = launch.ledger
    checked = redo(launch, created_at, [1, 3], check=True)
    assert checked["outcome"] == "eligible" and checked["positions"] == [1, 3]
    assert not redone(ledger)
    result = redo(launch, created_at, [1, 3], spends=[40_000, 30_000], check=False)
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

    # Scores price the scored game at each position; Cloud Workers keeps every attempt.
    score, = benchmark_scores(launch.data)
    row, = score["rows"]
    assert row["planned"] == 3 and row["valid"] == 3 and row["wins"] == 1 and "retries" not in row
    assert row["model_usd"] == pytest.approx(0.04 + 0.2 + 0.03)
    games = [p["games"][0] for p in score["positions"]]
    assert [g["result"] for g in games] == ["win", "game_loss", "game_loss"]
    assert [g["actions"] for g in games] == [60, 30, 70]
    assert [g["model_usd"] for g in games] == [0.04, 0.2, 0.03]
    assert not any("replayed" in g for g in games)
    settings, _ = read_settings(launch.settings_path)
    status, = status_report(ledger, settings, original.history[-1].at)["benchmarks"]
    assert len(status["games"]) == 3 and status["model_usd"] == pytest.approx(0.6 + 0.07)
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


@pytest.mark.parametrize("partial", [False, True])
def test_parallel_redos_use_original_width_within_the_remaining_budget(monkeypatch, capsys, partial):
    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, allow_run_cap=True)
        ledger = launch.ledger
        run(launch, "a", "2", workers=2, spends=[300_000, 200_000])
        original, = pool.pools(ledger)
        created = original.history[0].at.isoformat()
        # The fixture meters the first worker, which played the first and third games.
        for name in original.order[::2]:
            fail(ledger, name, 12)
        finish(ledger, original.order[1], "GAME_LOSS", 20)
        assert redo(launch, created, [1], check=True)["new_workers"] == 1
        limited = redo(launch, created, [1, 3], check=True, infrastructure_cap_usd=0.19)
        assert limited["new_workers"] == 1
        assert redo(launch, created, [1, 3], check=True)["new_workers"] == 2
        assert not redone(ledger)
        if partial:
            create = launch.provider.create_droplet

            def only_first(*arguments, **options):
                worker = create(*arguments, **options)
                launch.provider.fail_create = True
                return worker

            monkeypatch.setattr(launch.provider, "create_droplet", only_first)
        width = 1 if partial else 2
        assert redo(launch, created, [1, 3], check=False)["new_workers"] == width
        replay, = redone(ledger)
        assert len(replay.order) == 2 and len(replay.workers) == 2
        assert {ledger.get_game(n).worker_id for n in replay.order} == set(replay.workers[:width])
        assert all(ledger.get(w).verified_at for w in replay.workers)


def attempts(launch, position):
    """Cloud Workers' earlier attempts at a one-based position, oldest first."""
    from balatro_horizons.cloud.settings import read_settings
    from balatro_horizons.cloud.status import status_report

    settings, _ = read_settings(launch.settings_path)
    now = max(p.history[-1].at for p in pool.pools(launch.ledger))
    status, = status_report(launch.ledger, settings, now)["benchmarks"]
    return status["games"][position - 1].get("previous", [])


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
    assert [(a["outcome"], a["model_usd"]) for a in attempts(launch, 1)] == [
        ("INFRASTRUCTURE_FAILURE", 0.3), ("INFRASTRUCTURE_FAILURE", 0.15)]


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


def pool_bytes(ledger):
    return {path.name: path.read_bytes() for path in (ledger.root / "pools").iterdir()}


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
    assert (position["result"], position["actions"], position["model_usd"]) == ("game_loss", 90, 0.02)
    # Cloud Workers lists the attempt with no result by how it ended, with its spend.
    assert [(a["outcome"], a["ending"], a["model_usd"]) for a in attempts(launch, 1)] == [
        ("INFRASTRUCTURE_FAILURE", None, 0.3), (None, "worker_reset_failed", 0.15)]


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


def views_at(root, key):
    """The run views a ledger copied at `root` reads, and the original run's redo mapping."""
    from balatro_horizons.cloud.continuation import chains, reports
    from balatro_horizons.cloud.ledger import Ledger
    from balatro_horizons.cloud.scores import ScoreArchive

    ledger = Ledger(root)
    records = ledger.read()
    games = {g.game_id: g for g in records.games}
    workers = {w.run_id: w for w in records.runs}
    views = reports(ledger, games, workers, ScoreArchive.read(root).pools)
    view, = [v for v, _ in views if v.key == key]
    return {name: len(later) for name, later in chains(view).items()}


def test_an_interrupted_redo_admission_reads_as_before_or_as_the_whole_redo(stopped, tmp_path,
                                                                            monkeypatch):
    import shutil

    from balatro_horizons.cloud import seeded

    launch, original, created_at = stopped
    root = launch.ledger.root
    copies = []

    def files_only(folder, names):
        return [n for n in names if not (Path(folder) / n).is_file() and not (Path(folder) / n).is_dir()]

    def stopping_after(write):
        # A process killed here leaves exactly what was on disk: copy it, then go on.
        def written(*args, **options):
            write(*args, **options)
            copies.append(tmp_path / f"after-{len(copies)}")
            shutil.copytree(root, copies[-1], symlinks=True, ignore=files_only)
        return written

    with monkeypatch.context() as patch:
        for module in (pool, seeded):
            patch.setattr(module, "durable_json", stopping_after(module.durable_json))
        assert redo(launch, created_at, [1, 3], spends=[150_000, 50_000],
                    check=False)["outcome"] == "launched"
    assert copies
    whole = {original.order[0]: 1, original.order[2]: 1}
    for copy in copies:
        assert views_at(copy, original.key) in ({}, whole), copy.name


def test_a_redo_launches_only_with_the_originals_recorded_terms(stopped):
    from cloud_support import HEAD_FILES, packed
    from model_support import LUNA

    launch, original, created_at = stopped
    ledger = launch.ledger
    # Another packed config of the same commit, with the same model: the same harness,
    # certificate, model and pair.
    other = "configs/variant.yaml"
    launch.git.archive = packed(HEAD_FILES | {
        other: HEAD_FILES[LUNA] + b"# A second config at the same commit.\n"})
    text = launch.settings_path.read_text()
    drifted = text.replace(f"config: {LUNA}", f"config: {other}")
    assert drifted != text
    launch.settings_path.write_text(drifted)
    before, creates = pool_bytes(ledger), len(launch.creates())
    with pytest.raises(ValueError, match="^REDO_CONFIG_DRIFT$"):
        redo(launch, created_at, [1], check=False)
    assert pool_bytes(ledger) == before and len(launch.creates()) == creates
    launch.settings_path.write_text(text)
    launch.git.archive = packed(HEAD_FILES)
    assert redo(launch, created_at, [1], spends=[150_000], check=False)["outcome"] == "launched"


class Killed(BaseException):
    """The controller's process stopped here: nothing after this point runs."""


def interrupted(launch, created_at, positions, *, recover=True):
    """A redo admitted and then stopped before its machine or any game exists. The next
    controller to start recovers what it left, unless `recover` is false."""
    from balatro_horizons.cli.cloud import launch_controller
    from balatro_horizons.cloud.access import load_access
    from balatro_horizons.cloud.retry import retry_dnf
    from balatro_horizons.cloud.settings import read_settings

    settings, _ = read_settings(launch.settings_path)

    def controller():
        return launch_controller(launch.ledger, launch.provider, settings,
                                 load_access(launch.access_path))

    ctl = controller()

    def killed(*args, **options):
        raise Killed

    ctl.create = killed
    with pytest.raises(Killed):
        retry_dnf(launch.ledger, settings, created_at, positions, ctl.clock(),
                  start=lambda: ctl, check=False)
    if recover:
        with launch.ledger.controller_lock():
            controller().recover()


def position_one(launch):
    from balatro_horizons.cloud.scores import benchmark_scores

    score, = benchmark_scores(launch.data)
    return score["positions"][0]["games"][0]


def test_a_redo_stopped_before_its_game_exists_leaves_the_position_redoable(stopped):
    launch, original, created_at = stopped
    ledger = launch.ledger
    before = position_one(launch)
    interrupted(launch, created_at, [1])
    void, = redone(ledger)
    assert void.state in ("stopped", "complete") and ledger.get_game(void.order[0]) is None
    # The attempt stays on record as never started; the failure before it still stands.
    assert position_one(launch) == before
    assert [(a["attempt"], a["outcome"], a["ending"]) for a in attempts(launch, 1)] == [
        (2, None, "never_started")]
    # One more redo is admitted, on what the run had left: the void attempt cost nothing.
    seen = []
    result = redo(launch, created_at, [1], spends=[150_000], check=False,
                  during=lambda: seen.append(attempts(launch, 1)))
    assert result["outcome"] == "launched", result
    # While the next redo runs, the attempt that has no record still reads as never started.
    assert [(a["attempt"], a["outcome"], a["ending"]) for a in seen[0]] == [
        (1, "INFRASTRUCTURE_FAILURE", None), (2, None, "never_started")]
    second, = [p for p in redone(ledger) if p.key != void.key]
    assert second.model_cap_usd == pytest.approx(2 - 0.6)
    finish(ledger, second.order[0], "WIN", 60)
    assert position_one(launch)["result"] == "win"
    assert [(a["attempt"], a["outcome"], a["ending"]) for a in attempts(launch, 1)] == [
        (1, "INFRASTRUCTURE_FAILURE", None), (2, None, "never_started")]


def test_an_attempt_is_void_only_when_it_demonstrably_never_ran(stopped):
    from balatro_horizons.cloud.continuation import void
    from balatro_horizons.cloud.ledger import GameRecord, ModelSpend
    from balatro_horizons.cloud.retry import run_view

    launch, original, created_at = stopped
    ledger = launch.ledger
    interrupted(launch, created_at, [1], recover=False)
    # Until a controller recovers it, the redo's pool is open and its attempt uncertain:
    # the open pool has no controller to queue on, and its attempt counts as made.
    with pytest.raises(ValueError, match="NO_LIVE_CONTROLLER|RETRY_RUN_ACTIVE|RETRY_ALREADY_RECORDED"):
        redo(launch, created_at, [1], check=True)
    with ledger.controller_lock():
        from balatro_horizons.cli.cloud import launch_controller
        from balatro_horizons.cloud.access import load_access
        from balatro_horizons.cloud.settings import read_settings

        settings, _ = read_settings(launch.settings_path)
        launch_controller(ledger, launch.provider, settings,
                          load_access(launch.access_path)).recover()
    view, games, workers = run_view(ledger, ledger.read(), created_at)
    name = redone(ledger)[0].order[0]
    assert void(view, games, workers, name)
    worker = redone(ledger)[0].workers[0]
    unstarted = GameRecord(game_id=name, worker_id=worker, state="assigned")
    assert void(view, games | {name: unstarted}, workers, name)
    started = view.model_copy(update={"history": view.history + [
        view.history[-1].model_copy(update={"action": "start", "game": name, "worker": worker})]})
    assert not void(started, games, workers, name)
    for change in ({"start_sent_at": view.history[-1].at}, {"store_import": "imported"},
                   {"results_copy": "copied"},
                   {"model_spend": ModelSpend(cap_usd=1, measured_usd=0.01, exposure_usd=0,
                                              open_usd=0, paid_calls=1, count_calls=0,
                                              final=True)},
                   {"model_spend": ModelSpend(cap_usd=1, measured_usd=0, exposure_usd=0,
                                              open_usd=0, paid_calls=0, count_calls=0)}):
        game = unstarted.model_copy(update=change)
        assert not void(view, games | {name: game}, workers, name), change
    # Until the attempt's own pool has closed, nothing about it is settled.
    open_pool = [e for e in view.history if not (e.action in ("stopped", "complete")
                                                 and e.at >= view.history[-1].at)]
    assert not void(view.model_copy(update={"history": open_pool}), games, workers, name)
    # A machine still live could yet start it.
    machine = next(workers[w] for w in view.workers if workers.get(w))
    on = unstarted.model_copy(update={"worker_id": machine.run_id})
    assert void(view, games | {name: on}, workers, name)
    live = machine.model_copy(update={"state": "running"})
    assert live.live
    assert not void(view, games | {name: on}, workers | {machine.run_id: live}, name)


def test_a_default_config_recorded_as_none_is_the_default_path():
    from types import SimpleNamespace

    from balatro_horizons.cloud.launch.benchmark import launch_terms
    from balatro_horizons.cloud.model_run import DEFAULT_CONFIG

    harness = SimpleNamespace(commit="a" * 40, native_fingerprint="b" * 64)
    certificate = SimpleNamespace(generation="g1", sha256="c" * 64)
    terms = ("agent", "provider", "model", "low", None, harness, certificate)
    assert launch_terms(None, *terms) == launch_terms(DEFAULT_CONFIG, *terms)
    assert launch_terms("configs/other.yaml", *terms) != launch_terms(None, *terms)


def ledger_bytes(ledger):
    """Every record in the ledger. Taking a lock may create its empty lock file, which holds
    no record."""
    return {path: path.read_bytes() for path in sorted(ledger.root.rglob("*"))
            if path.is_file() and path.suffix != ".lock"}


def manual_restart(launch, original):
    """A manual queue that replayed the run's first failure, as a published comparison may
    cover it."""
    from datetime import timedelta

    ledger = launch.ledger
    failed = ledger.get_game(original.order[0])
    replay = failed.model_copy(update={"game_id": "replay-1", "batch_id": None,
                                       "worker_id": "manual-worker"})
    replay.seeded_summary = replay.seeded_summary.model_copy(update={"outcome": "WIN"})
    ledger.save_game(replay)
    at = original.history[-1].at + timedelta(minutes=1)
    queue = pool.Pool(order=[replay.game_id], workers=["manual-worker"], state="stopped",
                      history=[pool.Event(at=at, action="binding")], model_cap_usd=None,
                      worker_reserve_usd=0.0)
    queue.save(ledger)
    return replay


def publish(ledger, proof, mode=0o600):
    receipt = ledger.root / "score-comparison.json"
    receipt.write_text(proof.model_dump_json())
    receipt.chmod(mode)


def verified(launch):
    """The dashboard's own check of the published receipt against the ledger as it stands."""
    from balatro_horizons.cloud.comparison import published
    from balatro_horizons.cloud.scores import snapshot

    archive, games, _, history = snapshot(launch.ledger)
    return published(launch.ledger, history, games, archive)


def test_a_redo_of_a_published_source_is_refused_and_the_receipt_still_verifies(stopped):
    from balatro_horizons.cloud.comparison import Published, Revision
    from balatro_horizons.cloud.retry import run_view

    launch, original, created_at = stopped
    ledger = launch.ledger
    replay = manual_restart(launch, original)
    view, games, _ = run_view(ledger, ledger.read(), created_at)
    # Two columns over the one run, the second covering its first failure by the restart.
    proof = Published(sources=[view.key, view.key], study=None, study_effort=None,
                      columns=[list(view.order), [replay.game_id, *view.order[1:]]])
    proof.digest = proof.fingerprint([view, view], games)
    publish(ledger, proof)
    assert verified(launch).columns[-1][0].game_id == replay.game_id
    before = ledger_bytes(ledger)
    for check in (True, False):
        with pytest.raises(ValueError, match="^REDO_SOURCE_PUBLISHED$"):
            redo(launch, created_at, [1], check=check)
        assert ledger_bytes(ledger) == before
    assert verified(launch).columns[-1][0].game_id == replay.game_id
    # A source published with a named harness revision is published all the same.
    revised = Published(sources=[view.key], study=None, study_effort=None,
                        revisions={view.key: Revision(before="b" * 40, after="d" * 40)},
                        columns=[list(view.order), list(view.order)])
    publish(ledger, revised)
    with pytest.raises(ValueError, match="^REDO_SOURCE_PUBLISHED$"):
        redo(launch, created_at, [1], check=True)


def test_an_unreadable_receipt_refuses_a_redo(stopped):
    from balatro_horizons.cloud.comparison import Published

    launch, original, created_at = stopped
    ledger = launch.ledger
    other = Published(sources=["another-run"], study=None, study_effort=None,
                      columns=[["a"], ["b"]])
    publish(ledger, other, mode=0o644)
    before = ledger_bytes(ledger)
    for check in (True, False):
        with pytest.raises(ValueError, match="^REDO_PUBLISHED_UNREADABLE$"):
            redo(launch, created_at, [1], check=check)
    assert ledger_bytes(ledger) == before
    (ledger.root / "score-comparison.json").write_text("{not a receipt")
    with pytest.raises(ValueError, match="^REDO_PUBLISHED_UNREADABLE$"):
        redo(launch, created_at, [1], check=True)


def test_a_receipt_naming_other_sources_admits_a_redo(stopped):
    from balatro_horizons.cloud.comparison import Published

    launch, original, created_at = stopped
    publish(launch.ledger, Published(sources=["another-run"], study=None, study_effort=None,
                                     columns=[["a"], ["b"]]))
    assert redo(launch, created_at, [1], check=True)["outcome"] == "eligible"
    assert redo(launch, created_at, [1], spends=[150_000], check=False)["outcome"] == "launched"


def records(ledger):
    """The ledger's pool, machine and game records, and the published receipt. Admission
    also refreshes the inventory and packs the harness, which records nothing of a run."""
    places = [ledger.root / "pools", ledger.runs_dir, ledger.games_dir]
    found = {path: path.read_bytes() for place in places for path in sorted(place.glob("*.json"))}
    receipt = ledger.root / "score-comparison.json"
    return found | ({receipt: receipt.read_bytes()} if receipt.exists() else {})


def run_receipt(launch, original, created_at):
    """A receipt over the run that the dashboard verifies, with its first failure covered by
    a manual restart."""
    from balatro_horizons.cloud.comparison import Published
    from balatro_horizons.cloud.retry import run_view

    ledger = launch.ledger
    replay = manual_restart(launch, original)
    view, games, _ = run_view(ledger, ledger.read(), created_at)
    proof = Published(sources=[view.key, view.key], study=None, study_effort=None,
                      columns=[list(view.order), [replay.game_id, *view.order[1:]]])
    proof.digest = proof.fingerprint([view, view], games)
    return proof


def test_a_publication_after_a_redos_early_check_refuses_its_admission(stopped):
    launch, original, created_at = stopped
    ledger = launch.ledger
    proof = run_receipt(launch, original, created_at)
    published_bytes = {}

    def publication():
        # A publication completes, under the ledger lock, between the redo's early check and
        # its admission.
        with ledger.lock():
            publish(ledger, proof)
        published_bytes.update(records(ledger))

    with pytest.raises(ValueError, match="^REDO_SOURCE_PUBLISHED$"):
        redo(launch, created_at, [1], check=False, started=publication)
    # No pool, machine or game record was written after the publication.
    assert published_bytes and records(ledger) == published_bytes
    assert verified(launch).columns[-1][0].game_id == proof.columns[-1][0]


def selection_file(tmp, launches):
    from balatro_horizons.cloud.comparison import Selection

    path = tmp / "selection.json"
    path.write_text(Selection(launches=launches).model_dump_json())
    return path


def test_a_publication_holds_the_ledger_lock_and_a_refused_one_keeps_the_receipt(stopped, tmp_path):
    from balatro_horizons.cloud.comparison import Published
    from balatro_horizons.cloud.ledger import LedgerBusy
    from balatro_horizons.cloud.retry import run_view
    from balatro_horizons.cloud.scores import publish_comparison
    from balatro_horizons.cloud.settings import read_settings

    launch, original, created_at = stopped
    ledger = launch.ledger
    settings, _ = read_settings(launch.settings_path)
    # A receipt for another selection is already published.
    publish(ledger, Published(sources=["another-run"], study=None, study_effort=None,
                              columns=[["a"], ["b"]]))
    receipt = (ledger.root / "score-comparison.json").read_bytes()
    view, _, _ = run_view(ledger, ledger.read(), created_at)
    selection = selection_file(tmp_path, [view.key])
    # Publication can't read or write while another writer holds the ledger.
    with ledger.lock(), pytest.raises(LedgerBusy):
        publish_comparison(ledger, settings, selection, wait_seconds=0)
    assert (ledger.root / "score-comparison.json").read_bytes() == receipt
    refused = []

    def publication():
        # The redo's pool is written and its run is live again: publishing it refuses.
        with pytest.raises(ValueError):
            publish_comparison(ledger, settings, selection, wait_seconds=0)
        refused.append((ledger.root / "score-comparison.json").read_bytes())

    assert redo(launch, created_at, [1], spends=[150_000], check=False,
                during=publication)["outcome"] == "launched"
    assert refused == [receipt]
    assert (ledger.root / "score-comparison.json").read_bytes() == receipt

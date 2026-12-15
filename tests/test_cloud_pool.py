"""Drive real launch, worker supervision and import with synthetic provider, Git and SSH."""

import hashlib
import json
import re

from cloud_launch_support import BASELINE, Launch, allow_paid, paid_preset
from cloud_support import FakeTransport, finished, run_of, worker_status
from seeded_support import SEEDS, private_root, seed_file, seeded_cloud

from balatro_horizons.cloud import pool
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.cloud.seeded import run_seed, seeded_run
from balatro_horizons.results.report import infrastructure


class Transport(FakeTransport):
    def __init__(self):
        super().__init__()
        self.starts = []
        self.resets = []
        self.fail_reset = False
        self.reset_output = b"f" * 64

    def run(self, argv, **options):
        command = argv[-1]
        if "worker.py reset " in command:
            self.resets.append(command)
            return finished(argv, int(self.fail_reset), stdout=self.reset_output)
        if "worker.py game " in command:
            self.starts.append(command)
        if command.startswith("cat ") and "status.json" in command:
            game = re.search(r"/games/([^/]+)/status.json", command)[1]
            identity = {"game_id": game, "worker_id": run_of(argv), "assignment": 1}
            status = worker_status("finished", evidence=self.evidence)
            status["evidence_archive"].update(identity)
            return finished(argv, 0, stdout=json.dumps(status | identity).encode())
        return super().run(argv, **options)


def setup(tmp_path, width, count):
    cloud, _ = seeded_cloud(tmp_path, width)
    cloud.transport = Transport()
    controller = cloud.controller(channel=None)
    ids = [f"trial-{n}" for n in range(count)]
    choice = EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:count]))
    result = controller.launch_batch(ids, choice=choice, workers=width)
    assert [r["outcome"] for r in result] == ["launched"] * width, result
    return cloud, controller, ids


def test_spaces_fetches_once_per_machine_and_never_receives_game_inputs(tmp_path, monkeypatch):
    monkeypatch.setenv("BH_WORKER_SPACES", json.dumps(
        {"bucket": "example-workers", "key_id": "test-access", "secret": "test-secret"}))
    cloud, ctl, order = setup(tmp_path, 2, 5)
    ctl.supervise()
    reads = [json.loads(data) for step, _, data, _ in cloud.transport.calls if step == "fetch"]
    assert len(reads) == 4 and len(cloud.transport.resets) == 3
    assert all(set(entry) == {"url", "name", "bytes", "sha256"} for entry in reads)
    assert all(seed not in json.dumps(reads) for seed in SEEDS[:5])
    assert cloud.transport.steps().count("push_seed") == 5
    assert all(cloud.ledger.get_game(name).store_import == "imported" for name in order)


def test_cloud_workers_reads_an_imported_result_without_a_start_timestamp_as_played(tmp_path):
    from balatro_horizons.cloud.status import status_report

    cloud, ctl, order = setup(tmp_path, 1, 2)
    ctl.supervise()
    game = cloud.ledger.get_game(order[0])
    assert game.seeded_summary is not None and game.store_import == "imported"
    game.start_sent_at = None
    cloud.ledger.save_game(game)
    report = status_report(cloud.ledger, cloud.settings, ctl.clock())
    assert [g["state"] for g in report["benchmarks"][0]["games"]] == ["ended", "ended"]


def test_free_worker_pulls_without_peer_barrier(tmp_path):
    cloud, ctl, order = setup(tmp_path, 2, 5)
    first, slower = pool.read(cloud.ledger, order[0]).workers
    for _ in range(12):
        assert ctl.step(first) is None
    assert cloud.ledger.get(first).games == [order[0], *order[2:]]
    assert cloud.ledger.get(slower).games == [order[1]]
    assert len(cloud.transport.resets) == 3
    assert len(cloud.creates()) == 2
    ctl.supervise()
    assert all(not worker.live for worker in cloud.ledger.runs())
    assert [run_seed(cloud.settings, cloud.ledger.root, name) for name in order] == SEEDS[:5]
    assert len(cloud.transport.starts) == 5
    assert sum("worker.py setup " in cmd for cmd in cloud.transport.starts) == 2
    assert all(cloud.ledger.get_game(name).store_import == "imported" for name in order)
    assert pool.read(cloud.ledger, order[0]).state == "complete"
    for worker in cloud.ledger.runs():
        assert all(seeded_run(cloud.settings.seeded_root, name).attempt for name in worker.games)
        charges = [infrastructure(worker, game) for game in cloud.ledger.assigned(worker)]
        assert round(sum(charges), 6) == worker.settled_usd


def test_lost_start_reply_does_not_resend_a_benchmark_game(tmp_path):
    cloud, ctl, order = setup(tmp_path, 1, 2)
    worker, = pool.read(cloud.ledger, order[0]).workers
    cloud.transport.failures = {"start": "unreachable"}
    ctl.step(worker)
    assert cloud.ledger.get_game(order[0]).start_sent_at is not None
    assert cloud.ledger.get(worker).worker_started_at is None
    cloud.transport.failures = {}
    ctl.supervise()
    assert len(cloud.transport.starts) == len(order)
    assert cloud.transport.steps().count("push_seed") == len(order)
    assert pool.read(cloud.ledger, order[0]).state == "complete"


def test_reset_failure_never_pushes_the_next_seed(tmp_path):
    cloud, ctl, order = setup(tmp_path, 1, 3)
    cloud.transport.fail_reset = True
    cloud.transport.reset_output = b"private console text\nRESET_PROOF_KERNEL_KEYS\n"
    ctl.supervise()
    assert len(cloud.transport.starts) == 1
    assert cloud.transport.steps().count("push_seed") == 1
    assert cloud.ledger.get_game(order[1]).result == "reset_unverified"
    stopped = pool.read(cloud.ledger, order[0])
    assert stopped.state == "stopped"
    assert [e.reason for e in stopped.history if e.action == "reset_failed"] == [
        "RESET_PROOF_KERNEL_KEYS"]
    assert "private console" not in stopped.model_dump_json()
    from balatro_horizons.cloud.status import status_report

    report = status_report(cloud.ledger, cloud.settings, ctl.clock())
    assert report["benchmarks"][0]["reason"] == "RESET_PROOF_KERNEL_KEYS"
    assert [g["state"] for g in report["benchmarks"][0]["games"]] == ["ended", "not_run", "not_run"]


def test_an_unknown_reset_message_cannot_reach_the_ledger(tmp_path):
    cloud, ctl, order = setup(tmp_path, 1, 2)
    cloud.transport.fail_reset = True
    cloud.transport.reset_output = b"RESET_PROOF_" + SEEDS[0].encode()
    ctl.supervise()
    stopped = pool.read(cloud.ledger, order[0])
    assert [e.reason for e in stopped.history if e.action == "reset_failed"] == [
        "RESET_UNVERIFIED"]
    assert SEEDS[0] not in stopped.model_dump_json()
    assert len(cloud.transport.starts) == 1


def test_restart_before_first_send_stops_without_resend(tmp_path):
    cloud, _, order = setup(tmp_path, 1, 3)
    ctl = cloud.restarted(channel=None)
    ctl.recover()
    ctl.supervise()
    assert not cloud.transport.starts
    assert pool.read(cloud.ledger, order[0]).unclaimed() == order[1:]
    assert pool.read(cloud.ledger, order[0]).state == "stopped"


def test_restart_between_claim_and_worker_write_never_replays(tmp_path):
    cloud, _, order = setup(tmp_path, 1, 3)
    worker, = cloud.ledger.runs()
    worker.games.clear()  # Only the claim and the new game survived the crash.
    cloud.ledger.save(worker)
    ctl = cloud.restarted(channel=None)
    ctl.recover()
    ctl.supervise()
    assert cloud.ledger.get(worker.run_id).games == order[:1]
    assert cloud.ledger.get_game(order[0]).ended
    assert not cloud.transport.starts
    assert pool.read(cloud.ledger, order[0]).state == "stopped"


def deployment(tmp_path, monkeypatch, capsys, extra_presets="", *, allow_run_cap=False):
    root = private_root(tmp_path)
    path = root / "queues" / "fixed.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"seeds": SEEDS[:3]}))
    path.chmod(0o600)
    allow_paid(monkeypatch)
    presets = BASELINE + paid_preset("1") + "    reasoning_efforts: [low, medium]\n"
    queue = {"games": 3, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
             "max_model_cost_usd": 6, "allow_run_cap": allow_run_cap}
    launch = Launch(tmp_path, monkeypatch, capsys, presets + extra_presets,
                    max_concurrent_workers=4, max_run_hours=1,
                    seeded_root=root, benchmarks={"fixed": queue})
    launch.transport = Transport()
    return launch, path


def issue(launch, browser, variants, cap="6", workers=2, stake=None, **options):
    body = {"preset": "fixed", "count": workers,
            "benchmark": {"variants": variants, "model_cap": cap, **options}}
    if stake:
        body["stake"] = stake
    preview = browser.post("/api/cloud/launch/benchmark", json=body)
    assert preview.status_code == 200, preview.text
    quote = preview.json()
    assert not quote["refusals"], quote
    assert quote["terms"]["stake"] == (stake or "GOLD")
    response = launch.start(browser, quote | body, benchmark=body["benchmark"],
                            **({"stake": stake} if stake else {}))
    assert response.status_code == 202, response.text
    launch.started()
    key = quote["request_id"]
    view = launch.view(browser, key)
    assert view["state"] == "issued", view
    assert not any(seed in str(view) for seed in SEEDS)
    assert "sources" not in view["terms"] and "configs/" not in str(view["terms"])
    launch.confirmed(browser, key)
    return key


def test_dashboard_signs_interleaved_efforts_and_full_cap(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as browser:
        variants = [{"preset": "luna", "effort": level} for level in ("low", "medium")]
        key = issue(launch, browser, variants, workers=3)
        terms = launch.view(browser, key)["terms"]["benchmark"]
        assert (terms["workers"], terms["model_reserve_usd"]) == (3, 6)
        launch.started()
        assert launch.view(browser, key)["state"] == "admitted"
        assert not launch.clients


def test_dashboard_starts_and_finishes_a_private_queue(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as browser:
        key = issue(launch, browser, [{"preset": "baseline"}])
        launch.started("--allow-provider-calls")
        assert launch.view(browser, key)["final"]
        assert len(launch.creates()) == 2, launch.err
        assert len(launch.transport.starts) == 3
        assert pool.pools(launch.ledger)[0].state == "complete"
        assert all(" --stake GOLD " in command for command in launch.transport.starts)


def test_worker_budget_is_per_launch_signed_and_exact_at_the_boundary(tmp_path, monkeypatch, capsys):
    from cloud_launch_support import run_record

    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    launch.ledger.save(run_record("earlier", "torn_down", launch.clock(), settled=5))
    with launch.browser() as browser:
        catalog = browser.get("/api/cloud/launch/preview").json()["benchmarks"]
        assert catalog["infrastructure"] == {"budget_usd": 1.0, "per_worker_usd": 0.1, "max_workers": 4}
        agents = [{"preset": "baseline"}]
        body = {"preset": "fixed", "count": 3, "benchmark": {"variants": agents, "model_cap": "0"}}
        for budget, expected in [("0.299999", ["INFRASTRUCTURE_BUDGET"]), ("0.30", []),
                                 ("1.01", ["INFRASTRUCTURE_CAP_INVALID"])]:
            body["benchmark"]["infrastructure_cap"] = budget
            quote = browser.post("/api/cloud/launch/benchmark", json=body).json()
            assert quote["refusals"] == expected
        key = issue(launch, browser, agents, workers=3, infrastructure_cap="0.30")
        cost = launch.view(browser, key)["terms"]["infrastructure"]
        assert cost["budget_usd"] == cost["batch_usd"] == 0.3
        assert cost["remaining_after_usd"] == 0
        launch.started("--allow-provider-calls")
        assert len(launch.creates()) == 3
        status = browser.get("/api/cloud/status").json()
        assert status["benchmarks"][0]["infrastructure_cap_usd"] == 0.3
        assert status["budget_usd"]["remaining"] == 1
        assert status["budget_usd"]["historical_settled"] >= 5


def test_stake_is_signed_applied_on_reuse_and_scored_separately(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as browser:
        benchmark = {"variants": [{"preset": "baseline"}], "model_cap": "0"}
        body = {"preset": "fixed", "count": 1, "benchmark": benchmark}
        url = "/api/cloud/launch/benchmark"
        assert browser.post(url, json=body | {"stake": "bogus"}).status_code == 400
        quote = browser.post(url, json=body).json()
        assert launch.start(browser, quote | body, benchmark=benchmark, stake="BLUE").status_code == 409
        assert not launch.inbox()
        key = issue(launch, browser, benchmark["variants"], workers=1, stake="BLUE")
        assert launch.view(browser, key)["terms"]["stake"] == "BLUE"
        launch.started("--allow-provider-calls")
        assert len(launch.transport.starts) == 3
        assert all(" --stake BLUE " in command for command in launch.transport.starts)
        scores, = browser.get("/api/cloud/scores").json()
        status, = browser.get("/api/cloud/status").json()["benchmarks"]
        assert scores["stake"] == status["stake"] == "BLUE"
        assert not status["archived"]
        current, = pool.pools(launch.ledger)
        path = launch.ledger.root / "score-archive.json"
        path.write_text(json.dumps({"pools": [current.key], "studies": []}))
        assert browser.get("/api/cloud/scores").json() == []
        status, = browser.get("/api/cloud/status").json()["benchmarks"]
        assert status["archived"] and not any(g["scored"] for g in status["games"])
        assert pool.read(launch.ledger, current.key) == current


def test_panel_changes_after_signature_refuse_before_provider(tmp_path, monkeypatch, capsys):
    launch, path = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as browser:
        key = issue(launch, browser, [{"preset": "baseline"}])
        path.write_text(json.dumps({"seeds": SEEDS[1:4]}))
        launch.started("--allow-provider-calls")
        assert launch.view(browser, key)["state"] == "refused"
        assert not launch.clients


def test_multimodel_launch_uses_a_new_link_for_every_attempt(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys)
        with launch.browser() as browser:
            variants = [{"preset": "baseline"}, {"preset": "luna", "effort": "low"},
                        {"preset": "luna", "effort": "medium"}]
            issue(launch, browser, variants, workers=3)
            launch.started("--allow-provider-calls")
            record, = pool.pools(launch.ledger)
            games = [launch.ledger.get_game(name) for name in record.order]
            assert record.state == "complete", (launch.err, record.history)
            assert [g.model_run and g.model_run.reasoning_effort for g in games] == [
                None, "low", "medium"] * 3
            assert all(g.model_spend.final for g in games if g.model_run)
            assert len(launch.transport.tunnels) == 6
            assert len(launch.creates()) == 3
            assert len(launch.transport.starts) == 9
            for level in ("low", "medium"):
                assert sum(f"--reasoning-effort {level}" in cmd
                           for cmd in launch.transport.starts) == 3
            status = browser.get("/api/cloud/status").json()["benchmarks"][0]
            assert len(status["games"]) == 9 and status["queue"] == "fixed"
            assert [g["seed_number"] for g in status["games"]] == [1] * 3 + [2] * 3 + [3] * 3
            assert not status["model_pending"]
            assert not any(g["scored"] for g in status["games"])
            scores, = browser.get("/api/cloud/scores").json()
            assert [r["effort"] for r in scores["rows"]] == [None, "low", "medium"]
            assert all(r["valid"] == 0 and r["synthetic"] == 3 for r in scores["rows"])
            assert [r["variant"] for r in status["games"]] == [0, 1, 2] * 3
            assert not any(seed in str(status) for seed in SEEDS)
            assert [run_seed(launch.settings, launch.ledger.root, g.game_id) for g in games
                    ] == [seed for seed in SEEDS[:3] for _ in variants]


def test_cap_checks_every_game_before_preparation(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as browser:
        variants = [{"preset": "luna", "effort": level} for level in ("low", "medium")]
        request = {"preset": "fixed", "count": 1,
                   "benchmark": {"variants": variants, "model_cap": "5.999999"}}
        preview = browser.post("/api/cloud/launch/benchmark", json=request).json()
        assert preview["refusals"] == ["BENCHMARK_MODEL_CAP"]
        assert launch.start(browser, preview | request,
                            benchmark=request["benchmark"]).status_code == 409
        request["benchmark"]["variants"][0]["effort"] = "high"
        assert browser.post("/api/cloud/launch/benchmark", json=request).status_code == 400
        assert not launch.clients and not launch.inbox()


def test_stop_has_its_own_passkey_and_blocks_further_claims(tmp_path, monkeypatch, capsys):
    from cloud_launch_support import unb64

    from balatro_horizons.cloud.controller import Controller

    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    with launch.browser() as browser:
        key = issue(launch, browser, [{"preset": "baseline"}], workers=1)

        class StopAfterStart(Controller):
            def supervise(self):
                worker, = self.ledger.runs()
                assert self.step(worker.run_id) is None
                options = browser.get(f"/api/cloud/launch/stop/{key}").json()
                challenge = unb64(options["options"]["challenge"])
                url = "/api/cloud/launch/stop"
                body = {"request_id": key, "assertion": launch.passkey.assertion(b"other")}
                params = {"expires": options["expires_at"]}
                assert browser.post(url, params=params, json=body).status_code == 403
                body["assertion"] = launch.passkey.assertion(challenge)
                assert browser.post(url, params=params, json=body).json()["state"] == "draining"
                super().supervise()

        launch.controller_class = StopAfterStart
        launch.started("--allow-provider-calls")
        result, = pool.pools(launch.ledger)
        assert len(launch.transport.starts) == 1
        assert result.state == "stopped" and len(result.unclaimed()) == 2
        assert launch.ledger.get_game(result.key).store_import == "imported"


def test_pinned_results_panel_uses_primary_order_and_rejects_changed_map(
        tmp_path, monkeypatch, capsys):
    import pytest
    from results_support import CONDITIONS, Clean

    from balatro_horizons.cloud.launch.benchmark import panel_inputs
    from balatro_horizons.cloud.settings import Benchmark
    from balatro_horizons.results.plan import make_plan, plan_path

    launch, _ = deployment(tmp_path, monkeypatch, capsys)
    path = tmp_path / "panel.json"
    primary = [{"seed": f"ZZTEST{i:02}", "role": "primary", "deck": "RED" if i % 2 else "GHOST"}
               for i in range(1, 41)]
    rows = [primary[0], {"seed": "ZZTEST99", "role": "reserve", "deck": "RED"}, *primary[1:]]
    path.write_text(json.dumps({"inputs": rows}))
    plan = make_plan(launch.data, launch.settings, CONDITIONS[1:], 1, panel=path, checkout=Clean())
    key = plan["plan_id"]
    source = plan_path(launch.data, key)
    binding = Benchmark(plan_id=key, games=40, max_model_cost_usd=120,
                        sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    settings = launch.settings.model_copy(update={"benchmarks": {"fixed": binding}})
    inputs, policy, resolved, _ = panel_inputs(settings, launch.ledger, "fixed")
    assert policy is None and resolved == source
    assert [(r["seed"], r["deck"]) for r in inputs] == [(r["seed"], r["deck"]) for r in primary]
    private = settings.seeded_root / "results" / key / "map.json"
    private.write_text(private.read_text().replace("ZZTEST01", "ZZTEST80"))
    with pytest.raises(ValueError, match="RESULTS_COMMITMENT_MISMATCH"):
        panel_inputs(settings, launch.ledger, "fixed")


def test_generated_queue_is_private_repeatable_and_pinned(tmp_path, monkeypatch, capsys):
    from test_cloud_seeded_privacy import text_under

    root = private_root(tmp_path)
    queue = {"games": 3, "generate": True, "max_model_cost_usd": 0}
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE, seeded_root=root, max_run_hours=1,
                    benchmarks={"fixed": queue})
    launch.transport = Transport()
    path = root / "generated" / "fixed.json"
    with launch.browser() as browser:
        catalog = browser.get("/api/cloud/launch/preview").json()
        assert not path.exists()
        key = issue(launch, browser, [{"preset": "baseline"}], cap="0", workers=1)
        private = json.loads(path.read_bytes())
        assert path.stat().st_mode & 0o777 == 0o600
        assert len(set(private["seeds"])) == 3
        launch.started("--allow-provider-calls")
        record, = pool.pools(launch.ledger)
        assert record.state == "complete"
        assert [run_seed(launch.settings, launch.ledger.root, name)
                for name in record.order] == private["seeds"]
        scores, = browser.get("/api/cloud/scores").json()
        assert scores["rows"][0]["synthetic"] == 3
        assert scores["rows"][0]["win_rate"] is None and scores["paired"] == 0
        public = json.dumps([catalog, launch.view(browser, key), scores,
                             browser.get("/api/cloud/status").json()])
        for secret in [*private["seeds"], private["nonce"]]:
            assert secret not in public and secret not in text_under(launch.data)
        assert hashlib.sha256(path.read_bytes()).hexdigest() not in public
        key = issue(launch, browser, [{"preset": "baseline"}], cap="0", workers=1)
        assert json.loads(path.read_text()) == private
        private["seeds"].reverse()
        path.write_text(json.dumps(private))
        launch.started("--allow-provider-calls")
        assert launch.view(browser, key)["state"] == "refused"
        assert len(launch.creates()) == 1

        # A later preparation after a lost or changed file must not draw a new panel.
        for missing in (False, True):
            if missing:
                path.unlink()
            body = {"preset": "fixed", "count": 1, "benchmark": {
                "variants": [{"preset": "baseline"}], "model_cap": "0"}}
            quote = browser.post("/api/cloud/launch/benchmark", json=body).json()
            assert launch.start(browser, quote | body, benchmark=body["benchmark"]).status_code == 202
            launch.started()
            assert launch.view(browser, quote["request_id"])["state"] == "refused"
            assert path.exists() is not missing


def test_import_cannot_publish_a_seed_disguised_as_a_terminal_code(tmp_path):
    from cloud_support import episode_members, packed
    from test_cloud_seeded_privacy import text_under

    cloud, ctl, order = setup(tmp_path, 1, 1)
    cloud.transport.evidence = packed(episode_members(outcome=SEEDS[0]))
    ctl.supervise()
    assert cloud.ledger.get_game(order[0]).seeded_summary.outcome is None
    assert SEEDS[0] not in text_under(tmp_path / "data")


def test_a_reuse_that_fails_before_its_game_starts_holds_nothing_and_isnt_pending(
        tmp_path, monkeypatch, capsys):
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from balatro_horizons.cloud.model_spend import spend_path

    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys)
        with launch.browser() as browser:
            issue(launch, browser, [{"preset": "luna", "effort": "low"}], workers=1)
            launch.transport.fail_reset = True
            launch.started("--allow-provider-calls")
            record, = pool.pools(launch.ledger)
            assert record.state == "stopped", record.history
            games = [launch.ledger.get_game(name) for name in record.order]
            status = browser.get("/api/cloud/status").json()["benchmarks"][0]
            assert [g["state"] for g in status["games"]] == ["ended", "not_run", "not_run"]
            # The started game's spend is final. The failed reuse was assigned a model but
            # never started, so it opened no proxy and no spend book could reserve for it;
            # the last position was never assigned.
            assert games[0].model_spend.final
            failed = games[1]
            assert failed.result == "reset_unverified" and failed.start_sent_at is None
            assert failed.model_run and failed.model_spend is None
            assert not spend_path(launch.ledger.root, failed.game_id).exists()
            assert games[2] is None
            assert [g["model_pending"] for g in status["games"]] == [False, False, False]
            assert not status["model_pending"]
            assert status["exposure_usd"] == 0

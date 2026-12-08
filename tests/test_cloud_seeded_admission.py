"""Admission for seeded play batches, and for any batch, with no fixed count: the operator's
setting is the only count limit. The count, the seed file and the batch's worst case are
checked before any run record is read, run ID expanded, harness packed, tunnel opened or
provider called. All-or-nothing holds for admission; the creates still stop at the first
failure, and each run created before it stays supervised."""

import json
from concurrent.futures import wait

import pytest
from cloud_launch_support import BASELINE, Launch
from cloud_support import Cloud, cloud_settings
from pydantic import ValidationError

from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.cloud.provider import ProviderError

# Made-up seeds, never real ones.
SEEDS = [f"ZZSENTINEL{index:02d}" for index in range(8)]


def settings_of(**overrides):
    """Settings as the controller validates them; a count the code still caps fails here."""
    try:
        return cloud_settings(**overrides)
    except ValidationError as error:
        raise AssertionError(f"settings refused: {error.errors()[0]['msg']}") from None


def private_root(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def seed_file(tmp_path, seeds):
    path = tmp_path / "operator" / "seeds.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"seeds": seeds}))
    path.chmod(0o600)
    return path


def seeded_cloud(tmp_path, workers, seeded=True, **overrides):
    """A cloud whose data directory holds the ledger, with room for `workers` live runs and
    their worst case, and a private root beside the data directory."""
    root = private_root(tmp_path)
    worst = 2 * 0.1
    private = {"seeded_root": str(root)} if seeded else {}
    settings = settings_of(**{"max_concurrent_workers": workers,
                              "infrastructure_budget_usd": workers * worst + 0.01}
                           | private | overrides)
    return Cloud(tmp_path / "data" / "cloud", settings=settings), root


class Watched:
    """Counts every read of the ledger's run records."""

    def __init__(self, ledger):
        self.reads = []
        for name in ("get", "runs", "read"):
            setattr(ledger, name, self.counted(name, getattr(ledger, name)))

    def counted(self, name, read):
        def call(*arguments, **options):
            self.reads.append(name)
            return read(*arguments, **options)
        return call


def assert_nothing_touched(cloud, watched, calls_before):
    assert watched.reads == []
    assert cloud.provider.calls[calls_before:] == []
    assert cloud.git.commands == []
    assert cloud.transport.calls == []


def private_record(root, run_id):
    from balatro_horizons.cloud import seeded

    return seeded.seeded_run(root, run_id)


def bound(root, ref):
    from balatro_horizons.cloud import seeded

    return seeded.bound_seed(root, ref)


def test_six_seeded_runs_are_admitted_with_the_setting_at_six_each_with_its_own_seed(
        tmp_path):
    # Six fake workers is a regression test, not a capacity claim or a ceiling.
    cloud, root = seeded_cloud(tmp_path, 6)
    runs = [f"r{index}" for index in range(1, 7)]
    results = cloud.controller().launch_batch(
        runs, "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:6])))
    assert [result["outcome"] for result in results] == ["launched"] * 6, results
    refs = [private_record(root, run_id).seed_ref for run_id in runs]
    assert len(set(refs)) == 6
    assert [bound(root, ref) for ref in refs] == SEEDS[:6]
    assert [private_record(root, run_id).slot for run_id in runs] == list(range(6))
    # The shared ledger keeps that each run is seeded, and nothing that names its seed.
    for run_id in runs:
        record = cloud.ledger.get(run_id)
        assert (record.classification, record.seed_ref) == ("seeded", None)


def test_with_the_setting_at_three_a_batch_of_three_is_admitted_and_four_refused_unread(
        tmp_path):
    cloud, root = seeded_cloud(tmp_path, 3, infrastructure_budget_usd=5.0)
    admitted = cloud.controller().launch_batch(
        ["r1", "r2", "r3"], "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:4])))
    assert [result["outcome"] for result in admitted] == ["launched"] * 3

    again = Cloud(tmp_path / "again" / "cloud", settings=cloud.settings)
    watched, calls = Watched(again.ledger), len(again.provider.calls)
    results = again.controller().launch_batch(
        ["s1", "s2", "s3", "s4"], "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:4])))
    assert results == [{"outcome": "refused", "run_id": run_id, "reasons": ["CONCURRENCY_LIMIT"]}
                       for run_id in ("s1", "s2", "s3", "s4")]
    assert_nothing_touched(again, watched, calls)
    assert private_record(root, "s1") is None


REFUSALS = {
    "over-the-setting": (2, SEEDS[:3], ["r1", "r2", "r3"], {"infrastructure_budget_usd": 5.0},
                         "CONCURRENCY_LIMIT"),
    "too-few-seeds": (3, SEEDS[:2], ["r1", "r2", "r3"], {}, "SEED_FILE_TOO_SHORT"),
    "repeated-seed": (3, [SEEDS[0], SEEDS[1], SEEDS[0]], ["r1", "r2"], {},
                      "SEED_FILE_REPEATS_A_SEED"),
    "over-the-ceiling": (3, SEEDS[:3], ["r1", "r2", "r3"], {"infrastructure_budget_usd": 0.5},
                         "INFRASTRUCTURE_BUDGET"),
    # Any batch, seeded or not.
    "unseeded-over-the-setting": (2, None, ["r1", "r2", "r3"], {"infrastructure_budget_usd": 5.0},
                                  "CONCURRENCY_LIMIT"),
    "unseeded-over-the-ceiling": (3, None, ["r1", "r2", "r3"], {"infrastructure_budget_usd": 0.5},
                                  "INFRASTRUCTURE_BUDGET"),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_a_batch_is_refused_whole_before_any_record_read_pack_tunnel_or_provider_call(
        tmp_path, case):
    workers, seeds, runs, overrides, code = REFUSALS[case]
    cloud, root = seeded_cloud(tmp_path, workers, seeds is not None, **overrides)
    watched, calls = Watched(cloud.ledger), len(cloud.provider.calls)
    choice = EpisodeChoice() if seeds is None else EpisodeChoice(
        seed_file=seed_file(tmp_path, seeds))
    results = cloud.controller().launch_batch(runs, "play", choice)
    assert results == [{"outcome": "refused", "run_id": run_id, "reasons": [code]}
                       for run_id in runs]
    assert_nothing_touched(cloud, watched, calls)
    assert not (root / "refs").exists()


@pytest.mark.parametrize("unknown", [False, True], ids=["refused", "unknown"])
def test_the_provider_refusing_the_fourth_create_of_six_stops_the_creates_there(
        tmp_path, unknown):
    cloud, root = seeded_cloud(tmp_path, 6)
    provider, create = cloud.provider, cloud.provider.create_droplet

    def create_droplet(spec, **options):
        if spec.name == "bh-r4":
            # The account's Droplet limit refuses it, or the answer is lost.
            raise ProviderError("TRANSPORT_ERROR" if unknown else "HTTP_422")
        return create(spec, **options)

    provider.create_droplet = create_droplet
    runs, controller = [f"r{index}" for index in range(1, 7)], cloud.controller()
    results = controller.launch_batch(
        runs, "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:6])))
    # The refused create's teardown is its own first step.
    controller.tick()
    wait(list(controller.steps.values()))
    assert [result["outcome"] for result in results] == [
        "launched", "launched", "launched",
        "create_unresolved" if unknown else "create_failed", "refused", "refused"]
    # Runs 1 to 3 stay supervised, each holding its reservation.
    for run_id in runs[:3]:
        record = cloud.ledger.get(run_id)
        assert record.live and record.reserved_usd == cloud.settings.worst_case_usd
    fourth = cloud.ledger.get("r4")
    if unknown:
        # A create whose result is unknown keeps its exposure.
        assert (fourth.state, fourth.reserved_usd) == ("create_unresolved",
                                                       cloud.settings.worst_case_usd)
    else:
        assert fourth.state == "torn_down"
        # Its start was never sent, so its attempt is unplayed.
        assert private_record(root, "r4").attempt == "unplayed"
    # Runs 5 and 6 never started, and no seed is bound to them.
    for run_id in runs[4:]:
        assert (cloud.ledger.get(run_id), private_record(root, run_id)) == (None, None)
    assert len(list((root / "refs").iterdir())) == 4
    report = Ledger(cloud.root)
    assert sum(record.live for record in report.runs()) == (4 if unknown else 3)


def launch_with(tmp_path, monkeypatch, capsys, **settings):
    try:
        return Launch(tmp_path, monkeypatch, capsys, **settings)
    except ValidationError as error:
        raise AssertionError(f"settings refused: {error.errors()[0]['msg']}") from None


@pytest.mark.parametrize("workers", [3, 6])
def test_the_dashboard_offers_the_settings_count_and_refuses_one_over_before_expanding_ids(
        tmp_path, monkeypatch, capsys, workers):
    from balatro_horizons.cloud.launch import plan

    launch = launch_with(tmp_path, monkeypatch, capsys, max_concurrent_workers=workers,
                         infrastructure_budget_usd=10.0)
    expanded, run_ids = [], plan.run_ids

    def expanding(request_id, count):
        expanded.append(count)
        return run_ids(request_id, count)

    monkeypatch.setattr(plan, "run_ids", expanding)
    with launch.browser() as client:
        preview = launch.preview(client, count=workers)
        expanded.clear()
        over = client.get("/api/cloud/launch/preview",
                          params={"preset": "baseline", "count": workers + 1})
        started = launch.start(client, preview, count=workers + 1)
    assert (preview["slots"], [count["count"] for count in preview["counts"]]) == (
        workers, list(range(1, workers + 1)))
    assert preview["refusals"] == []
    assert (over.status_code, over.json().get("error")) == (400, "CLOUD_LAUNCH_COUNT_INVALID")
    assert (started.status_code, started.json().get("error")) == (
        400, "CLOUD_LAUNCH_COUNT_INVALID")
    assert expanded == []
    assert launch.inbox() == []


class StopsAtOnce(Controller):
    """Its supervision tears the batch down as soon as it begins."""

    def supervise(self):
        self.abandon()


def test_the_dashboard_previews_signs_and_launches_an_allowed_count_above_four(
        tmp_path, monkeypatch, capsys):
    launch = launch_with(tmp_path, monkeypatch, capsys, max_concurrent_workers=6,
                         max_run_hours=0.05, infrastructure_budget_usd=10.0)
    launch.controller_class = StopsAtOnce
    with launch.browser() as client:
        preview = launch.preview(client, count=6)
        request_id = launch.issued(client, "baseline", 6)
        launch.confirmed(client, request_id)
        launch.started("--allow-provider-calls")
    assert (preview["slots"], preview["refusals"], len(preview["terms"]["run_ids"])) == (
        6, [], 6)
    record = launch.record(request_id)
    assert [(run["outcome"], run["state"]) for run in record["runs"]] == [
        ("launched", "torn_down")] * 6
    assert len(launch.creates()) == 6


def test_the_launcher_refuses_a_signed_count_over_the_setting_before_expanding_ids(
        tmp_path, monkeypatch, capsys):
    from balatro_horizons.cloud.launch import plan

    launch = launch_with(tmp_path, monkeypatch, capsys, max_concurrent_workers=5,
                         infrastructure_budget_usd=10.0)
    with launch.browser() as client:
        request_id = launch.issued(client, "baseline", 5)
        launch.confirmed(client, request_id)
        # The operator lowers the setting after the owner signed.
        launch.write_settings(BASELINE, max_concurrent_workers=4)
        expanded, run_ids = [], plan.run_ids
        monkeypatch.setattr(plan, "run_ids", lambda *arguments: expanded.append(arguments)
                            or run_ids(*arguments))
        launch.started()
        view = launch.view(client, request_id)
    assert (view["code"], view["reasons"]) == (
        "CLOUD_LAUNCH_PLAN_CHANGED", ["CLOUD_LAUNCH_PLAN_CHANGED", "CONCURRENCY_LIMIT"])
    assert expanded == []
    assert launch.creates() == []

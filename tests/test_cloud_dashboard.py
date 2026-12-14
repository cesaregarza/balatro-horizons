"""The dashboard's cloud route and `bh cloud status` print one report, read fresh and honestly."""

import json
import shutil
from datetime import UTC, datetime

import pytest
from cloud_support import Cloud, cloud_settings
from fastapi.testclient import TestClient

from balatro_horizons.api import create_app, routes_cloud
from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud.settings import load_settings
from balatro_horizons.config import Config

ROUTE = "/api/cloud/status"
RUN_FIELDS = {"run_id", "batch_id", "state", "created_at", "deadline", "teardown_reason",
              "result", "results_copy", "store_import", "episode", "cost_usd", "reserved_usd",
              "settled_usd"}


@pytest.fixture
def cloud(store, tmp_path):
    """Records under the dashboard's data directory, and the controller's settings in a file
    of their own beside it."""
    settings = cloud_settings()
    (tmp_path / "cloud.yaml").write_text(json.dumps(settings.model_dump()))
    return Cloud(store.root / "cloud", settings=settings)


def bound_app(store, tmp_path):
    """The dashboard for the store's data directory, bound to the settings file `cloud` writes."""
    return create_app(store.root, Config(), cloud_config=tmp_path / "cloud.yaml")


def reviewed(monkeypatch, data_dir, *flags):
    """The app `bh --data-dir DATA_DIR review FLAGS` would serve, captured instead of listening."""
    apps = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: apps.append(app))
    try:
        code = main(["--data-dir", str(data_dir), "review", *flags])
    except SystemExit as stop:  # argparse refusing a flag the command does not know
        code = stop.code
    assert (code, len(apps)) == (0, 1)
    return apps[0]


def fetch(client):
    token = client.get("/api/bootstrap").json()["operator_token"]
    return client.get(ROUTE, headers={"X-BH-Operator": token})


def served(client):
    response = fetch(client)
    assert response.status_code == 200, response.text
    return response.json()


def printed(data_dir, config, capsys):
    capsys.readouterr()
    flags = ["--data-dir", str(data_dir), "--cloud-config", str(config)]
    assert main(["cloud", "status", *flags]) == 0
    return json.loads(capsys.readouterr().out)


def torn_down_run(cloud, run_id="r1"):
    """A finished run, so its cost is the settled amount and no clock changes it."""
    controller = cloud.launched(run_id)
    cloud.clock.advance(1800)
    controller.cancel(run_id, now=True)
    return cloud.assert_torn_down(run_id, "cancelled")


def without_read_time(report):
    return {key: value for key, value in report.items() if key != "read_at"}


def test_route_needs_the_operator_token(store, cloud):
    with TestClient(create_app(store.root, Config())) as client:
        assert client.get(ROUTE).status_code == 403


def test_nothing_recorded_is_said_plainly_and_nothing_is_created(store, cloud, tmp_path):
    assert not cloud.root.exists()
    with TestClient(bound_app(store, tmp_path)) as client:
        report = served(client)
    assert (report["launches"], report["refusals"], report["alerts"]) == ("ALLOWED", [], [])
    assert (report["runs"], report["inventory"]) == ([], None)
    assert report["budget_usd"]["total"] == cloud.settings.infrastructure_budget_usd
    assert not cloud.root.exists()


def test_the_report_names_the_ledger_only_while_it_is_where_it_was_minted(
        store, cloud, tmp_path, capsys):
    with TestClient(bound_app(store, tmp_path)) as client:
        assert served(client).get("ledger") == {"id": None, "state": "CLOUD_LEDGER_UNIDENTIFIED"}
    assert not cloud.root.exists()
    capsys.readouterr()
    flags = ["--data-dir", str(store.root), "--cloud-config", str(tmp_path / "cloud.yaml")]
    assert main(["cloud", "mint-identity", *flags]) == 0
    ledger_id = json.loads(capsys.readouterr().out)["ledger_id"]
    with TestClient(bound_app(store, tmp_path)) as client:
        assert served(client)["ledger"] == {"id": ledger_id, "state": "IDENTIFIED"}
    # A copy, identity file and all, is another store.
    copy = tmp_path / "copy"
    shutil.copytree(store.root, copy)
    app = create_app(copy, Config(), cloud_config=tmp_path / "cloud.yaml")
    with TestClient(app) as client:
        assert served(client)["ledger"] == {"id": None, "state": "CLOUD_LEDGER_IDENTITY_MOVED"}


def test_reading_existing_records_creates_no_directory_or_lock(store, cloud, tmp_path):
    torn_down_run(cloud)
    before = sorted(cloud.root.rglob("*"))
    with TestClient(bound_app(store, tmp_path)) as client:
        served(client)
    assert sorted(cloud.root.rglob("*")) == before


def test_each_alert_has_its_message_and_an_absolute_start_time(store, cloud, tmp_path):
    unmatched = cloud.provider.seed(cloud.settings.owner_tag)
    cloud.reconcile()
    with TestClient(bound_app(store, tmp_path)) as client:
        report = served(client)
    (alert,) = report["alerts"]
    assert (alert["code"], alert["droplet_id"]) == ("UNMATCHED_DROPLET", unmatched.id)
    assert alert["message"]
    assert datetime.fromisoformat(alert["since"]).utcoffset() is not None
    assert report["launches"] == "REFUSED" and "UNMATCHED_DROPLET" in report["refusals"]


def test_the_time_the_server_read_the_records_is_reported(store, cloud, tmp_path):
    before = datetime.now(UTC)
    with TestClient(bound_app(store, tmp_path)) as client:
        report = served(client)
    after = datetime.now(UTC)
    assert report.get("read_at") is not None
    assert before <= datetime.fromisoformat(report["read_at"]) <= after


def test_dashboard_and_cli_print_the_same_report(store, cloud, tmp_path, capsys):
    torn_down_run(cloud)
    with TestClient(bound_app(store, tmp_path)) as client:
        from_dashboard = served(client)
    from_cli = printed(store.root, tmp_path / "cloud.yaml", capsys)
    assert from_dashboard["runs"]
    assert without_read_time(from_dashboard) == without_read_time(from_cli)


def test_the_report_uses_the_controllers_settings_never_the_checked_in_ones(
    store, tmp_path, monkeypatch, capsys,
):
    # The $0.60 reservation fits a fresh launch even after an earlier worker settled.
    settings = cloud_settings(infrastructure_budget_usd=0.65, max_run_hours=3,
                              hourly_price_usd=0.2)
    stock = load_settings()
    for name in ("infrastructure_budget_usd", "max_run_hours", "hourly_price_usd"):
        assert getattr(settings, name) != getattr(stock, name), name
    config = tmp_path / "controller.yaml"
    config.write_text(json.dumps(settings.model_dump()))
    torn_down_run(Cloud(store.root / "cloud", settings=settings))
    with TestClient(reviewed(monkeypatch, store.root, "--cloud-config", str(config))) as client:
        from_dashboard = served(client)
    from_cli = printed(store.root, config, capsys)
    assert from_cli["budget_usd"]["total"] == from_cli["budget_usd"]["remaining"] == 0.65
    assert from_cli["budget_usd"]["historical_settled"] > 0
    assert from_cli["refusals"] == []
    assert without_read_time(from_dashboard) == without_read_time(from_cli)


def test_bound_to_the_controllers_directory_the_dashboard_shows_its_runs(
    store, tmp_path, monkeypatch, capsys,
):
    # The controller keeps a data directory of its own; the dashboard's usual store, `store`,
    # holds no cloud records.
    controller = tmp_path / "controller"
    cloud = Cloud(controller / "cloud")
    config = tmp_path / "controller.yaml"
    config.write_text(json.dumps(cloud.settings.model_dump()))
    torn_down_run(cloud)
    flags = ("--cloud-config", str(config))
    with TestClient(reviewed(monkeypatch, controller, *flags)) as client:
        report = served(client)
    with TestClient(reviewed(monkeypatch, store.root, *flags)) as client:
        assert served(client)["runs"] == []
    assert [run["run_id"] for run in report["runs"]] == ["r1"]
    assert without_read_time(report) == without_read_time(printed(controller, config, capsys))


def test_active_worker_reservation_is_separate_from_historical_cost_in_both_reports(
    store, cloud, tmp_path, monkeypatch, capsys,
):
    finished = torn_down_run(cloud)
    cloud.launched("r2")
    # Both reports read the fake clock, so the live run is read within its deadline.
    for module in (routes_cloud, cloud_cli):
        monkeypatch.setattr(module, "utc_now", cloud.clock)
    with TestClient(bound_app(store, tmp_path)) as client:
        reports = [served(client), printed(store.root, tmp_path / "cloud.yaml", capsys)]
    for report in reports:
        runs = report["runs"]
        assert [set(run) for run in runs] == [RUN_FIELDS, RUN_FIELDS]
        done, live = runs
        assert (done["cost_usd"], done["settled_usd"]) == (finished.settled_usd, finished.settled_usd)
        assert done["reserved_usd"] == finished.reserved_usd
        assert live["settled_usd"] is None and live["cost_usd"] >= live["reserved_usd"]
        budget = report["budget_usd"]
        assert budget["historical_settled"] == pytest.approx(done["cost_usd"])
        assert live["cost_usd"] == pytest.approx(budget["total"] - budget["remaining"], abs=1e-5)


@pytest.mark.parametrize("damaged", ["runs/r1.json", "unmatched/7.json", "inventory.json"])
def test_an_unreadable_record_is_a_named_error_never_an_empty_list(store, cloud, tmp_path,
                                                                  damaged):
    torn_down_run(cloud)
    path = cloud.root / damaged
    path.parent.mkdir(exist_ok=True)
    path.write_text("{not json")
    with TestClient(bound_app(store, tmp_path)) as client:
        response = fetch(client)
    assert (response.status_code, response.json()) == (503, {"error": "CLOUD_LEDGER_UNREADABLE"})


@pytest.mark.parametrize("content", [
    None, "controller_id: [", '{"controller_id": "x"}', '{"unknown_setting": 1}'])
def test_missing_or_bad_settings_are_a_named_error(store, cloud, tmp_path, content):
    path = tmp_path / "other.yaml"
    if content is not None:
        path.write_text(content)
    with TestClient(create_app(store.root, Config(), cloud_config=path)) as client:
        response = fetch(client)
    assert (response.status_code, response.json()) == (503, {"error": "CLOUD_SETTINGS_INVALID"})


@pytest.mark.parametrize("flags", [[], ["--view-only"]])
def test_without_a_settings_file_the_route_says_so_and_builds_no_report(
    store, cloud, monkeypatch, flags,
):
    torn_down_run(cloud)
    with TestClient(reviewed(monkeypatch, store.root, *flags)) as client:
        response = fetch(client)
    assert (response.status_code, response.json()) == (503, {"error": "CLOUD_SETTINGS_UNBOUND"})


def test_a_record_written_after_startup_appears_on_the_next_read(store, cloud, tmp_path):
    with TestClient(bound_app(store, tmp_path)) as client:
        assert served(client)["runs"] == []
        torn_down_run(cloud)
        assert [run["run_id"] for run in served(client)["runs"]] == ["r1"]
        cloud.launched("r2")
        assert [run["run_id"] for run in served(client)["runs"]] == ["r1", "r2"]


def test_an_edited_settings_file_shows_on_the_next_read(store, cloud, tmp_path, monkeypatch):
    config = tmp_path / "cloud.yaml"
    with TestClient(reviewed(monkeypatch, store.root, "--cloud-config", str(config))) as client:
        assert served(client)["budget_usd"]["total"] == cloud.settings.infrastructure_budget_usd
        raised = cloud.settings.model_copy(update={"infrastructure_budget_usd": 2.5})
        config.write_text(json.dumps(raised.model_dump()))
        assert served(client)["budget_usd"]["total"] == 2.5


def test_a_new_app_on_the_same_directory_returns_the_same_report(store, cloud, tmp_path):
    torn_down_run(cloud)
    with TestClient(bound_app(store, tmp_path)) as first:
        before = served(first)
    with TestClient(bound_app(store, tmp_path)) as second:
        after = served(second)
    assert before["runs"]
    assert without_read_time(before) == without_read_time(after)

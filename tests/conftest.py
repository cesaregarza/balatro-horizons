import httpx
import pytest
from test_campaign_budget import harness  # noqa: F401 - shared by the funding and Restore tests

from balatro_horizons.config import Config
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.baselines import Baseline
from balatro_horizons.harness.loop import Runner
from balatro_horizons.harness.money import Spending
from balatro_horizons.storage.journal import Store


@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline tests must use a mock HTTP transport")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


@pytest.fixture
def config():
    return Config()


@pytest.fixture
def workbench_config():
    return Config(workbench_enabled=True)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "data")


@pytest.fixture(params=["play", "certify"])
def job_kind(request):
    """Each kind of cloud job, so every path a run can take is tried for both."""
    return request.param


@pytest.fixture
def cloud(tmp_path, job_kind):
    from cloud_support import Cloud

    return Cloud(tmp_path / "cloud", kind=job_kind)


@pytest.fixture
def launch(tmp_path, monkeypatch, capsys):
    """A deployment for starting games from the dashboard, with the owner's passkey enrolled."""
    from cloud_launch_support import Launch

    return Launch(tmp_path, monkeypatch, capsys)


@pytest.fixture
def episode(store, config):
    private = {"seed": "DO_NOT_EXPORT_THIS_SEED", "config": config.model_dump()}
    return Runner(
        store,
        config,
        FakeGame(private["seed"]),
        Baseline("heuristic"),
        Spending.episode_only(
            store.root / "private_runs" / "test-spending.json",
            config.budgets.max_episode_cost_usd or 1,
        ),
    ).run(
        private=private
    )["episode_id"]


@pytest.fixture
def workbench_episode(store, workbench_config):
    private = {"seed": "DO_NOT_EXPORT_THIS_SEED", "config": workbench_config.model_dump()}
    return Runner(
        store, workbench_config, FakeGame(private["seed"]), Baseline("heuristic")
    ).run(private=private)["episode_id"]

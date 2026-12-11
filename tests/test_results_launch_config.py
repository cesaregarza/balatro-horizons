"""Pins the launch-recorded config path that a study plan's condition matching reads. A
results plan matches a seeded run's condition on `record.config or DEFAULT_CONFIG`, so the
controller's real launch must leave the ledger holding the path the condition names: unset
for the default config, the named path for a model's config."""

import httpx
import pytest
from model_support import FAKE_KEY, LUNA, Provider, allow_unix_sockets
from seeded_support import SEEDS, seed_file, seeded_cloud

from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.model_run import DEFAULT_CONFIG, EpisodeChoice, ModelLinks
from balatro_horizons.results.plan import Condition

HEURISTIC = {"agent": "heuristic", "config": DEFAULT_CONFIG}
LUNA_MODEL = {"agent": "luna6", "config": LUNA,
              "max_episode_cost_usd": 1.0, "max_batch_cost_usd": 5.0}


@pytest.mark.parametrize("arm", [HEURISTIC, LUNA_MODEL], ids=["default", "model-config"])
def test_a_seeded_launch_records_the_config_a_study_condition_names(
        tmp_path, monkeypatch, arm):
    allow_unix_sockets(monkeypatch)
    condition = Condition(name="arm", harness_commit="0" * 40, **arm)
    cloud, _ = seeded_cloud(tmp_path, 1, infrastructure_budget_usd=5.0)
    links = ModelLinks(cloud.root, cloud.transport,
                       AccessSettings.model_validate(cloud.access_file()),
                       environ={"OPENAI_API_KEY": FAKE_KEY},
                       upstream=httpx.Client(transport=httpx.MockTransport(Provider())))
    choice = EpisodeChoice(
        agent=condition.agent, config=condition.config, allow_paid=condition.agent != "heuristic",
        max_episode_cost_usd=condition.max_episode_cost_usd,
        max_batch_cost_usd=condition.max_batch_cost_usd,
        seed_file=seed_file(tmp_path, SEEDS[:1]))
    controller = cloud.controller(models=links, channel=None)
    try:
        launch = controller.launch("r1", choice=choice)
    finally:
        links.close_all()

    assert launch["outcome"] == "launched", launch
    assert (cloud.ledger.get("r1").config or DEFAULT_CONFIG) == condition.config

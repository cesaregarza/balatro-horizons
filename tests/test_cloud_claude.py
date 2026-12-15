"""Controller to worker to Claude via a real local socket and synthetic upstream."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from model_support import (
    FAKE_KEY,
    Droplet,
    Provider,
    allow_unix_sockets,
    harness_body,
    move_call,
    post_to,
)
from provider_transport import model_choice, stream_response
from seeded_support import SEEDS, seeded_cloud
from test_cloud_pool import deployment, issue
from test_cloud_seeded_model import ends, engine_reports, started

from balatro_horizons.cloud import pool
from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.launch.benchmark import catalog
from balatro_horizons.cloud.launch.plan import choice_of
from balatro_horizons.cloud.model_run import ChoiceRefused, EpisodeChoice, ModelLinks, episode_model
from balatro_horizons.cloud.settings import load_settings
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.harness.transport import ClaudeMessagesRuntime, model_presets

CLAUDE = "configs/claude.yaml"
SONNET = """  sonnet:
    agent: sonnet
    config: configs/claude.yaml
    paid: true
    max_episode_cost_usd: 1
    reasoning_efforts: [low, high, max]
"""
MIXED = [{"preset": "luna", "effort": "low"}, {"preset": "sonnet", "effort": "max"}]
PAID = "/v1/messages"
COUNT = PAID + "/count_tokens"
USAGE = {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 1000,
         "cache_creation_input_tokens": 200}


def test_example_offers_all_claude_models_and_each_can_afford_a_call(tmp_path):
    settings = load_settings(ROOT / "configs/cloud-benchmark.example.yaml")
    offered = catalog(settings)["agents"]
    assert {row["preset"] for row in offered} == set(settings.launch_presets)
    agents = [row for row in offered if row["model"] and row["model"].startswith("claude-")]
    assert len(agents) == 5
    for row in agents:
        assert row["efforts"] == ["low", "medium", "high", "xhigh", "max"]
        choice = choice_of(settings.launch_presets[row["preset"]], 3)
        config = load_config(ROOT / choice.config, machine=tmp_path / "absent")
        assert episode_model(config, choice)[0].model == row["model"]


def test_example_openai_versions_and_efforts_pass_cloud_admission(tmp_path):
    from balatro_horizons.harness.transport.openai import reasoning_efforts

    settings = load_settings(ROOT / "configs/cloud-benchmark.example.yaml")
    agents = [a for a in catalog(settings)["agents"] if (a["model"] or "").startswith("gpt-")]
    prices = {v["model"]: v for v in model_presets().values() if v["provider"] == "openai"}
    old = load_config(ROOT / "configs/luna-smoke.yaml", machine=tmp_path / "absent")
    prices["gpt-5.6-luna"] = old.models["luna"].model_dump()
    assert {a["model"] for a in agents} == set(prices)
    for agent in agents:
        choice = choice_of(settings.launch_presets[agent["preset"]], 40)
        config = load_config(ROOT / choice.config, machine=tmp_path / "absent")
        assert not config.budgets.paid_calls_enabled
        assert agent["efforts"] == list(reasoning_efforts(agent["model"], {}))
        for level in agent["efforts"]:
            model, _ = episode_model(config, replace(choice, reasoning_effort=level))
            assert model.settings["reasoning_effort"] == level
            assert model.model == agent["model"] and model.tool_history == agent.get("tool_history")
            for field, rate in prices[model.model].items():
                if field.endswith("_usd_per_million"):
                    assert getattr(model, field) == rate


def test_frozen_claude_presets_and_implicit_effort(tmp_path):
    config = load_config(ROOT / CLAUDE, machine=tmp_path / "absent")
    assert not config.budgets.paid_calls_enabled
    expected = {m["model"]: m for m in model_presets().values() if m["provider"] == "anthropic"}
    assert {m.model: m.model_dump() for m in config.models.values()} == expected
    for agent, model in config.models.items():
        model.settings.clear()
        choice = EpisodeChoice(agent, CLAUDE, True, 3, 3)
        selected, _ = episode_model(config, choice)
        assert selected.settings == expected[selected.model]["settings"]
    with pytest.raises(ChoiceRefused, match="REASONING_UNAVAILABLE"):
        episode_model(config, EpisodeChoice("sonnet", CLAUDE, True, 1, 1, reasoning_effort="none"))
    config.budgets.max_input_tokens_per_call = 100001
    with pytest.raises(ChoiceRefused, match="CLAUDE_LONG_CONTEXT"):
        episode_model(config, EpisodeChoice("haiku", CLAUDE, True, 1, 1))


def test_second_provider_key_required_before_launch(tmp_path, monkeypatch, capsys):
    launch, _ = deployment(tmp_path, monkeypatch, capsys, SONNET)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with launch.browser() as client:
        body = {"preset": "fixed", "count": 1, "benchmark": {"variants": MIXED, "model_cap": "6"}}
        preview = client.post("/api/cloud/launch/benchmark", json=body).json()
        assert launch.start(client, preview | body, benchmark=body["benchmark"]).status_code == 202
        launch.started()
        assert launch.record(preview["request_id"])["reasons"] == ["MODEL_KEY_MISSING"]
        assert not launch.clients and not launch.creates()


def test_single_worker_alternates_providers_and_records_efforts(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-test-key")
    with TemporaryDirectory() as short:
        launch, _ = deployment(Path(short), monkeypatch, capsys, SONNET)
        with launch.browser() as client:
            issue(launch, client, MIXED, workers=1)
            launch.started("--allow-provider-calls")
            record, = pool.pools(launch.ledger)
            assert record.state == "complete" and len(launch.creates()) == 1
            games = [launch.ledger.get_game(name) for name in record.order]
            assert [(g.model_run.provider, g.model_run.reasoning_effort) for g in games] == [
                ("openai", "low"), ("anthropic", "max")] * 3
            assert len({call[2] for call in launch.transport.calls if call[0] == "push_token"}) == 6
            assert all(g.model_spend.final for g in games)
            scores, = client.get("/api/cloud/scores").json()
            assert [(r["model"], r["effort"]) for r in scores["rows"]] == [
                ("gpt-6-luna", "low"), ("claude-sonnet-5-5", "max")]
            assert not any(seed in str(scores) for seed in SEEDS)


@pytest.fixture
def linked(tmp_path, monkeypatch):
    allow_unix_sockets(monkeypatch)
    cloud, root = seeded_cloud(tmp_path, 1, infrastructure_budget_usd=5.0)
    upstream = Provider()
    links = ModelLinks(cloud.root, cloud.transport, AccessSettings.model_validate(cloud.access_file()),
                       environ={"ANTHROPIC_API_KEY": FAKE_KEY},
                       upstream=httpx.Client(transport=httpx.MockTransport(upstream)))
    try:
        controller = started(cloud, root, links, tmp_path, upstream, agent="sonnet", config=CLAUDE)
        yield cloud, controller, upstream, links.links["r1"].proxy, links.token("r1")
    finally:
        links.close_all()


def claude_reply(request):
    messages = json.loads(request.content)["messages"]
    if len(messages) == 1:
        name, args = "calculate", {"expression": "2+2"}
    else:
        call = move_call(model_choice(json.loads(messages[0]["content"])))
        name, args = call["name"], json.loads(call["arguments"])
    return stream_response({"content": [
        {"type": "thinking", "thinking": "test", "signature": "signed-state"},
        {"type": "tool_use", "id": "toolu_current", "name": name, "input": args},
    ], "usage": USAGE}, "anthropic")


def test_seeded_claude_episode_through_worker_and_proxy(linked, tmp_path, monkeypatch, capsys):
    cloud, controller, upstream, proxy, token = linked
    engine_reports(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "controller-workspace")
    upstream.reply = claude_reply
    worker = Droplet(tmp_path / "droplet", cloud, monkeypatch)
    failure, archive = worker.run()
    printed = capsys.readouterr()
    ends(cloud, controller, worker, failure, archive)
    game = cloud.game("r1")
    assert not failure and game.result == "succeeded", (failure, game.result, proxy.book.spend.refusals)
    assert worker.watched[0][1]["ANTHROPIC_API_KEY"] == token
    assert "OPENAI_API_KEY" not in worker.watched[0][1]
    assert upstream.counted() and upstream.paid() and upstream.on_disk[0].boundary
    assert any(b"signed-state" in r.content for r in upstream.paid())
    for request in upstream.requests:
        assert request.url.host == "api.anthropic.com" and request.url.path in (COUNT, PAID)
        assert request.headers["x-api-key"] == FAKE_KEY
        assert request.headers["anthropic-workspace-id"] == "controller-workspace"
        assert "authorization" not in request.headers and "x-bh-attempt" not in request.headers
        assert json.loads(request.content)["output_config"] == {"effort": "high"}
        assert SEEDS[0].encode() not in request.content
    assert game.model_spend.paid_calls == len(upstream.paid())
    assert game.model_spend.measured_usd == pytest.approx(0.0013 * len(upstream.paid()))
    assert game.model_spend.final and not game.model_spend.exposure_usd
    visible = game.model_dump_json() + upstream.spend_file.read_text() + str(printed)
    assert not any(value in visible for value in (FAKE_KEY, token, SEEDS[0], "signed-state"))


def test_rejects_mismatched_or_private_requests_before_any_upstream_call(linked):
    _, _, upstream, proxy, token = linked
    body = harness_body(proxy.model, proxy.limits)

    def post(payload, path=PAID, **opts):
        return post_to(proxy.socket_path, payload, path=path, token=token, **opts)

    assert post(body, "/v1/responses", headers={"x-api-key": token}).status_code == 404
    assert post(body, headers={"x-api-key": "wrong"}).status_code == 401
    for change in ({"model": "claude-opus-5-5"}, {"output_config": {"effort": "max"}},
                   {"thinking": {"type": "disabled"}}, {"tools": [{"type": "web_search"}]},
                   {"messages": [{"role": "user", "content": SEEDS[0].lower()}]}):
        changed = body | change
        assert post(changed).status_code == 400
        assert post(ClaudeMessagesRuntime.count_payload(changed), COUNT).status_code == 400
    for change in ({"stream": False}, {"max_tokens": 90000}, {"service_tier": "priority"}):
        assert post(body | change).status_code == 400
    changed = deepcopy(body)
    changed["system"][0]["cache_control"]["ttl"] = "1h"
    assert post(changed).status_code == 400
    changed = deepcopy(body)
    changed["messages"].append({"role": "assistant", "content": [{"type": "thinking"}]})
    assert post(changed).json()["code"] == "MODEL_REASONING_REPLAY_UNVERIFIED"
    assert not upstream.requests and not proxy.book.spend.boundary


def test_each_claude_refusal_names_its_check_only_in_the_spend_file(linked):
    _, _, upstream, proxy, token = linked
    body = harness_body(proxy.model, proxy.limits)
    cached = deepcopy(body)
    cached["system"][0]["cache_control"]["ttl"] = "1h"
    first = deepcopy(body)
    first["messages"][0]["content"] = [{"type": "text", "text": "x"}]
    cases = [(body | {"model": "claude-opus-5-5"}, "model"), (body | {"stream": False}, "stream"),
             (body | {"service_tier": "priority"}, "service_tier"),
             (body | {"metadata": {}}, "request_fields"),
             (body | {"tools": [{"type": "web_search"}]}, "tools"), (cached, "system"),
             (first, "first_turn"),
             (body | {"messages": [{"role": "user", "content": SEEDS[0].lower()}]}, "private_seed")]
    for payload, check in cases:
        before = dict(proxy.book.spend.refusal_checks)
        reply = post_to(proxy.socket_path, payload, path=PAID, token=token)
        assert reply.status_code == 400 and reply.json() == {"code": "MODEL_REQUEST_UNSUPPORTED"}
        assert proxy.book.spend.refusal_checks == before | {check: before.get(check, 0) + 1}
    assert not upstream.requests


def test_price_unknown_holds_reservation_and_cannot_overspend(linked):
    _, _, upstream, proxy, token = linked
    body = harness_body(proxy.model, proxy.limits)
    upstream.counts = [proxy.limits.max_input_tokens_per_call]
    upstream.reply = stream_response({"usage": {"input_tokens": 100}}, "anthropic")

    def send():
        return post_to(proxy.socket_path, body, path=PAID, token=token)

    assert send().json()["code"] == "MODEL_INPUT_OVER_LIMIT"
    assert send().status_code == 200
    upstream.reply = stream_response({"usage": USAGE | {"service_tier": "priority"}}, "anthropic")
    assert send().status_code == 200
    assert send().json()["code"] == "MODEL_RUN_CAP"
    assert len(upstream.paid()) == 2
    assert proxy.book.totals().exposure_usd == 0.8192
    assert proxy.book.totals().measured_usd == 0

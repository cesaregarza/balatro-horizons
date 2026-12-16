"""Real controller socket, synthetic game and provider. No shared worker filesystem."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from model_support import FAKE_KEY, FAKE_TOKEN, REASONING, allow_unix_sockets, luna_config
from provider_transport import model_choice, with_input_count
from test_cloud_claude import claude_reply
from test_live_engine_recovery import SEED, play  # noqa: F401
from test_openai_luna import response

from balatro_horizons import service
from balatro_horizons.cli.batch import guard_game, guard_pair, guard_soul
from balatro_horizons.cloud.model_proxy import ModelProxy
from balatro_horizons.cloud.model_spend import RunBudget, SpendBook
from balatro_horizons.cloud.progress import Position, Session
from balatro_horizons.cloud.run_facts import coverage
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.harness.launch_pair import config_pair
from balatro_horizons.harness.soul import POLICY
from balatro_horizons.harness.transport import DirectProvider
from balatro_horizons.harness.transport.base import PROGRESS_PATH, PROXY_SOCKET
from balatro_horizons.review.service import ReviewService
from balatro_horizons.storage.journal import Store


@pytest.fixture
def workers(play, harness, monkeypatch, tmp_path):  # noqa: F811
    allow_unix_sockets(monkeypatch)
    monkeypatch.setattr(service, "DirectProvider", DirectProvider)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_TOKEN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_TOKEN)
    config = harness.config
    config.environment.stake = "GOLD"
    config.models["luna"].tool_history = "calls"
    play.config = config
    play.fail = "worker"
    play.position = Position(tmp_path / "controller" / "position")
    play.budget = RunBudget(1_000_000)
    play.spends = []
    play.upstream = []

    def receive(request):
        body = json.loads(request.content)
        harness.calls.append(body)
        if request.url.path == "/v1/messages":
            return claude_reply(request)
        context = json.loads(next(m["content"] for m in body["input"] if m.get("role") == "user"))
        operation = model_choice(context)
        if len(harness.calls) == 1:
            operation = {"kind": "arithmetic", "expression": "2+2"}
        if len(harness.calls) == 2:
            operation["note_update"] = {"key": "plan", "text": "keep pairs"}
        reply = response(operation)
        if body["model"] == "gpt-6-luna":
            reply.update(model=body["model"])
            reply["output"][0] = REASONING
        return httpx.Response(200, json=reply)

    def upstream(request):
        assert request.url.path != PROGRESS_PATH
        play.upstream.append(request.url.path)
        if request.url.path == "/v1/responses" and getattr(play, "truncate_once", False):
            play.truncate_once = False
            return httpx.Response(200, content=b"", headers={"content-type": "text/event-stream"})
        return with_input_count(receive)(request)

    def launch():
        number = len(play.spends)
        name = f"attempt-{number}"
        work = tmp_path / name
        store = Store(work / "store")
        owner = service.RunService(store, ReviewService(store))
        guard_pair(owner, config_pair(config))
        guard_game(owner, SEED, work / "boundary")
        guard_soul(owner, POLICY, name)
        model = config.models["luna"]
        book = SpendBook(tmp_path / name / "spend.json", name, model.model,
                         1_000_000, seeded=True, budget=play.budget)
        with TemporaryDirectory() as short, httpx.Client(transport=httpx.MockTransport(upstream)) as client:
            socket = Path(short) / "proxy.sock"
            monkeypatch.setenv(PROXY_SOCKET, str(socket))
            session = Session(play.position)
            proxy = ModelProxy(book, model, config.budgets, FAKE_KEY, FAKE_TOKEN, socket,
                               upstream=client, private_seed=SEED, progress=session)
            proxy.start()
            try:
                result = owner.execute(config, "luna", SEED)
            finally:
                proxy.close()
            play.replayed = session.replayed
            play.spends.append(book.totals())
        eid = result["episode_id"]
        play.events = store.events(eid)
        play.folder = store.episode_path(eid, True)
        play.coverage = coverage(store, eid, result, play.events, name, POLICY)
        return result

    play.launch = launch
    return play


def test_worker_loss_continues_the_position_without_rebuying_a_decision(workers):
    w = workers
    first = w.launch()
    assert first["outcome"] == "INFRASTRUCTURE_FAILURE"
    assert len(w.position.hashes) == 3, (first["reason"], w.spends)
    assert w.spends[0].paid_calls == len(w.calls) == 4
    previous = w.games[0].moves
    w.fail = None
    result = w.launch()
    assert result["outcome"] == "WIN", (result["reason"], w.spends)
    moves = w.games[-1].moves
    assert [m[:2] for m in moves[:3]] == [m[:2] for m in previous]
    assert [m[2] for m in moves[:3]] == [4] * 3
    assert result["provider_calls"] == len(w.calls) == len(moves) + 1
    assert sum(s.paid_calls for s in w.spends) == len(w.calls)
    assert sum(s.count_calls for s in w.spends) == len(w.calls)
    assert w.budget.committed == 440 * len(w.calls)
    assert w.replayed.measured == 440 * 4 and w.replayed.actions == 3
    assert w.coverage.observations == len(moves) + 1
    assert sum(e["type"] == "run_note" for e in w.events) == 1
    assert sum(e["type"] == "helper_result" for e in w.events) == 1
    assert "note_event_id" not in str(w.calls) and "operation_event_id" not in str(w.calls)
    assert (w.folder / "replay-complete.json").is_file()
    assert SEED not in str(w.calls) + str(w.events)
    for path in w.position.folder.iterdir():
        assert path.stat().st_mode & 0o077 == 0
        assert not any(value in path.read_text() for value in [SEED, FAKE_KEY, FAKE_TOKEN])


def test_max_keeps_the_incomplete_stream_charge_without_repeating_the_retry(workers, tmp_path):
    w = workers
    model = luna_config(tmp_path).models["luna6"]
    model.settings["reasoning_effort"] = "max"
    w.config.models["luna"] = model
    w.truncate_once = True
    w.at = 1
    first = w.launch()
    assert len(w.position.hashes) == 2, (first["reason"], w.spends)
    assert w.spends[0].exposure_usd > 0 and w.spends[0].paid_calls == 4
    assert REASONING in w.calls[1]["input"] and w.calls[1]["reasoning"]["effort"] == "max"
    w.fail = None
    result = w.launch()
    assert result["outcome"] == "WIN", result["reason"]
    assert result["provider_calls"] == len(w.calls) + 1 == sum(s.paid_calls for s in w.spends)
    assert w.replayed.held == round(w.spends[0].exposure_usd * 1e6)
    assert w.spends[1].exposure_usd == 0
    assert sum(e["type"] == "provider_error" for e in w.events) == 1


def test_claude_replays_signed_helper_turns_offline(workers):
    w = workers
    w.config.models["luna"] = load_config(ROOT / "configs/claude.yaml").models["sonnet"]
    w.at = 1
    first = w.launch()
    assert len(w.position.hashes) == 2, (first["reason"], w.spends)
    w.fail = None
    result = w.launch()
    assert result["outcome"] == "WIN", (result["reason"], w.spends)
    assert result["provider_calls"] == len(w.calls) == 2 * result["committed_actions"]
    assert sum(s.paid_calls for s in w.spends) == len(w.calls)
    assert sum(s.count_calls for s in w.spends) == len(w.calls)
    assert w.replayed.actions == 2 and w.coverage.observations == result["committed_actions"] + 1


def test_repeated_worker_losses_keep_advancing_under_one_budget(workers):
    w = workers
    w.at = 0
    w.launch()
    w.at = 2
    w.launch()
    assert w.replayed.actions == 1
    w.fail = None
    result = w.launch()
    assert result["outcome"] == "WIN"
    assert w.replayed.actions == 3 and w.replayed.measured == 4 * 440
    assert result["provider_calls"] == len(w.calls) == result["committed_actions"] + 1
    assert w.budget.committed == len(w.calls) * 440


@pytest.mark.parametrize("fault", ["private", "public", "missing_frame", "damaged", "protocol",
                                   "replay_soul", "seed"])
def test_mismatch_stops_before_even_a_token_count(workers, fault):
    w = workers
    w.at = 1
    w.launch()
    assert len(w.position.hashes) == 2
    before = w.upstream.copy()
    frame = w.position.folder / "1.json"
    if fault == "damaged":
        frame.write_bytes(frame.read_bytes().replace(b"mock_call", b"different"))
    elif fault == "missing_frame":
        frame.unlink()
    elif fault == "protocol":
        w.config.models["luna"].settings["reasoning_effort"] = "low"
    w.fault, w.fail = fault, None
    result = w.launch()
    assert result["outcome"] == ("SOUL_STOP" if fault == "replay_soul"
                                  else "INFRASTRUCTURE_FAILURE")
    assert w.coverage is None and w.upstream == before
    assert w.spends[-1].paid_calls == w.spends[-1].count_calls == 0
    assert not (w.folder / "replay-complete.json").exists()

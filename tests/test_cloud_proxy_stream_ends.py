"""A stream through the model proxy keeps its ending: a stream the provider ended cleanly
before its final event reaches the worker as that clean early end, which the harness sends
again as a new attempt, while a stream the proxy cut, on its byte cap or on a failed
upstream read, reaches the worker as a lost response, never sent again. A fake provider
stands behind the proxy; the worker is the real runtime on its socket."""

import json
import socket

import httpx
import pytest
from model_support import (
    FAKE_TOKEN,
    World,
    allow_unix_sockets,
    completed,
    events_of,
    harness_body,
    luna_config,
    model_reply,
    paid,
)
from runner_support import episode_spending
from test_cloud_model_proxy import dispatched, through_the_proxy

from balatro_horizons.cloud import model_proxy
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.loop import Runner

SSE = {"content-type": "text/event-stream"}
# The reservation of a decision's first request at the fake provider's default count.
FIRST = 16_397


@pytest.fixture(autouse=True)
def unix_sockets(monkeypatch):
    allow_unix_sockets(monkeypatch)


def world(tmp_path, cap=1_000_000):
    config = luna_config(tmp_path)
    return World(tmp_path, config.models["luna6"], paid(config.budgets), cap)


class Parts(httpx.SyncByteStream):
    """A stream sent in `parts`, then ended by `error` if one is given."""

    def __init__(self, *parts, error=None):
        self.parts, self.error = parts, error

    def __iter__(self):
        yield from self.parts
        if self.error is not None:
            raise self.error


def streamed(*parts, error=None):
    return httpx.Response(200, headers=SSE, stream=Parts(*parts, error=error))


def cut():
    return events_of(completed(), cut=True).encode()


def inside_a_character():
    """A clean end two bytes into a three-byte character of a data line."""
    return cut() + 'data: {"type": "€'.encode()[:-1]


def run(luna, store, monkeypatch):
    config, policy = through_the_proxy(luna, monkeypatch)
    runner = Runner(store, config, FakeGame(), policy, episode_spending(store, config))
    monkeypatch.setattr(runner.stop, "wait", lambda delay: False)
    summary = runner.run()
    return summary, store.events(summary["episode_id"])


def after_first_error(events):
    """The events from the first provider error to the request that follows it."""
    start = next(i for i, event in enumerate(events) if event["type"] == "provider_error")
    end = next(i for i, event in enumerate(events)
               if i > start and event["type"] == "provider_request")
    return events[start:end]


@pytest.mark.parametrize("ending", [cut, inside_a_character],
                         ids=["between events", "inside a character"])
def test_a_clean_early_end_is_sent_again_as_a_new_attempt(ending, tmp_path, store,
                                                          monkeypatch):
    luna = world(tmp_path)
    luna.provider.replies = [httpx.Response(200, headers=SSE, content=ending())]
    luna.provider.reply = model_reply()
    summary, events = run(luna, store, monkeypatch)
    assert summary["outcome"] == "WIN"
    (first, broken), (again, retried) = dispatched(luna)[:2]
    assert json.loads(first.content) == json.loads(again.content) and broken != retried
    final = luna.spend().attempts
    assert (final[broken].state, final[broken].reserved_micro_usd) == ("exposure", FIRST)
    assert final[retried].state == "measured"
    (error,) = [event["payload"] for event in events if event["type"] == "provider_error"]
    assert error["code"] == "PROVIDER_STREAM_INCOMPLETE"
    # The partial reply carried a whole tool call; nothing was done with it.
    assert {event["type"] for event in after_first_error(events)} <= {
        "provider_error", "provider_input_check", "provider_reservation"}


CUTS = {
    "byte cap": lambda: streamed(cut(), b"x" * 64),
    "read error": lambda: streamed(cut(), error=httpx.ReadError("dropped")),
    "read timeout": lambda: streamed(cut(), error=httpx.ReadTimeout("slow")),
}


@pytest.mark.parametrize("answer", CUTS.values(), ids=CUTS)
def test_a_stream_the_proxy_cut_is_a_lost_response_and_never_sent_again(answer, tmp_path,
                                                                         store, monkeypatch):
    monkeypatch.setattr(model_proxy, "PROVIDER_MESSAGE_BYTES", len(cut()) + 8)
    luna = world(tmp_path)
    luna.provider.replies = [answer()]
    luna.provider.reply = model_reply()
    summary, events = run(luna, store, monkeypatch)
    assert (summary["outcome"], summary["reason"]) == ("INFRASTRUCTURE_FAILURE",
                                                       "PROVIDER_RESPONSE_LOST")
    assert summary["provider_calls"] == 1 and len(luna.provider.paid()) == 1
    assert [attempt.state for attempt in luna.spend().attempts.values()] == ["exposure"]


def test_a_retry_the_runs_cap_cannot_cover_is_never_dispatched(tmp_path, store, monkeypatch):
    luna = world(tmp_path, cap=FIRST + FIRST // 2)
    luna.provider.replies = [httpx.Response(200, headers=SSE, content=cut())]
    luna.provider.reply = model_reply()
    summary, _ = run(luna, store, monkeypatch)
    assert summary["outcome"] == "BUDGET_EXHAUSTED" and summary["reason"] == "MODEL_RUN_CAP"
    assert len(luna.provider.paid()) == 1
    assert [attempt.state for attempt in luna.spend().attempts.values()] == ["exposure"]
    assert luna.spend().refusals == {"MODEL_RUN_CAP": 1}


AT_ONCE = {
    "invalid bytes": (b"data: \xff\xfe\n\n", "PROVIDER_STREAM_INVALID"),
    "permanent error event": (b'data: {"type": "error", "code": "invalid_request_error"}\n\n',
                              "PROVIDER_STREAM_ERROR"),
}


@pytest.mark.parametrize("name", AT_ONCE)
def test_a_stream_that_broke_its_rules_ends_the_game_at_once(name, tmp_path, store,
                                                             monkeypatch):
    tail, code = AT_ONCE[name]
    luna = world(tmp_path)
    luna.provider.replies = [streamed(cut(), tail, events_of(completed()).encode())]
    luna.provider.reply = model_reply()
    summary, _ = run(luna, store, monkeypatch)
    assert (summary["reason"], summary["provider_calls"]) == (code, 1)
    assert len(luna.provider.paid()) == 1


def test_a_transient_error_event_passes_through_and_is_sent_again(tmp_path, store,
                                                                   monkeypatch):
    luna = world(tmp_path)
    error = b'data: {"type": "error", "code": "server_error"}\n\n'
    luna.provider.replies = [streamed(cut(), error, events_of(completed()).encode())]
    luna.provider.reply = model_reply()
    summary, _ = run(luna, store, monkeypatch)
    assert summary["provider_calls"] > 1 and len(luna.provider.paid()) > 1


def waited(luna, store, monkeypatch):
    """As `run`, with each retry's wait recorded instead of slept."""
    config, policy = through_the_proxy(luna, monkeypatch)
    runner = Runner(store, config, FakeGame(), policy, episode_spending(store, config))
    waits = []
    monkeypatch.setattr(runner.stop, "wait", lambda delay: waits.append(delay) or False)
    return runner.run(), waits


def roomy(tmp_path):
    """A world whose caps cover every attempt's reservation, so each schedule runs out."""
    config = luna_config(tmp_path)
    return World(tmp_path, config.models["luna6"], paid(config.budgets, episode=20, batch=50),
                 50_000_000)


UNREACHABLE = httpx.ConnectError("refused")
OVERLOADED = httpx.Response(503, json={"error": {"code": "server_is_overloaded"}})


@pytest.mark.parametrize(("failing", "code"), [
    ("replies", "MODEL_UPSTREAM_UNREACHABLE"), ("counts", "MODEL_COUNT_UNAVAILABLE")],
    ids=["upstream unreachable", "count unavailable"])
def test_the_proxys_own_refusals_keep_the_short_schedule(failing, code, tmp_path, store,
                                                         monkeypatch):
    luna = roomy(tmp_path)
    if failing == "replies":
        luna.provider.replies = [UNREACHABLE] * 3
    else:
        # The worker's own count passes; each attempt's reservation count fails.
        luna.provider.counts = [100] + [UNREACHABLE] * 3
    summary, waits = waited(luna, store, monkeypatch)
    assert (summary["reason"], summary["provider_calls"], waits) == (code, 3, [1, 2])
    # A failed reservation count sends no paid request upstream at all.
    assert failing == "replies" or luna.provider.paid() == []


def test_a_relayed_upstream_overload_follows_the_overload_schedule(tmp_path, store,
                                                                   monkeypatch):
    luna = roomy(tmp_path)
    luna.provider.replies = [OVERLOADED] * 5
    summary, waits = waited(luna, store, monkeypatch)
    assert (summary["reason"], summary["provider_calls"]) == ("PROVIDER_HTTP_503", 5)
    assert len(waits) == 4 and all(
        base * 0.8 <= wait <= base * 1.2 for wait, base in zip(waits, [5, 10, 20, 40],
                                                               strict=True))
    assert len(luna.provider.paid()) == 5


@pytest.mark.parametrize("code", [
    "api_key_spend_limit_exceeded", "project_spend_limit_exceeded",
    "organization_spend_limit_exceeded", "rate_limit_exceeded"])
def test_a_relayed_spend_limit_429_ends_the_game_and_a_rate_limit_429_retries(
        code, tmp_path, store, monkeypatch):
    luna = roomy(tmp_path)
    luna.provider.replies = [httpx.Response(429, json={"error": {"code": code}})] * 3
    summary, waits = waited(luna, store, monkeypatch)
    calls = 3 if code == "rate_limit_exceeded" else 1
    assert (summary["reason"], summary["provider_calls"]) == ("PROVIDER_HTTP_429", calls)
    assert len(luna.provider.paid()) == calls and waits == [1, 2][:calls - 1]


def test_the_proxy_closes_a_connection_after_one_answer(tmp_path):
    luna = world(tmp_path)
    payload = json.dumps(luna.proxy.runtime.count_payload(
        harness_body(luna.model, luna.limits))).encode()
    request = (b"POST /v1/responses/input_tokens HTTP/1.1\r\nHost: model-proxy\r\n"
               b"Authorization: Bearer " + FAKE_TOKEN.encode() + b"\r\n"
               b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(str(luna.proxy.socket_path))
        # The client leaves its side open, as an HTTP/1.1 client may to send again.
        connection.sendall(request)
        chunks = []
        while chunk := connection.recv(65536):
            chunks.append(chunk)
    reply = b"".join(chunks)
    assert reply.startswith(b"HTTP/1.1 200 ") and reply.count(b"HTTP/1.1 ") == 1
    assert b"\r\nConnection: close\r\n" in reply and reply.endswith(b"0\r\n\r\n")
    assert len(luna.provider.counted()) == 1

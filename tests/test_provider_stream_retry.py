"""A provider stream that ends cleanly before its final event is retried like any other
transient transport failure: a new reservation for each attempt under the episode's cost
cap, the broken attempt's reservation kept as exposure, every attempt counted against the
call limit, and the same attempt bound and backoff. Each broken stream's error record
names the bytes received and the seconds it ran. A stream that carried an error with a
code that is never retried, broke its own rules or hit the harness's own cap still ends
the game at once."""

import json

import httpx
import pytest
from provider_transport import stream_response, with_input_count
from test_claude_support import context
from test_native_provider_retries import abort_response
from test_provider_continuations import model

from balatro_horizons.config import Config, Limits
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.loop import Runner
from balatro_horizons.harness.money import Spending, reservation_usd
from balatro_horizons.harness.transport import DirectProvider, ProviderFailure, sse

PROVIDERS = ["openai", "anthropic"]
SSE = {"content-type": "text/event-stream"}


def frame(event):
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


def complete(provider):
    """The provider's full stream for a turn that aborts the run."""
    return stream_response(abort_response(provider), provider).content.decode()


def early_end(provider):
    """A stream that opened and then ended cleanly before its final event."""
    if provider == "openai":
        return frame({"type": "response.created",
                      "response": {"id": "mock-response", "status": "in_progress", "output": []}})
    full = complete(provider)
    return full[:full.rindex("event: message_stop")]


def raw(text):
    data = text if isinstance(text, bytes) else text.encode()
    return httpx.Response(200, headers=SSE, content=data)


def episode(store, monkeypatch, provider, replies, cap=5, stopped=False, **settings):
    """A run whose generation calls are answered by `replies` in turn, its last repeated,
    with the backoff's waits recorded instead of slept, or, `stopped`, with the run's stop
    arriving during the first; `settings` go on its limits."""
    limits = Limits(paid_calls_enabled=True, max_episode_cost_usd=cap, max_batch_cost_usd=10,
                    **settings)
    sent = []

    def receive(request):
        sent.append(request)
        return raw(replies[min(len(sent), len(replies)) - 1])

    client = httpx.Client(transport=httpx.MockTransport(with_input_count(receive)))
    policy = DirectProvider(model(provider), limits, client)
    monkeypatch.setenv(policy.key_name, "dummy-offline-key")
    spending = Spending.episode_only(store.root / "private_runs" / "spending.json", cap)
    runner = Runner(store, Config(budgets=limits), FakeGame(), policy, spending)
    waits = []
    monkeypatch.setattr(runner.stop, "wait", lambda delay: waits.append(delay) or stopped)
    result = runner.run()
    events = store.events(result["episode_id"])
    return result, events, json.loads(spending.path.read_text()), waits, policy


def of_type(events, kind):
    return [event["payload"] for event in events if event["type"] == kind]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_early_end_is_retried_and_the_game_goes_on(provider, store, monkeypatch):
    result, events, entries, waits, policy = episode(
        store, monkeypatch, provider, [early_end(provider), complete(provider)])
    assert (result["reason"], result["provider_calls"]) == ("AGENT_ABORT", 2)
    assert waits == [1]
    reservations = of_type(events, "provider_reservation")
    assert [entry["attempt"] for entry in reservations] == [1, 2]
    (error,) = of_type(events, "provider_error")
    assert error["code"] == "PROVIDER_STREAM_INCOMPLETE"
    # The broken attempt's reservation is kept as exposure; the second settles.
    reserved = reservation_usd(policy.model, policy.limits)
    assert sorted(entry["settled"] for entry in entries.values()) == [False, True]
    (kept,) = [entry for entry in entries.values() if not entry["settled"]]
    assert kept["cost"] == reserved


@pytest.mark.parametrize("provider", PROVIDERS)
def test_early_ends_past_the_attempt_limit_end_the_game_as_before(provider, store, monkeypatch):
    result, events, entries, waits, _ = episode(store, monkeypatch, provider, [early_end(provider)])
    attempts = Limits().max_transport_attempts
    assert (result["outcome"], result["reason"]) == ("INFRASTRUCTURE_FAILURE",
                                                     "PROVIDER_STREAM_INCOMPLETE")
    assert result["provider_calls"] == attempts and len(waits) == attempts - 1
    assert [error["code"] for error in of_type(events, "provider_error")] == [
        "PROVIDER_STREAM_INCOMPLETE"] * attempts
    assert not any(entry["settled"] for entry in entries.values())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_retry_the_cost_cap_cannot_cover_is_refused(provider, store, monkeypatch):
    reserved = reservation_usd(model(provider), Limits(paid_calls_enabled=True))
    result, events, entries, _, _ = episode(
        store, monkeypatch, provider, [early_end(provider), complete(provider)],
        cap=reserved * 1.5)
    assert result["outcome"] == "BUDGET_EXHAUSTED" and result["provider_calls"] == 1
    assert len(of_type(events, "provider_reservation")) == len(entries) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_broken_streams_record_names_its_bytes_and_seconds(provider, store, monkeypatch):
    _, events, _, _, _ = episode(store, monkeypatch, provider,
                                 [early_end(provider), complete(provider)])
    (error,) = of_type(events, "provider_error")
    assert error["received_bytes"] == len(early_end(provider).encode())
    assert isinstance(error["elapsed_seconds"], float) and error["elapsed_seconds"] >= 0


def ended_at_once(provider):
    """Streams that carried an error or broke their own rules, by provider."""
    if provider == "openai":
        created = {"type": "response.created",
                   "response": {"id": "mock-response", "status": "in_progress", "output": []}}
        return {
            "error event": (frame({"type": "error", "code": "invalid_request_error"}),
                            "PROVIDER_STREAM_ERROR"),
            "malformed completion": (frame(created) + frame({
                "type": "response.completed",
                "response": {"id": "mock-response", "status": "failed", "output": []}}),
                "PROVIDER_STREAM_INVALID"),
        }
    start = {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "content": [],
        "model": "m", "stop_reason": None, "usage": {"input_tokens": 1}}}
    text = {"type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""}}
    thinking = {"type": "content_block_start", "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""}}
    stop = {"type": "message_stop"}
    return {
        "error event": (frame({"type": "error",
                                "error": {"type": "invalid_request_error"}}),
                        "PROVIDER_STREAM_ERROR"),
        "final event with a block open": (frame(start) + frame(text) + frame(stop),
                                          "PROVIDER_STREAM_INCOMPLETE"),
        "final event without a stop reason": (frame(start) + frame(stop),
                                              "PROVIDER_STREAM_INCOMPLETE"),
        "thinking closed without its signature": (
            frame(start) + frame(thinking)
            + frame({"type": "content_block_stop", "index": 0}),
            "PROVIDER_STREAM_INCOMPLETE"),
    }


AT_ONCE = [(provider, case) for provider in PROVIDERS for case in ended_at_once(provider)]


@pytest.mark.parametrize(("provider", "case"), AT_ONCE)
def test_a_stream_that_broke_its_own_rules_still_ends_at_once(provider, case, store,
                                                             monkeypatch):
    text, code = ended_at_once(provider)[case]
    result, events, _, waits, _ = episode(store, monkeypatch, provider,
                                          [text, complete(provider)])
    assert (result["reason"], result["provider_calls"], waits) == (code, 1, [])


def sent_once(provider, monkeypatch, text):
    """One send of a request whose stream is `text`; the failure it raised."""
    client = httpx.Client(transport=httpx.MockTransport(with_input_count(lambda _: raw(text))))
    policy = DirectProvider(model(provider), Limits(), client)
    monkeypatch.setenv(policy.key_name, "dummy-offline-key")
    with pytest.raises(ProviderFailure) as caught:
        policy.send(policy.request(context(), []))
    return caught.value


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("cut", ["partial line", "partial event"])
def test_a_body_that_ends_inside_a_line_or_an_event_is_retryable(provider, cut, monkeypatch):
    whole = early_end(provider)
    text = whole + 'data: {"type": "pi' if cut == "partial line" else whole + "data: {}\n"
    failure = sent_once(provider, monkeypatch, text)
    assert (failure.code, failure.retryable) == ("PROVIDER_STREAM_INCOMPLETE", True)
    assert failure.received_bytes == len(text.encode())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_body_that_ends_inside_a_character_is_retryable(provider, monkeypatch):
    data = early_end(provider).encode() + 'data: {"type": "\u20ac'.encode()[:-1]
    failure = sent_once(provider, monkeypatch, data)
    assert (failure.code, failure.retryable) == ("PROVIDER_STREAM_INCOMPLETE", True)
    assert failure.received_bytes == len(data)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_invalid_bytes_in_the_stream_are_never_retried(provider, monkeypatch):
    data = early_end(provider).encode() + b"data: \xff\xfe\n\n" + complete(provider).encode()
    failure = sent_once(provider, monkeypatch, data)
    assert (failure.code, failure.retryable) == ("PROVIDER_STREAM_INVALID", False)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_harness_own_size_cap_is_never_retried(provider, monkeypatch):
    monkeypatch.setattr(sse, "PROVIDER_MESSAGE_BYTES", 8)
    failure = sent_once(provider, monkeypatch, complete(provider))
    assert (failure.code, failure.retryable) == ("PROVIDER_STREAM_LIMIT", False)

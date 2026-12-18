"""A provider that is overloaded or rate limited is retried, whether it says so in a whole
HTTP answer or in an error event inside a response stream. An overload, a whole 503 or 529
answer or an in-stream overload code, waits on its own longer schedule: by default 5
attempts, about 5, 10, 20 and 40 seconds apart, each wait within 20% either way, so games
that failed together don't all return together. A provider's own retry-after still wins,
capped at 60 seconds. Other retryable failures keep 3 attempts, 1 and 2 seconds apart.
Each attempt takes its own reservation under the episode's cap and keeps a failed
attempt's exposure. A billing, quota, permission, invalid-request or unknown code ends the
game at once. The schedule's settings are left out of every dump while unset, so no
existing config's public view or hash moves."""

import json

import httpx
import pytest
import test_provider_stream_retry as streams
from test_provider_continuations import model
from test_provider_stream_retry import complete, episode, frame, of_type

from balatro_horizons.config import Config, Limits
from balatro_horizons.harness.money import reservation_usd
from balatro_horizons.harness.transport.errors import MAX_RETRY_DELAY_SECONDS
from balatro_horizons.storage.journal import digest

PROVIDERS = ["openai", "anthropic"]
# The default overload schedule's waits before jitter, and the jitter's reach either way.
OVERLOAD_WAITS = [5, 10, 20, 40]
JITTER = 0.2


def stream_error(provider, code):
    """A stream whose only event is the provider's error event carrying `code`."""
    if provider == "openai":
        return frame({"type": "error", "code": code, "message": "secret detail"})
    return frame({"type": "error", "error": {"type": code, "message": "secret detail"}})


OVERLOAD = {"openai": "server_is_overloaded", "anthropic": "overloaded_error"}
RATE_LIMIT = {"openai": "rate_limit_exceeded", "anthropic": "rate_limit_error"}
SERVER_ERROR = {"openai": "server_error", "anthropic": "api_error"}
BILLING = {"openai": "insufficient_quota", "anthropic": "billing_error"}


def whole_overload(provider, headers=None):
    """A whole HTTP overload answer: 503 from one provider, 529 from the other."""
    if provider == "openai":
        return httpx.Response(503, headers=headers or {},
                              json={"error": {"code": "server_is_overloaded"}})
    return httpx.Response(529, headers=headers or {},
                          json={"type": "error", "error": {"type": "overloaded_error"}})


def within_jitter(waits, schedule):
    return len(waits) == len(schedule) and all(
        base * (1 - JITTER) <= wait <= base * (1 + JITTER)
        for wait, base in zip(waits, schedule, strict=True))


def http_episode(store, monkeypatch, provider, replies):
    """As `episode`, with each reply a whole HTTP answer or a stream's text."""
    stream = streams.raw
    monkeypatch.setattr(streams, "raw", lambda reply: reply if isinstance(
        reply, httpx.Response) else stream(reply))
    return episode(store, monkeypatch, provider, replies)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_one_in_stream_overload_is_retried_and_the_spend_adds_up(provider, store, monkeypatch):
    result, events, entries, waits, policy = episode(
        store, monkeypatch, provider, [stream_error(provider, OVERLOAD[provider]),
                                       complete(provider)])
    assert (result["reason"], result["provider_calls"]) == ("AGENT_ABORT", 2)
    assert within_jitter(waits, OVERLOAD_WAITS[:1])
    assert [entry["attempt"] for entry in of_type(events, "provider_reservation")] == [1, 2]
    (error,) = of_type(events, "provider_error")
    assert (error["code"], error["provider_code"]) == ("PROVIDER_STREAM_ERROR",
                                                       OVERLOAD[provider])
    # The failed attempt's reservation is kept as exposure; the second settles.
    reserved = reservation_usd(policy.model, policy.limits)
    (kept,) = [entry for entry in entries.values() if not entry["settled"]]
    assert kept["cost"] == reserved and len(entries) == 2


@pytest.mark.parametrize("provider", PROVIDERS)
def test_overloads_past_the_limit_end_the_game_after_five_attempts(provider, store, monkeypatch):
    result, events, entries, waits, _ = episode(
        store, monkeypatch, provider, [stream_error(provider, OVERLOAD[provider])])
    assert (result["outcome"], result["reason"]) == ("INFRASTRUCTURE_FAILURE",
                                                     "PROVIDER_STREAM_ERROR")
    assert result["provider_calls"] == 5 and within_jitter(waits, OVERLOAD_WAITS)
    assert len(of_type(events, "provider_error")) == len(entries) == 5
    assert not any(entry["settled"] for entry in entries.values())


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_whole_overload_answer_follows_the_overload_schedule(provider, store, monkeypatch):
    result, _, _, waits, _ = http_episode(store, monkeypatch, provider,
                                          [whole_overload(provider)])
    assert result["provider_calls"] == 5 and within_jitter(waits, OVERLOAD_WAITS)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(("sent", "waited"), [("7", 7.0), ("300", MAX_RETRY_DELAY_SECONDS)],
                         ids=["retry-after", "retry-after-capped"])
def test_a_providers_retry_after_wins_over_the_schedule(provider, sent, waited, store,
                                                       monkeypatch):
    result, _, _, waits, _ = http_episode(
        store, monkeypatch, provider,
        [whole_overload(provider, {"retry-after": sent}), complete(provider)])
    assert result["provider_calls"] == 2 and waits == [waited]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("codes", [RATE_LIMIT, SERVER_ERROR], ids=["rate-limit", "server-error"])
def test_other_transient_stream_codes_keep_the_short_schedule(provider, codes, store,
                                                              monkeypatch):
    result, _, _, waits, _ = episode(store, monkeypatch, provider,
                                     [stream_error(provider, codes[provider])])
    assert (result["reason"], result["provider_calls"]) == ("PROVIDER_STREAM_ERROR", 3)
    assert waits == [1, 2]


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("code", ["billing", "unknown"])
def test_a_billing_or_unknown_stream_code_ends_the_game_at_once(provider, code, store,
                                                                monkeypatch):
    text = stream_error(provider, BILLING[provider] if code == "billing" else "mystery_code")
    result, events, _, waits, _ = episode(store, monkeypatch, provider,
                                          [text, complete(provider)])
    assert (result["reason"], result["provider_calls"], waits) == (
        "PROVIDER_STREAM_ERROR", 1, [])
    assert "secret detail" not in json.dumps(events)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_overload_retry_the_cap_cannot_cover_ends_the_game_as_a_budget_stop(
        provider, store, monkeypatch):
    reserved = reservation_usd(model(provider), Limits(paid_calls_enabled=True))
    result, events, entries, _, _ = episode(
        store, monkeypatch, provider, [stream_error(provider, OVERLOAD[provider]),
                                       complete(provider)], cap=reserved * 1.5)
    assert result["outcome"] == "BUDGET_EXHAUSTED" and result["provider_calls"] == 1
    assert len(of_type(events, "provider_reservation")) == len(entries) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_overload_schedule_comes_from_the_limits(provider, store, monkeypatch):
    result, _, _, waits, _ = episode(
        store, monkeypatch, provider, [stream_error(provider, OVERLOAD[provider])],
        overload_attempts=3, overload_backoff_seconds=2.0, overload_backoff_cap_seconds=3.0)
    assert result["provider_calls"] == 3 and within_jitter(waits, [2, 3])


# The limits' dump as main wrote it before the overload settings, and the digest of one
# capped profile's: a config that leaves the settings unset keeps its public view and hash.
DUMP_BEFORE = {
    "max_game_actions": 1500, "max_provider_calls": 2000,
    "max_helper_calls_per_decision": 8, "max_input_tokens_per_call": 32768,
    "max_request_bytes": 33554432, "max_output_tokens_per_call": 32768,
    "max_consecutive_invalid_actions": 3, "max_transport_attempts": 3,
    "memory_max_characters": 4096, "paid_calls_enabled": False,
    "max_episode_cost_usd": None, "max_batch_cost_usd": None,
}
CAPPED_DIGEST_BEFORE = "60288bfed4b2bb3b564d8d275a4b0c20c91ff147e5c77fd8fe448da7635c1fa3"


def test_unset_overload_settings_leave_every_dump_and_hash_as_it_was():
    limits = Limits()
    assert json.dumps(limits.model_dump()) == json.dumps(DUMP_BEFORE)
    capped = Limits(paid_calls_enabled=True, max_episode_cost_usd=5, max_batch_cost_usd=10)
    assert digest(capped.model_dump()) == CAPPED_DIGEST_BEFORE
    # The public view and the config hash take the limits only through that dump.
    config = Config(budgets=capped)
    assert config.public()["budgets"] == capped.model_dump() == config.model_dump()["budgets"]


def test_a_set_overload_setting_is_dumped_and_changes_the_hash():
    plain, tuned = Config(), Config(budgets=Limits(overload_attempts=4))
    assert tuned.budgets.model_dump()["overload_attempts"] == 4
    assert digest(tuned.public()) != digest(plain.public())
    assert digest(tuned.model_dump()) != digest(plain.model_dump())

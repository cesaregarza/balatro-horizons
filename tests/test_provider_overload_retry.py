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
from pydantic import ValidationError
from test_provider_continuations import model
from test_provider_stream_retry import complete, episode, frame, of_type

from balatro_horizons import config as configuration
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


def http_episode(store, monkeypatch, provider, replies, **options):
    """As `episode`, with each reply a whole HTTP answer or a stream's text."""
    stream = streams.raw
    monkeypatch.setattr(streams, "raw", lambda reply: reply if isinstance(
        reply, httpx.Response) else stream(reply))
    return episode(store, monkeypatch, provider, replies, **options)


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


# Each provider's codes: a permanent one, a billing one and a transient one.
PERMANENT = {"openai": "invalid_request_error", "anthropic": "invalid_request_error"}
TRANSIENT = {"openai": "server_error", "anthropic": "api_error"}


def nested_error(top, nested=None, code=None):
    """An error event whose error has `top` as its type, `nested` as its detail code and
    `code` as its own code, each only when given."""
    error = {"type": top, "message": "secret detail"}
    if nested is not None:
        error["details"] = {"error_code": nested}
    if code is not None:
        error["code"] = code
    return frame({"type": "error", "error": error})


MIXED = {
    "transient nested under permanent": (
        lambda provider: nested_error(PERMANENT[provider], nested=TRANSIENT[provider]), 1),
    "permanent nested under transient": (
        lambda provider: nested_error(TRANSIENT[provider], nested=BILLING[provider]), 1),
    "unknown code beside transient type": (
        lambda provider: nested_error(TRANSIENT[provider], code="mystery_code"), 1),
    "type-only transient": (lambda provider: nested_error(TRANSIENT[provider]), 3),
    # A code beside the event's envelope counts as much as the nested error's.
    "permanent outer, transient nested": (
        lambda provider: outer_error(PERMANENT[provider], TRANSIENT[provider]), 1),
    "unknown outer, transient nested": (
        lambda provider: outer_error("mystery_code", TRANSIENT[provider]), 1),
    "transient outer, permanent nested": (
        lambda provider: outer_error(TRANSIENT[provider], PERMANENT[provider]), 1),
}


def outer_error(outer, nested):
    """An error event with `outer` as a code of its own, beside its envelope's `error`
    type, and a nested error whose type is `nested`."""
    return frame({"type": "error", "code": outer,
                  "error": {"type": nested, "message": "secret detail"}})


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("case", MIXED)
def test_a_stream_error_is_retried_only_when_every_code_it_holds_is_transient(
        provider, case, store, monkeypatch):
    """A recognized permanent code anywhere in the event wins, and a code that is present
    but unrecognized is final too; only an event whose every code is a recognized
    transient one is retried."""
    event, calls = MIXED[case]
    result, events, _, waits, _ = episode(store, monkeypatch, provider, [event(provider)])
    assert (result["reason"], result["provider_calls"]) == ("PROVIDER_STREAM_ERROR", calls)
    assert waits == [1, 2][:calls - 1]
    assert "secret detail" not in json.dumps(events)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_permanent_code_in_a_whole_overload_answer_ends_the_game(provider, store,
                                                                    monkeypatch):
    status = 503 if provider == "openai" else 529
    body = {"error": {"type": PERMANENT[provider],
                      "details": {"error_code": OVERLOAD[provider]}}}
    result, _, _, waits, _ = http_episode(store, monkeypatch, provider,
                                          [httpx.Response(status, json=body)])
    assert result["provider_calls"] == 1 and waits == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_permanent_outer_code_in_a_whole_overload_answer_ends_the_game(provider, store,
                                                                        monkeypatch):
    status = 503 if provider == "openai" else 529
    body = {"code": PERMANENT[provider], "error": {"type": OVERLOAD[provider]}}
    result, _, _, waits, _ = http_episode(store, monkeypatch, provider,
                                          [httpx.Response(status, json=body)])
    assert result["provider_calls"] == 1 and waits == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_only_unrecognized_codes_in_a_whole_overload_answer_keep_the_overload_schedule(
        provider, store, monkeypatch):
    status = 503 if provider == "openai" else 529
    body = {"code": "renamed_outer", "error": {"type": "renamed_overload",
                                               "code": "renamed_overload"}}
    result, _, _, waits, _ = http_episode(store, monkeypatch, provider,
                                          [httpx.Response(status, json=body)])
    assert result["provider_calls"] == 5 and within_jitter(waits, OVERLOAD_WAITS)


# A spend limit set on the key, the project or the organization. Each is final, though it
# comes as a 429, so nothing is reserved again; a plain rate limit still waits and retries.
SPEND_LIMITS = ["api_key_spend_limit_exceeded", "project_spend_limit_exceeded",
                "organization_spend_limit_exceeded"]


@pytest.mark.parametrize("code", [*SPEND_LIMITS, "rate_limit_exceeded"])
def test_a_spend_limit_429_ends_the_game_and_a_rate_limit_429_retries(code, store,
                                                                     monkeypatch):
    answer = httpx.Response(429, json={"error": {"type": "requests", "code": code}})
    result, events, _, waits, _ = http_episode(store, monkeypatch, "openai", [answer],
                                               cap=50)
    calls = 3 if code == "rate_limit_exceeded" else 1
    assert (result["reason"], result["provider_calls"]) == ("PROVIDER_HTTP_429", calls)
    assert len(of_type(events, "provider_reservation")) == calls
    assert waits == [1, 2][:calls - 1]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_unrecognized_code_in_a_whole_overload_answer_keeps_the_overload_schedule(
        provider, store, monkeypatch):
    """The status is the provider's own typed signal, so a renamed body code still waits
    the overload out."""
    status = 503 if provider == "openai" else 529
    body = {"error": {"type": "renamed_overload", "code": "renamed_overload"}}
    result, _, _, waits, _ = http_episode(store, monkeypatch, provider,
                                          [httpx.Response(status, json=body)])
    assert result["provider_calls"] == 5 and within_jitter(waits, OVERLOAD_WAITS)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_stop_during_an_overload_wait_ends_the_game_at_once(provider, store, monkeypatch):
    """The runner knows no deadline of its own; the worker's outer deadline stops the run's
    unit from outside. The runner's own stop ends a retry's wait at once and sends nothing
    more."""
    result, _, _, waits, _ = episode(store, monkeypatch, provider,
                                     [stream_error(provider, OVERLOAD[provider])],
                                     stopped=True)
    assert (result["outcome"], result["provider_calls"]) == ("OPERATOR_ABORT", 1)
    assert len(waits) == 1


# Every wait counts at its longest: the jittered backoff cap, or a retry-after's own cap.
SCHEDULES = {
    "default": ({}, True),
    "six attempts": ({"overload_attempts": 6}, True),
    "seven attempts": ({"overload_attempts": 7}, False),
    "ten attempts": ({"overload_attempts": 10}, False),
    "a long cap": ({"overload_backoff_cap_seconds": 60.0}, True),
    "a long cap, six attempts": ({"overload_backoff_cap_seconds": 60.0,
                                  "overload_attempts": 6}, False),
}


@pytest.mark.parametrize("case", SCHEDULES)
def test_an_overload_schedule_may_wait_at_most_its_stated_limit(case):
    settings, fits = SCHEDULES[case]
    assert configuration.MAX_OVERLOAD_WAIT_SECONDS == 300
    if fits:
        Limits(**settings)
    else:
        with pytest.raises(ValidationError, match="overload"):
            Limits(**settings)


def test_a_set_overload_setting_is_dumped_and_changes_the_hash():
    plain, tuned = Config(), Config(budgets=Limits(overload_attempts=4))
    assert tuned.budgets.model_dump()["overload_attempts"] == 4
    assert digest(tuned.public()) != digest(plain.public())
    assert digest(tuned.model_dump()) != digest(plain.model_dump())

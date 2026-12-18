"""Sanitized native errors and bounded retry hints; the runner owns retrying."""

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from balatro_horizons.config import MAX_RETRY_DELAY_SECONDS
from balatro_horizons.harness.failures import HarnessFailure

OPENAI_BILLING_CODES = frozenset({
    "insufficient_quota", "billing_hard_limit_reached", "billing_not_active",
    "billing_limit_reached", "organization_quota_exceeded", "project_quota_exceeded",
    "organization_budget_exceeded", "project_budget_exceeded",
    "organization_billing_limit_reached", "project_billing_limit_reached",
    "usage_limit_reached", "credit_balance_exhausted", "account_deactivated",
    "api_key_spend_limit_exceeded", "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "organization_usage_limit_exceeded", "usage_limit_exceeded",
})
OPENAI_CODES = OPENAI_BILLING_CODES | {
    "rate_limit_exceeded", "model_not_found", "invalid_api_key", "invalid_request_error",
    "unsupported_parameter", "unsupported_value", "server_error", "permission_denied",
    "slow_down", "server_is_overloaded", "service_unavailable_error",
}
CLAUDE_BILLING_CODES = frozenset({"enforced_spend_limit_reached", "credit_balance_exhausted"})
CLAUDE_CODES = CLAUDE_BILLING_CODES | {
    "invalid_request_error", "authentication_error", "billing_error", "permission_error",
    "not_found_error", "request_too_large", "rate_limit_error", "api_error",
    "overloaded_error",
}
# The error codes inside a response stream that report a passing condition, retried as
# the whole HTTP answers they stand for are: an overload or server error, as a 5xx or 529,
# and a rate limit, as a 429. The overloads, like a whole 503 or 529, wait on their own
# longer schedule. Every other code, billing and quota ones included, ends the game.
OVERLOAD_CODES = frozenset({"server_is_overloaded", "service_unavailable_error",
                            "overloaded_error"})
TRANSIENT_CODES = OVERLOAD_CODES | {"server_error", "api_error", "rate_limit_exceeded",
                                    "slow_down", "rate_limit_error"}
OVERLOAD_STATUSES = frozenset({503, 529})


class ProviderFailure(RuntimeError):
    def __init__(self, code, retryable=False, provider_code=None, retry_after=None,
                 overload=False):
        self.code, self.retryable = code, retryable
        self.provider_code, self.retry_after = provider_code, retry_after
        # An overloaded provider, which the runner retries on its own longer schedule.
        self.overload = overload
        # Set by the transport when the failure came while reading a response stream.
        self.received_bytes = self.elapsed_seconds = None
        super().__init__(code)


def stream_error(event, provider):
    """An error event inside a response stream. It fails closed: it is retried only when it
    holds a code and every code it holds is a recognized transient one, so a permanent code
    anywhere, or one that isn't recognized, ends the game; and on the overload schedule
    when one of them is an overload. The journal keeps only an allowlisted code."""
    codes = error_codes(event)
    retryable = bool(codes) and all(
        isinstance(code, str) and code in TRANSIENT_CODES for code in codes)
    return ProviderFailure("PROVIDER_STREAM_ERROR", retryable, native_code(event, provider),
                           overload=retryable and any(code in OVERLOAD_CODES for code in codes))


def error_codes(body):
    """Every code an error body carries, at its own level and in the error nested in it:
    each level's detail code, its own code and its type. The `error` type that marks an
    event's envelope is not a code, and an absent or null field carries none. Used to
    classify, never to log."""
    if not isinstance(body, dict):
        return []
    nested = body.get("error")
    found = level_codes(body, envelope=True)
    return found + (level_codes(nested, envelope=False) if isinstance(nested, dict) else [])


def level_codes(level, *, envelope):
    details = level.get("details")
    kind = level.get("type")
    found = [details.get("error_code") if isinstance(details, dict) else None,
             level.get("code"), None if envelope and kind == "error" else kind]
    return [code for code in found if code is not None]


def ended_early():
    """A response stream that ended cleanly before its final event. Nothing in it was
    wrong, so the runner may send the request again; its reservation stays as exposure."""
    return ProviderFailure("PROVIDER_STREAM_INCOMPLETE", retryable=True)


class ProtocolFailure(ValueError):
    def __init__(self, code, **details):
        self.code, self.details = code, details
        super().__init__(code)


class InputCountFailure(HarnessFailure):
    """A free admission attempt; never reserve generation spend for its retries."""

    def __init__(self, *, retryable=False, retry_after=None, **details):
        self.retryable, self.retry_after = retryable, retry_after
        super().__init__("TOKEN_COUNT_UNAVAILABLE", stage="input_token_count", **details)


def retry_after(headers):
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            seconds = (date - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds):
        return None
    return min(MAX_RETRY_DELAY_SECONDS, max(0.0, seconds))


def native_code(body, provider):
    # Upstream message text may contain prompt/credential fragments: never retain it.
    if not isinstance(body, dict):
        return None
    error = body.get("error", body)
    if not isinstance(error, dict):
        return None
    allowed = OPENAI_CODES if provider == "openai" else CLAUDE_CODES
    details = error.get("details")
    nested = details.get("error_code") if isinstance(details, dict) else None
    for candidate in (nested, error.get("code"), error.get("type")):
        if isinstance(candidate, str) and candidate in allowed:
            return candidate
    return None


def check_status(response, provider):
    if response.status_code < 400:
        return
    try:
        body = response.json()
    except ValueError:
        body = None
    code, codes = native_code(body, provider), error_codes(body)
    # An explicit HTTP 408 rejects this request; a lost read/write is ambiguous
    # and never retried. Unclassified 409 conflicts require operator diagnosis.
    statuses = {408, 429, 500, 502, 503, 504}
    permanent = OPENAI_BILLING_CODES | {
        "model_not_found", "invalid_api_key", "invalid_request_error", "unsupported_parameter",
        "unsupported_value", "permission_denied",
    }
    if provider == "anthropic":
        statuses.add(529)
        permanent = CLAUDE_BILLING_CODES | {
            "billing_error", "authentication_error", "permission_error", "invalid_request_error",
            "not_found_error", "request_too_large",
        }
    # A permanent code anywhere in the body wins over the status. An unrecognized one
    # doesn't: the status is the provider's typed signal, so a renamed code still retries.
    retryable = response.status_code in statuses and not any(
        isinstance(found, str) and found in permanent for found in codes)
    raise ProviderFailure(
        f"PROVIDER_HTTP_{response.status_code}", retryable, code, retry_after(response.headers),
        overload=retryable and response.status_code in OVERLOAD_STATUSES,
    )

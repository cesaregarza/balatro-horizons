"""Every terminal reason a run can end with, each in one closed category.

A run's category comes from its outcome first: a win or a game loss is that, and an invalid
evaluation and each Soul stop are their own. Any other ending is named by its reason. A reason outside REASONS
reads `unknown`, which the report shows like any other category; the run facts never store
such a reason, only `unknown`.

Which endings count as valid games is not decided here: that stays the batch accounting's
rule. Context-limit and token-limit endings are not valid, and get their own categories so
they stay visible. A Soul stop is not valid either.
"""

from enum import StrEnum

from balatro_horizons.game.contract import ERROR_NAMES, PUBLIC_NATIVE_FALLBACKS
from balatro_horizons.harness.failures import HarnessFailure
from balatro_horizons.harness.launch_pair import CONFIGURATION_NOT_APPLIED
from balatro_horizons.harness.money import REFUSAL_OUTCOMES
from balatro_horizons.harness.seeded import BOUNDARY_UNWRITABLE, SEED_NOT_APPLIED
from balatro_horizons.harness.soul import (
    SOUL_CHECK_UNREADABLE,
    SOUL_OFFERED,
    SOUL_POLICY_UNWRITTEN,
    SOUL_RECEIPT_UNWRITTEN,
)
from balatro_horizons.harness.terminals import (
    INCOMPLETE_TERMINAL_REASON,
    RECOVERY_REASONS,
    UNEXPECTED_ERROR_REASON,
)


class Category(StrEnum):
    WIN = "win"
    GAME_LOSS = "game_loss"
    AGENT_PROTOCOL = "agent_protocol"
    AGENT_ABORT = "agent_abort"
    BUDGET = "budget"
    CONTEXT_LIMIT = "context_limit"
    TOKEN_LIMIT = "token_limit"
    PROVIDER = "provider"
    NATIVE = "native"
    HARNESS = "harness"
    SETUP = "setup"
    INTERRUPTED = "interrupted"
    OPERATOR = "operator"
    INVALID_EVALUATION = "invalid_evaluation"
    UNKNOWN = "unknown"
    # Last, and shown only in a report that holds one (SOUL_CATEGORIES).
    SOUL_STOP = "soul_stop"
    SOUL_CHECK_UNREADABLE = "soul_check_unreadable"


# The categories that came after reports whose bytes are fixed: a report shows them only
# when one of its runs has either, so a report without a Soul stop reads as it did.
SOUL_CATEGORIES = frozenset({Category.SOUL_STOP, Category.SOUL_CHECK_UNREADABLE})
# Under a study policy, the states of a planned slot, by its closing attempt or its lack of
# one. Only `covered` is an observed result; `unresolved` is a slot an attempt that can't be
# placed could have closed.
SLOT_STATES = ("covered", "uncovered", "stopped", "incomplete", "unresolved", "open")


# The reason a game that reached the engine's own end carries; its outcome names it.
ENGINE_TERMINAL = "VERIFIED_ENGINE_TERMINAL"

# Provider failures raised with a literal code, and the proxy's refusals relayed as one.
PROVIDER_CODES = frozenset({
    "CACHE_LONG_CONTEXT_PRICING_NOT_CONFIGURED", "CLAUDE_LONG_CONTEXT_PRICING_NOT_CONFIGURED",
    "EXPLICIT_CACHE_PRICING_REQUIRED", "EXPLICIT_CACHE_REQUIRES_GPT_5_6_OR_LATER",
    "INVALID_THINKING_BUDGET", "MISSING_PROVIDER_CREDENTIAL", "PROVIDER_CANCELLED",
    "PROVIDER_READ_TIMEOUT", "PROVIDER_RESPONSE_LOST", "PROVIDER_STREAM_ERROR",
    "PROVIDER_STREAM_INCOMPLETE", "PROVIDER_STREAM_INVALID", "PROVIDER_STREAM_LIMIT",
    "PROVIDER_STREAM_REQUIRED", "PROVIDER_STREAM_UNSUPPORTED_DELTA",
    "PROVIDER_TRANSPORT_UNKNOWN", "PROVIDER_USAGE_UNKNOWN",
    "THINKING_BUDGET_MUST_BE_BELOW_OUTPUT_LIMIT",
})
PROXY_CODES = frozenset({
    "MODEL_AGENT_UNKNOWN", "MODEL_ATTEMPT_DUPLICATE", "MODEL_ATTEMPT_MISSING",
    "MODEL_BOUNDARY_UNWRITABLE", "MODEL_COUNT_RATE", "MODEL_COUNT_UNAVAILABLE",
    "MODEL_INPUT_OVER_LIMIT", "MODEL_INPUT_UNBOUNDED", "MODEL_KEY_MISSING",
    "MODEL_METHOD_REFUSED", "MODEL_PATH_REFUSED", "MODEL_REASONING_REPLAY_UNBOUNDED",
    "MODEL_REASONING_REPLAY_UNVERIFIED", "MODEL_REQUEST_TOO_LARGE", "MODEL_REQUEST_UNSUPPORTED",
    "MODEL_RESERVATION_EXCEEDED", "MODEL_RUN_CLOSED", "MODEL_RUN_NOT_PAID",
    "MODEL_SOCKET_PATH_TOO_LONG", "MODEL_SPEND_MISMATCH", "MODEL_SPEND_UNAVAILABLE",
    "MODEL_TOKEN_REFUSED",
    "MODEL_UPSTREAM_LOST", "MODEL_UPSTREAM_UNREACHABLE",
})
# A provider's HTTP error is named by its status.
HTTP_CODES = frozenset(f"PROVIDER_HTTP_{status}" for status in range(400, 600))


def grouped(groups):
    """Each group's codes in its category; a code that two groups put in two different
    categories is refused, so no source silently overrides another."""
    reasons = {}
    for codes, kind in groups:
        for code in codes:
            if reasons.setdefault(code, kind) != kind:
                raise ValueError(f"{code} is in {reasons[code]} and {kind}")
    return reasons


REASONS = grouped([
    (("AGENT_PROTOCOL_FAILURE",), Category.AGENT_PROTOCOL),
    (("AGENT_ABORT",), Category.AGENT_ABORT),
    (("OPERATOR_REQUEST",), Category.OPERATOR),
    (("LOCAL_CONTEXT_LIMIT",), Category.CONTEXT_LIMIT),
    (("INPUT_TOKEN_LIMIT",), Category.TOKEN_LIMIT),
    (("TOKEN_COUNT_UNAVAILABLE",), Category.PROVIDER),
    (("UNEXPECTED_RUNNER_FAILURE", UNEXPECTED_ERROR_REASON, INCOMPLETE_TERMINAL_REASON),
     Category.HARNESS),
    # Each ends the game before its first action, so its slot stays unplayed.
    ((SEED_NOT_APPLIED, BOUNDARY_UNWRITABLE, CONFIGURATION_NOT_APPLIED, SOUL_POLICY_UNWRITTEN),
     Category.SETUP),
    (("GAME_ACTION_LIMIT", "PROVIDER_CALL_LIMIT", "MODEL_RUN_CAP"), Category.BUDGET),
    (REFUSAL_OUTCOMES, Category.BUDGET),
    (HarnessFailure.CODES - {"LOCAL_CONTEXT_LIMIT", "INPUT_TOKEN_LIMIT",
                             "TOKEN_COUNT_UNAVAILABLE"}, Category.HARNESS),
    (RECOVERY_REASONS, Category.INTERRUPTED),
    (ERROR_NAMES, Category.NATIVE),
    (PUBLIC_NATIVE_FALLBACKS, Category.NATIVE),
    (PROVIDER_CODES | PROXY_CODES | HTTP_CODES, Category.PROVIDER),
    ((SOUL_OFFERED,), Category.SOUL_STOP),
    ((SOUL_CHECK_UNREADABLE,), Category.SOUL_CHECK_UNREADABLE),
])
# A lost Soul receipt goes with either stop, so it has no category of its own: its
# outcome names it.
KNOWN_REASONS = frozenset(REASONS) | {ENGINE_TERMINAL, SOUL_RECEIPT_UNWRITTEN}
OUTCOMES = {"WIN": Category.WIN, "GAME_LOSS": Category.GAME_LOSS,
            "INVALID_EVALUATION": Category.INVALID_EVALUATION,
            "SOUL_STOP": Category.SOUL_STOP,
            "SOUL_CHECK_UNREADABLE": Category.SOUL_CHECK_UNREADABLE}


def known_reason(code):
    """The code when it is one a run can end with, else `unknown`; never anything else."""
    return code if code in KNOWN_REASONS else "unknown"


def category(outcome, reason):
    return OUTCOMES.get(outcome) or REASONS.get(reason, Category.UNKNOWN)

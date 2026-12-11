"""Terminal accounting categories shared by execution, review and budget ledgers."""

import re

RECOVERY_REASONS = frozenset({"PROCESS_INTERRUPTED", "AMBIGUOUS_ACTION_AFTER_CRASH"})
INCOMPLETE_TERMINAL_REASON = "EXECUTION_TERMINAL_INCOMPLETE"
# Unclassified exceptions end with this code; their class stays in failure-diagnostic.json.
UNEXPECTED_ERROR_REASON = "HARNESS_UNEXPECTED_ERROR"
# A raised message is kept as a terminal reason only when it is wholly a code.
TERMINAL_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")
GAME_TERMINAL_OUTCOMES = frozenset({"WIN", "GAME_LOSS"})
# The results counted as a valid game, evaluation's VALID: a study game the check read clean
# to one of them is attested, so an agent's failure counts as the loss it is.
VALID_GAME_OUTCOMES = GAME_TERMINAL_OUTCOMES | {
    "AGENT_PROTOCOL_FAILURE", "AGENT_ABORT", "BUDGET_EXHAUSTED"}

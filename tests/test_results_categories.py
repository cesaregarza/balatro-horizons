"""Every terminal code a run can end with is known, and sits in a category other than
unknown. The codes are read from the harness's own sources: the failure, money and runtime
diagnostic modules, every stop raised with a code, the play results, the native codes and
the proxy's refusals. A code the harness gains without a category fails here."""

import ast
from pathlib import Path

import pytest

import balatro_horizons
from balatro_horizons.evaluation.batches import VALID
from balatro_horizons.game.contract import ERROR_NAMES, PUBLIC_NATIVE_FALLBACKS
from balatro_horizons.harness.failures import HarnessFailure
from balatro_horizons.harness.money import REFUSAL_OUTCOMES
from balatro_horizons.harness.terminals import (
    INCOMPLETE_TERMINAL_REASON,
    RECOVERY_REASONS,
    TERMINAL_CODE,
    UNEXPECTED_ERROR_REASON,
)
from balatro_horizons.results.categories import (
    ENGINE_TERMINAL,
    Category,
    category,
    grouped,
    known_reason,
)

SOURCE = Path(balatro_horizons.__file__).parent
STOPS = {"BudgetExhausted", "ProviderFailure", "HarnessFailure", "SeededStop",
         "ConfigurationStop"}


def trees(*folders):
    for folder in folders:
        for path in sorted((SOURCE / folder).rglob("*.py")):
            yield ast.parse(path.read_text())


def constants(tree):
    """The module's string constants by name, as `CODE = "CODE"`."""
    return {target.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            for target in node.targets if isinstance(target, ast.Name)}


def raised_codes():
    """The first argument of every stop the harness raises with a code it names."""
    found = set()
    for tree in trees("harness"):
        named = constants(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            if name not in STOPS or not node.args:
                continue
            argument = node.args[0]
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                found.add(argument.value)
            elif isinstance(argument, ast.Name) and argument.id in named:
                found.add(named[argument.id])
    return found


def returned_reasons():
    """The reason in every (outcome, reason) a play result or an exit classification returns,
    and the runner's own default."""
    found = set()
    for name in ("runtime_diagnostics.py", "runtime.py", "decision.py", "loop.py"):
        for node in ast.walk(ast.parse((SOURCE / "harness" / name).read_text())):
            if isinstance(node, ast.Tuple) and len(node.elts) >= 2:
                reason = node.elts[1]
                if (isinstance(reason, ast.Constant) and isinstance(reason.value, str)
                        and TERMINAL_CODE.fullmatch(reason.value)):
                    found.add(reason.value)
    return found


def proxy_codes():
    """Every refusal code the model proxy can relay, which a run's provider raises as is."""
    found = set()
    for name in ("model_proxy.py", "model_checks.py", "claude_checks.py", "model_spend.py",
                 "model_run.py"):
        for node in ast.walk(ast.parse((SOURCE / "cloud" / name).read_text())):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and node.value.startswith("MODEL_") and TERMINAL_CODE.fullmatch(node.value)):
                found.add(node.value)
    return found


# A game that reached the engine's end is named by its outcome, which the last test pins.
ENUMERATED = sorted((
    set(HarnessFailure.CODES) | set(REFUSAL_OUTCOMES) | set(ERROR_NAMES)
    | PUBLIC_NATIVE_FALLBACKS | RECOVERY_REASONS
    | {INCOMPLETE_TERMINAL_REASON, UNEXPECTED_ERROR_REASON}
    | raised_codes() | returned_reasons() | proxy_codes()
    | {f"PROVIDER_HTTP_{status}" for status in range(400, 600)}) - {ENGINE_TERMINAL})


def test_the_enumeration_reaches_each_source():
    for code in ("LOCAL_CONTEXT_LIMIT", "EPISODE_COST_CAP", "GAME_ACTION_LIMIT",
                 "PROVIDER_STREAM_INVALID", "SEED_NOT_APPLIED", "CONFIGURATION_NOT_APPLIED",
                 "OPERATOR_REQUEST", "NATIVE_BRIDGE_FAILURE", "AGENT_ABORT",
                 "UNEXPECTED_RUNNER_FAILURE", "MODEL_UPSTREAM_LOST", "MODEL_REQUEST_UNSUPPORTED",
                 "UNKNOWN_CARD"):
        assert code in ENUMERATED


@pytest.mark.parametrize("code", ENUMERATED)
def test_every_terminal_code_is_known_and_in_a_category(code):
    assert known_reason(code) == code
    assert category("INFRASTRUCTURE_FAILURE", code) is not Category.UNKNOWN


def test_a_game_s_end_is_named_by_its_outcome_and_anything_unlisted_reads_unknown():
    assert category("WIN", ENGINE_TERMINAL) is Category.WIN
    assert category("GAME_LOSS", ENGINE_TERMINAL) is Category.GAME_LOSS
    assert category("INVALID_EVALUATION", "NATIVE_PUBLIC_LEGALITY_MISMATCH") is (
        Category.INVALID_EVALUATION)
    for unlisted in ("SOMETHING_NEW", "free text", None, ""):
        assert known_reason(unlisted) == "unknown"
        assert category("INFRASTRUCTURE_FAILURE", unlisted) is Category.UNKNOWN


def test_context_and_token_limits_are_their_own_categories_and_stay_invalid():
    assert category("INFRASTRUCTURE_FAILURE", "LOCAL_CONTEXT_LIMIT") is Category.CONTEXT_LIMIT
    assert category("INFRASTRUCTURE_FAILURE", "INPUT_TOKEN_LIMIT") is Category.TOKEN_LIMIT
    assert "INFRASTRUCTURE_FAILURE" not in VALID
    assert VALID == {"WIN", "GAME_LOSS", "AGENT_PROTOCOL_FAILURE", "AGENT_ABORT",
                     "BUDGET_EXHAUSTED"}


def test_the_categories_are_one_closed_set():
    assert [member.value for member in Category] == [
        "win", "game_loss", "agent_protocol", "agent_abort", "budget", "context_limit",
        "token_limit", "provider", "native", "harness", "setup", "interrupted", "operator",
        "invalid_evaluation", "unknown", "soul_stop", "soul_check_unreadable"]


def test_a_code_two_sources_put_in_different_categories_is_refused():
    assert grouped([(("A", "B"), Category.HARNESS), (("B",), Category.HARNESS)]) == {
        "A": Category.HARNESS, "B": Category.HARNESS}
    with pytest.raises(ValueError, match="B is in harness and native"):
        grouped([(("A", "B"), Category.HARNESS), (("B",), Category.NATIVE)])

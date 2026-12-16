"""The request shapes the model proxy forwards: exactly what the harness's OpenAI runtime
sends, and nothing else.

Every top-level field the proxy allows is in one of two classes. A counted field is in the
payload the provider's count endpoint counts, so the proxy's own count covers it. An
output-or-price field changes only the output or the price, which the reservation's output
cap and highest rates already cover. Anything in neither class is refused: server-held
context, compaction items, remote assets, built-in tools and separately billed features.

Input items are allowed by type and by key. Reasoning items are opaque, so they are bound by
digest to what the proxy saw the provider return, not checked here.
"""

import hashlib
import json

UNSUPPORTED = "MODEL_REQUEST_UNSUPPORTED"
# In the count payload: the proxy's own count covers them.
COUNTED = frozenset({"model", "input", "tools", "tool_choice", "parallel_tool_calls",
                     "truncation"})
# Output or price only: the output cap and the highest rates cover them. `temperature` is
# sent only when the configuration sets one.
OUTPUT_OR_PRICE = frozenset({"max_output_tokens", "stream", "store", "service_tier",
                             "reasoning", "prompt_cache_options", "include"})
OPTIONAL = frozenset({"temperature"})
TOOL_KEYS = frozenset({"type", "name", "description", "parameters", "strict"})
# A message the harness writes has no type; one passed back from the provider says message.
ITEM_KEYS = {
    "message": frozenset({"type", "id", "role", "status", "content", "phase"}),
    "function_call": frozenset({"type", "id", "call_id", "name", "arguments", "status"}),
    "function_call_output": frozenset({"type", "call_id", "output"}),
}
ROLE_BLOCKS = {"developer": {"input_text"}, "user": {"input_text"},
               "assistant": {"output_text", "refusal"}}
BLOCK_KEYS = {
    "input_text": frozenset({"type", "text", "prompt_cache_breakpoint"}),
    "output_text": frozenset({"type", "text", "annotations", "logprobs"}),
    "refusal": frozenset({"type", "refusal"}),
}
BREAKPOINT = {"mode": "explicit"}


class Refused(Exception):
    """A request the proxy forwards nothing for; the message is the code. `retry_after` is
    the seconds a rate refusal asks the worker to wait. `check` names which check refused
    it, from a closed set and never from the request, and `status` is the provider's status
    behind a failed count; both are for the proxy's private record only."""

    def __init__(self, code, retry_after=None, check=None, status=None):
        super().__init__(code)
        self.code, self.retry_after, self.check, self.status = code, retry_after, check, status


def unsupported(check):
    return Refused(UNSUPPORTED, check=check)


def check_paid(body, model, limits):
    """A paid request: every counted and output-or-price field, with the values the
    harness sends, and nothing else."""
    fields = set(body)
    if (not COUNTED | OUTPUT_OR_PRICE <= fields
            or fields - COUNTED - OUTPUT_OR_PRICE - OPTIONAL):
        raise unsupported("request_fields")
    check_counted(body, model)
    output = body["max_output_tokens"]
    reasoning = body["reasoning"]
    cache = body["prompt_cache_options"]
    temperature = body.get("temperature", 0)
    first_failed({
        "stream": lambda: body["stream"] is True,
        "store": lambda: body["store"] is False,
        "service_tier": lambda: body["service_tier"] == "default",
        "max_output_tokens": lambda: (type(output) is int
                                      and 0 < output <= limits.max_output_tokens_per_call),
        "include": lambda: body["include"] == ["reasoning.encrypted_content"],
        "reasoning": lambda: (isinstance(reasoning, dict) and set(reasoning) <= {"effort", "summary"}
                              and all(isinstance(value, str) for value in reasoning.values())),
        "prompt_cache_options": lambda: (
            isinstance(cache, dict) and cache.get("mode") == "explicit"
            and set(cache) <= {"mode", "comparison_response_id"}
            and isinstance(cache.get("comparison_response_id", ""), str)),
        # Compared, never converted: an integer past float range is just out of range, and
        # NaN and infinity fail the comparison.
        "temperature": lambda: type(temperature) in (int, float) and 0 <= temperature <= 2,
    })


def check_count(body, model):
    """A count call from the worker: exactly the count payload the harness sends."""
    if set(body) != COUNTED:
        raise unsupported("request_fields")
    check_counted(body, model)


def check_counted(body, model):
    """The counted fields: the run's model, inline input only and function tools only."""
    first_failed({
        "model": lambda: body["model"] == model.model,
        "truncation": lambda: body["truncation"] == "disabled",
        "tool_choice": lambda: body["tool_choice"] == "auto",
        "parallel_tool_calls": lambda: body["parallel_tool_calls"] is False,
        "tools": lambda: isinstance(body["tools"], list) and all(map(tool_ok, body["tools"])),
        "input": lambda: isinstance(body["input"], list),
    })
    for item in body["input"]:
        if problem := item_problem(item):
            raise unsupported(problem)
    # Enforce calls-only history on both routes, independently of the worker.
    if model.tool_history == "calls" and reasoning_items(body):
        raise Refused("MODEL_REASONING_REPLAY_UNBOUNDED", check="calls_only_history")


def first_failed(checks):
    """Refuse with the first named check that doesn't hold. Each check runs only once every
    check before it has held, as one chained condition would."""
    for name, holds in checks.items():
        if not holds():
            raise unsupported(name)


def tool_ok(tool):
    return (isinstance(tool, dict) and tool.get("type") == "function"
            and set(tool) <= TOOL_KEYS and isinstance(tool.get("name"), str))


def item_problem(item):
    """The check an input item fails, or None. Every name is fixed here: a kind or role
    is part of a name only once it is one of the known ones."""
    if not isinstance(item, dict):
        return "input_item"
    kind = item.get("type", "message")
    if kind == "reasoning":
        return None
    keys = ITEM_KEYS.get(kind)
    if keys is None:
        return "input_item_type"
    if not set(item) <= keys:
        return f"{kind}_keys"
    if not all(isinstance(item.get(name, ""), str) for name in ("id", "status")):
        return f"{kind}_id_status"
    if kind == "function_call":
        if not all(isinstance(item.get(name), str) for name in ("call_id", "name", "arguments")):
            return "function_call_fields"
        return None
    if kind == "function_call_output":
        if not isinstance(item.get("call_id"), str):
            return "function_call_output_call_id"
        return blocks_problem("function_call_output", item.get("output"), {"input_text"})
    role, content = item.get("role"), item.get("content")
    # A follow-up replays assistant output unchanged, including its Responses phase.
    if "phase" in item and (role != "assistant" or item["phase"] not in (
            None, "commentary", "final_answer")):
        return "message_phase"
    if role == "user" and isinstance(content, str):
        return None
    if role not in ROLE_BLOCKS:
        return "message_role"
    return blocks_problem(role, content, ROLE_BLOCKS[role])


def blocks_problem(owner, blocks, allowed):
    if not isinstance(blocks, list):
        return f"{owner}_blocks"
    for block in blocks:
        if problem := block_problem(block, allowed):
            return f"{owner}_block_{problem}"
    return None


def block_problem(block, allowed):
    """What a text block has wrong, or None: a file, image or link is never allowed."""
    if not isinstance(block, dict) or block.get("type") not in allowed:
        return "type"
    kind = block["type"]
    if not set(block) <= BLOCK_KEYS[kind]:
        return "keys"
    if kind == "refusal":
        return None if isinstance(block.get("refusal"), str) else "text"
    if not isinstance(block.get("text"), str):
        return "text"
    if kind == "input_text":
        return None if block.get("prompt_cache_breakpoint", BREAKPOINT) == BREAKPOINT else (
            "breakpoint")
    if block.get("annotations", []) != []:
        return "annotations"
    return None if isinstance(block.get("logprobs", []), list) else "logprobs"


def reasoning_items(body):
    return [item for item in body["input"] if item.get("type") == "reasoning"]


def digest(item):
    """An item's sha256 over its canonical JSON: sorted keys and no whitespace."""
    text = json.dumps(item, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()

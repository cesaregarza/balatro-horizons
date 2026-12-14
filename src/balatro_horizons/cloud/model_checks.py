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
import math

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
    the seconds a rate refusal asks the worker to wait."""

    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code, self.retry_after = code, retry_after


def check_paid(body, model, limits):
    """A paid request: every counted and output-or-price field, with the values the
    harness sends, and nothing else."""
    fields = set(body)
    if (not COUNTED | OUTPUT_OR_PRICE <= fields
            or fields - COUNTED - OUTPUT_OR_PRICE - OPTIONAL):
        raise Refused(UNSUPPORTED)
    check_counted(body, model)
    output = body["max_output_tokens"]
    reasoning = body["reasoning"]
    cache = body["prompt_cache_options"]
    temperature = body.get("temperature", 0)
    if not (body["stream"] is True and body["store"] is False
            and body["service_tier"] == "default"
            and type(output) is int and 0 < output <= limits.max_output_tokens_per_call
            and body["include"] == ["reasoning.encrypted_content"]
            and isinstance(reasoning, dict) and set(reasoning) <= {"effort", "summary"}
            and all(isinstance(value, str) for value in reasoning.values())
            and isinstance(cache, dict) and cache.get("mode") == "explicit"
            and set(cache) <= {"mode", "comparison_response_id"}
            and isinstance(cache.get("comparison_response_id", ""), str)
            and type(temperature) in (int, float) and math.isfinite(temperature)
            and 0 <= temperature <= 2):
        raise Refused(UNSUPPORTED)


def check_count(body, model):
    """A count call from the worker: exactly the count payload the harness sends."""
    if set(body) != COUNTED:
        raise Refused(UNSUPPORTED)
    check_counted(body, model)


def check_counted(body, model):
    """The counted fields: the run's model, inline input only and function tools only."""
    if not (body["model"] == model.model and body["truncation"] == "disabled"
            and body["tool_choice"] == "auto" and body["parallel_tool_calls"] is False
            and isinstance(body["tools"], list) and all(map(tool_ok, body["tools"]))
            and isinstance(body["input"], list) and all(map(item_ok, body["input"]))):
        raise Refused(UNSUPPORTED)
    # Enforce calls-only history on both routes, independently of the worker.
    if model.tool_history == "calls" and reasoning_items(body):
        raise Refused("MODEL_REASONING_REPLAY_UNBOUNDED")


def tool_ok(tool):
    return (isinstance(tool, dict) and tool.get("type") == "function"
            and set(tool) <= TOOL_KEYS and isinstance(tool.get("name"), str))


def item_ok(item):
    if not isinstance(item, dict):
        return False
    kind = item.get("type", "message")
    if kind == "reasoning":
        return True
    keys = ITEM_KEYS.get(kind)
    if keys is None or not set(item) <= keys:
        return False
    if not all(isinstance(item.get(name, ""), str) for name in ("id", "status")):
        return False
    if kind == "function_call":
        return all(isinstance(item.get(name), str) for name in ("call_id", "name", "arguments"))
    if kind == "function_call_output":
        return isinstance(item.get("call_id"), str) and blocks_ok(item.get("output"),
                                                                  {"input_text"})
    role, content = item.get("role"), item.get("content")
    # A follow-up replays assistant output unchanged, including its Responses phase.
    if "phase" in item and (role != "assistant" or item["phase"] not in (
            None, "commentary", "final_answer")):
        return False
    if role == "user" and isinstance(content, str):
        return True
    return role in ROLE_BLOCKS and blocks_ok(content, ROLE_BLOCKS[role])


def blocks_ok(blocks, allowed):
    return isinstance(blocks, list) and all(block_ok(block, allowed) for block in blocks)


def block_ok(block, allowed):
    """A text block with no file, image or link in it."""
    if not isinstance(block, dict) or block.get("type") not in allowed:
        return False
    kind = block["type"]
    if not set(block) <= BLOCK_KEYS[kind]:
        return False
    if kind == "refusal":
        return isinstance(block.get("refusal"), str)
    if not isinstance(block.get("text"), str):
        return False
    if kind == "input_text":
        return block.get("prompt_cache_breakpoint", BREAKPOINT) == BREAKPOINT
    return block.get("annotations", []) == [] and isinstance(block.get("logprobs", []), list)


def reasoning_items(body):
    return [item for item in body["input"] if item.get("type") == "reasoning"]


def digest(item):
    """An item's sha256 over its canonical JSON: sorted keys and no whitespace."""
    text = json.dumps(item, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()

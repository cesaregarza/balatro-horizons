"""The controller admits the Claude harness's inline Messages requests only."""

from balatro_horizons.harness.transport.anthropic import CACHE_CONTROL, adaptive_settings

from .model_checks import Refused, digest, first_failed, unsupported


def check_request(body, model, limits, book, *, paid):
    """Bind the model, effort and pricing to the assignment on both endpoints."""
    fixed = {"model": model.model, **adaptive_settings(model),
             "tool_choice": {"type": "auto", "disable_parallel_tool_use": True}}
    if paid:
        fixed.update(max_tokens=limits.max_output_tokens_per_call,
                     service_tier="standard_only", stream=True)
    if set(body) != fixed.keys() | {"system", "messages", "tools"}:
        raise unsupported("request_fields")
    first_failed({key: lambda key=key, value=value: body[key] == value
                  for key, value in fixed.items()})
    first_failed({
        "tool_choice": lambda: body["tool_choice"]["disable_parallel_tool_use"] is True,
        "stream": lambda: not paid or body["stream"] is True,
        "max_tokens": lambda: not paid or type(body["max_tokens"]) is int,
        "tools": lambda: isinstance(body["tools"], list) and all(map(tool_ok, body["tools"])),
    })
    cached = model.cache_write_input_usd_per_million is not None
    system = body["system"]
    if cached:
        if not (isinstance(system, list) and len(system) == 1 and text_ok(system[0], True)):
            raise unsupported("system")
    elif not isinstance(system, str):
        raise unsupported("system")
    messages = body["messages"]
    if not isinstance(messages, list) or not messages:
        raise unsupported("messages")
    for index, message in enumerate(messages):
        check_turn(message, book, first=index == 0, cache=cached and index == len(messages) - 1)


def tool_ok(tool):
    return (isinstance(tool, dict)
            and set(tool) == {"name", "description", "input_schema", "strict"}
            and isinstance(tool["name"], str) and isinstance(tool["description"], str)
            and isinstance(tool["input_schema"], dict) and tool["strict"] is False)


def text_ok(block, cache):
    return (isinstance(block, dict) and isinstance(block.get("text"), str)
            and block == {"type": "text", "text": block["text"], **breakpoint_field(cache)})


def breakpoint_field(cache):
    return {"cache_control": CACHE_CONTROL} if cache else {}


def check_turn(message, book, *, first, cache):
    if not isinstance(message, dict) or set(message) != {"role", "content"}:
        raise unsupported("turn_keys")
    role, content = message["role"], message["content"]
    if first:
        if role != "user" or not isinstance(content, str):
            raise unsupported("first_turn")
        return
    if not isinstance(content, list) or not content:
        raise unsupported("turn_content")
    if role == "assistant":
        # Signed reasoning is opaque. Bind the complete turn, including tool arguments,
        # to this game's stream before even a token count leaves the controller.
        if not book.recorded(digest(content)):
            raise Refused("MODEL_REASONING_REPLAY_UNVERIFIED", check="turn_replay_digest")
        return
    if role != "user":
        raise unsupported("turn_role")
    for index, block in enumerate(content):
        mark = cache and index == len(content) - 1
        if not text_ok(block, mark) and not result_ok(block, mark):
            raise unsupported("user_block")


def result_ok(block, cache):
    if not (isinstance(block, dict) and block.get("type") == "tool_result"
            and isinstance(block.get("tool_use_id"), str)
            and isinstance(block.get("content"), str) and block.get("is_error", True) is True):
        return False
    expected = {"type", "tool_use_id", "content"} | breakpoint_field(cache).keys()
    return (set(block) - {"is_error"} == expected
            and (not cache or block["cache_control"] == CACHE_CONTROL))

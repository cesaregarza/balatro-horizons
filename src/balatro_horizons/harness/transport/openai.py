"""OpenAI Responses runtime, explicit-cache interlocks, and cost categories."""

import json
import os
import re
import uuid

import httpx

from balatro_horizons.config import PROVIDER_TIMEOUT_SECONDS
from balatro_horizons.harness.transport import openai_stream
from balatro_horizons.harness.transport.base import Transport, response_items, single_call
from balatro_horizons.harness.transport.conversation import (
    canonical_messages,
    encode,
    exchange_result,
    native_items,
)
from balatro_horizons.harness.transport.errors import (
    ProtocolFailure,
    ProviderFailure,
    retry_after,
)
from balatro_horizons.harness.transport.openai_models import declared
from balatro_horizons.harness.transport.sse import strict_json

MODEL_VERSION = re.compile(r"^gpt-(\d+)(?:\.(\d+))?(?:-|$)")
# The most input tokens the standard rates price; a tier, where a model has one, prices more.
STANDARD_INPUT_TOKENS = 272_000
# With this set, both requests go through the model proxy at this unix socket, which holds
# the key: the variable named by `key_name` then carries only the run's token.
PROXY_SOCKET = "BH_MODEL_PROXY_SOCKET"
PROXY_ORIGIN = "http://model-proxy"
# Each paid send's own ID, so the proxy dispatches it once at most.
ATTEMPT_HEADER = "X-Bh-Attempt"
PROXY_REFUSAL = re.compile(r"MODEL_[A-Z_]{1,60}")


def prompt_cache_diagnostics(model):
    # Cache comparisons affect billed token categories; unknown versions fail closed.
    match = MODEL_VERSION.match(model)
    return bool(match and (int(match[1]), int(match[2] or 0)) >= (5, 6))


def explicit_cache_mode(model):
    # Explicit mode prevents silent cache-billing changes on supported model generations.
    return prompt_cache_diagnostics(model)


def unsupported_settings(model):
    # Reject unsupported efforts before a paid request.
    refused = declared(model).refused_efforts
    return {"reasoning_effort": set(refused)} if refused else {}


def validate_settings(model, settings):
    rule = declared(model).temperature
    if "temperature" not in settings or rule == "any":
        return
    if rule == "never":
        raise ValueError(f"{model} does not support temperature")
    if settings.get("reasoning_effort", "medium") != "none":
        raise ValueError(f"{model} supports temperature only with reasoning_effort none")


def reasoning_efforts(model, pinned):
    if efforts := declared(model).efforts:
        return efforts
    value = pinned.get("reasoning_effort")
    return (str(value),) if value else ()


def display_name(model):
    return declared(model).name or model


CAPABILITIES = {
    "prompt_cache_diagnostics": prompt_cache_diagnostics,
    "explicit_cache_mode": explicit_cache_mode,
    "unsupported_settings": unsupported_settings,
    "reasoning_efforts": reasoning_efforts,
    "supported_settings": frozenset({"temperature", "reasoning_effort", "reasoning_summary"}),
}


def public_capabilities(model, settings):
    return {
        "display_name": display_name(model),
        "prompt_cache_diagnostics": prompt_cache_diagnostics(model),
        "explicit_cache_mode": explicit_cache_mode(model),
        "supported_settings": sorted(CAPABILITIES["supported_settings"]),
        "unsupported_settings": {
            key: sorted(values) for key, values in unsupported_settings(model).items()
        },
        "reasoning_efforts": list(reasoning_efforts(model, settings)),
    }


BREAKPOINT = {"mode": "explicit"}


def text_blocks(text):
    # Tool results are always blocks, so marking one later never changes its rendering.
    return [{"type": "input_text", "text": text}]


def native_messages(items, result):
    calls = [item for item in items if item.get("type") == "function_call"]
    if not calls:
        return items + [{"role": "user", "content": text_blocks(encode({"tool_error": result}))}]
    return items + [
        {"type": "function_call_output", "call_id": call["call_id"], "output": text_blocks(encode(result))}
        for call in calls
    ]


def synthetic_messages(call, result, index):
    if not call:
        return [{"role": "user", "content": text_blocks(encode({"tool_error": result}))}]
    call_id = f"harness_exchange_{index}"
    return [
        {
            "type": "function_call",
            "call_id": call_id,
            "name": call["name"],
            "arguments": encode(call["arguments"]),
        },
        {
            "type": "function_call_output",
            "call_id": call_id,
            "output": text_blocks(encode(result)),
        },
    ]


def tool_messages(ctx, exchanges, ends=None):
    """The decision message, then each exchange; `ends` collects each exchange's last index."""
    messages = canonical_messages(ctx)
    for index, exchange in enumerate(exchanges):
        result = exchange_result(ctx, exchange)
        items = native_items(exchange, "openai")
        messages.extend(native_messages(items, result) if items is not None else
                        synthetic_messages(exchange.get("tool_call"), result, index))
        if ends is not None:
            ends.append(len(messages) - 1)
    return messages


def payload(ctx, exchanges):
    instructions = ctx.prompt + "\n\n" + ctx.rules_kernel
    ends = []
    messages = tool_messages(ctx, exchanges, ends)
    # A follow-up writes through its newest exchange. Lookups check only boundaries this
    # request marks, so the previous end (the last write) stays marked: at most three
    # breakpoints, within the four writes a request may create. A first request writes
    # only the prefix, since most decisions have no follow-up to read it.
    for end in ends[-2:]:
        item = messages[end]
        (item["output"] if item.get("type") == "function_call_output" else item["content"])[-1][
            "prompt_cache_breakpoint"] = dict(BREAKPOINT)
    return {
        "input": [
            {
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": instructions,
                        "prompt_cache_breakpoint": dict(BREAKPOINT),
                    }
                ],
            }
        ]
        + messages,
        "tools": [{"type": "function", **tool, "strict": True} for tool in ctx.tools],
        "tool_choice": "auto",
    }


def request_body(transport, ctx, exchanges):
    settings = transport.model.settings
    body = {
        "model": transport.model.model,
        **payload(ctx, exchanges),
        "parallel_tool_calls": False,
        "store": False,
        "service_tier": "default",
        "truncation": "disabled",
        "max_output_tokens": transport.limits.max_output_tokens_per_call,
        "stream": True,
    }
    reasoning = {"summary": "auto", **{
        name: settings[key]
        for name, key in (("effort", "reasoning_effort"), ("summary", "reasoning_summary"))
        if key in settings
    }}
    if reasoning:
        body["reasoning"] = reasoning
    body["prompt_cache_options"] = _cache_options(transport)
    # store=false is deliberate. Encrypted reasoning makes returned reasoning items
    # round-trippable during this one decision.
    body["include"] = ["reasoning.encrypted_content"]
    if "temperature" in settings:
        body["temperature"] = settings["temperature"]
    return body


def _cache_options(transport):
    validate_config(transport.model, transport.limits)
    result = {"mode": "explicit"}
    if transport._last_completed_openai_response_id:
        result["comparison_response_id"] = transport._last_completed_openai_response_id
    return result


def validate_config(model, limits):
    if not prompt_cache_diagnostics(model.model):
        raise ProviderFailure("EXPLICIT_CACHE_REQUIRES_GPT_5_6_OR_LATER")
    if model.cache_write_input_usd_per_million is None:
        raise ProviderFailure("EXPLICIT_CACHE_PRICING_REQUIRED")
    if limits.max_input_tokens_per_call > STANDARD_INPUT_TOKENS:
        raise ProviderFailure("CACHE_LONG_CONTEXT_PRICING_NOT_CONFIGURED")


def request_rates(model, input_tokens):
    """The rates that bound a request with this many input tokens before it is sent, or
    None when it is over the standard rates' limit and the model has no tier there."""
    if model.long_context is None and input_tokens > STANDARD_INPUT_TOKENS:
        return None
    return model.rates(input_tokens)


def usage_charges(model, response):
    """Each (tokens, USD per million) the response's usage bills, all at the tier its input
    tokens fall in. A model with no tier prices any usage at its standard rates, so a usage
    larger than its reservation still shows its cost. None when the usage can't be
    classified."""
    usage = response.get("usage") if isinstance(response, dict) else None
    totals = _usage_totals(usage)
    if totals is None:
        return None
    input_tokens, output_tokens = totals
    rates = model.rates(input_tokens)
    if model.cached_input_usd_per_million is None:
        if usage.get("cache_creation_input_tokens"):
            return None
        return [(input_tokens, rates.input_usd_per_million),
                (output_tokens, rates.output_usd_per_million)]
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        return None
    cached, writes = details.get("cached_tokens"), details.get("cache_write_tokens")
    if (
        type(cached) is not int
        or type(writes) is not int
        or cached < 0
        or writes < 0
        or cached + writes > input_tokens
    ):
        return None
    return [
        (input_tokens - cached - writes, rates.input_usd_per_million),
        (cached, rates.cached_input_usd_per_million),
        (writes, rates.cache_write_input_usd_per_million),
        (output_tokens, rates.output_usd_per_million),
    ]


def usage_cost(model, response, reserved):
    charges = usage_charges(model, response)
    if charges is None:
        return reserved
    return sum(tokens * rate for tokens, rate in charges) / 1_000_000


def _usage_totals(usage):
    if not isinstance(usage, dict):
        return None
    input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
    if (
        type(input_tokens) is not int
        or input_tokens < 0
        or type(output_tokens) is not int
        or output_tokens < 0
    ):
        return None
    return input_tokens, output_tokens


def validate_call(call):
    status = call.get("status", "completed")
    if status == "incomplete":
        raise ProtocolFailure("PROVIDER_RESPONSE_INCOMPLETE", provider_status=status)
    if status != "completed":
        raise ProtocolFailure("PROVIDER_RESPONSE_UNRESOLVED", provider_status=str(status))


def terminal_details(response, terminal):
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    return (
        {"provider_reason": reason} if terminal == "incomplete" and isinstance(reason, str) else {}
    )


def proxy_client(socket_path):
    """A client for the model proxy's socket: no implicit retry, the provider's timeout, an
    attempt ID on each paid send, and the proxy's refusals read into their codes."""
    return httpx.Client(
        transport=httpx.HTTPTransport(uds=socket_path, retries=0),
        timeout=httpx.Timeout(PROVIDER_TIMEOUT_SECONDS), trust_env=False,
        event_hooks={"request": [with_attempt], "response": [raise_refusal]},
    )


def paid(message):
    return message.method == "POST" and message.url.path == "/v1/responses"


def with_attempt(request):
    if paid(request):
        request.headers[ATTEMPT_HEADER] = uuid.uuid4().hex


def raise_refusal(response):
    """A paid send the proxy refused fails with the proxy's code. A provider error relayed
    through the proxy is left for the status check."""
    if response.status_code < 400 or not paid(response.request):
        return
    response.read()
    try:
        body = json.loads(response.content)
    except ValueError:
        return
    code = body.get("code") if isinstance(body, dict) and len(body) == 1 else None
    if isinstance(code, str) and PROXY_REFUSAL.fullmatch(code):
        raise ProviderFailure(code, response.status_code in (429, 503),
                              retry_after=retry_after(response.headers))


class OpenAIResponsesRuntime(Transport):
    endpoint = "https://api.openai.com/v1/responses"
    count_endpoint = endpoint + "/input_tokens"
    key_name = "OPENAI_API_KEY"

    def __init__(self, model, limits, client=None):
        socket_path = os.environ.get(PROXY_SOCKET)
        if socket_path:
            client = client or proxy_client(socket_path)
            self.endpoint = PROXY_ORIGIN + "/v1/responses"
            self.count_endpoint = self.endpoint + "/input_tokens"
        super().__init__(model, limits, client)
        self._last_completed_openai_response_id = None

    @staticmethod
    def headers(key):
        return {"Authorization": "Bearer " + key}

    request_body = request_body
    tool_messages = staticmethod(tool_messages)
    assemble = staticmethod(openai_stream.assemble)

    @staticmethod
    def count_payload(body):
        from copy import deepcopy

        fields = ("model", "input", "instructions", "tools", "tool_choice", "parallel_tool_calls",
                  "text", "truncation", "previous_response_id", "conversation")
        return deepcopy({key: body[key] for key in fields if key in body})

    def usage_cost(self, response, reserved):
        return usage_cost(self.model, response, reserved)

    def usage_known(self, response):
        return usage_cost(self.model, response, -1) >= 0

    def remember_response(self, response):
        if response.get("status") == "completed" and response.get("id"):
            self._last_completed_openai_response_id = response["id"]

    def parse(self, response):
        self.last_tool_call = self.last_provider_turn = None
        items = response_items(response, "output")
        self._terminal(response)
        calls = self.capture_turn(items, "function_call", "call_id")
        if any(block.get("type") == "refusal" for item in items
               if item.get("type") == "message" and isinstance(item.get("content"), list)
               for block in item["content"] if isinstance(block, dict)):
            raise ProtocolFailure("PROVIDER_REFUSAL")
        call = single_call(calls)
        try:
            validate_call(call)
        except ProtocolFailure:
            self.last_provider_turn = None
            raise
        if not isinstance(call.get("name"), str) or call["name"] not in self.available_tools:
            raise ProtocolFailure("UNAVAILABLE_TOOL", attempted_tool=str(call.get("name")))
        try:
            arguments = strict_json(call.get("arguments"))
        except (TypeError, ValueError, RecursionError):
            raise ProtocolFailure("INVALID_OPERATION_JSON") from None
        return self.decode_call(call.get("name"), arguments)

    def _terminal(self, response):
        status = response.get("status")
        if status == "completed":
            return
        if status == "incomplete":
            code = "PROVIDER_RESPONSE_INCOMPLETE"
        elif status in ("failed", "cancelled"):
            code = "PROVIDER_RESPONSE_FAILED"
        elif status in ("in_progress", "queued"):
            code = "PROVIDER_RESPONSE_UNRESOLVED"
        else:
            raise ProtocolFailure("INVALID_PROVIDER_RESPONSE")
        raise ProtocolFailure(code, provider_status=status, **terminal_details(response, status))

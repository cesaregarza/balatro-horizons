import json
from copy import deepcopy

import httpx
import pytest
from model_support import luna_config
from provider_transport import counted_provider, output_text, stream_response
from runner_support import episode_spending
from test_boundary import project
from test_harness_tools import config_for

from balatro_horizons.config import Limits, ModelConfig
from balatro_horizons.evaluation.reports import episode_export
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.context.build import decision_context
from balatro_horizons.harness.loop import Runner
from balatro_horizons.harness.money import Spending
from balatro_horizons.harness.transport import DirectProvider, ProtocolFailure


def model(provider):
    return ModelConfig(
        provider=provider,
        model="gpt-5.6-terra" if provider == "openai" else "claude-test",
        input_usd_per_million=2,
        output_usd_per_million=12,
        cached_input_usd_per_million=0.2 if provider == "openai" else None,
        cache_write_input_usd_per_million=2.5 if provider == "openai" else None,
        pricing_date="2026-09-16",
        settings={},
    )


def initial(provider):
    observation = project(FakeGame().observe_private())
    ctx, exchanges = decision_context(observation, [])
    policy = DirectProvider(model(provider), Limits())
    return observation, ctx, policy, policy.request(ctx, exchanges)


def exchange(policy, operation, result):
    return {
        "operation": operation,
        "result": result,
        "tool_call": deepcopy(policy.last_tool_call),
        "provider_turn": deepcopy(policy.last_provider_turn),
    }


def test_openai_stateless_reasoning_and_call_are_round_tripped_exactly():
    observation, ctx, policy, first = initial("openai")
    assert first["include"] == ["reasoning.encrypted_content"]
    assert first["store"] is False and first["tool_choice"] == "auto"
    assert "buy" in {tool["name"] for tool in first["tools"]}
    assert "buy" not in policy.available_tools
    reasoning = {
        "id": "rs_1",
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "inspect first"}],
        "encrypted_content": "opaque-openai-state",
    }
    call = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "status": "completed",
        "name": "inspect_state",
        "arguments": '{"section":"hand","offset":0}',
    }
    operation = policy.parse({"status": "completed", "output": [reasoning, call]})
    result = {"content": "[]", "complete": True, "game_advanced": False}
    ctx, delivered = decision_context(
        observation, [exchange(policy, operation, result)]
    )
    followup = policy.request(ctx, delivered)
    assert reasoning in followup["input"] and call in followup["input"]
    output = next(item for item in followup["input"] if item.get("type") == "function_call_output")
    assert output == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": [{"type": "input_text", "text": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                    "prompt_cache_breakpoint": {"mode": "explicit"}}],  # the follow-up's rolling breakpoint
    }
    assert json.dumps(followup).count("opaque-openai-state") == 1


def test_anthropic_thinking_redaction_text_and_call_are_round_tripped_exactly():
    observation, ctx, policy, first = initial("anthropic")
    assert first["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert all(tool["strict"] is False for tool in first["tools"])
    blocks = [
        {"type": "thinking", "thinking": "inspect first", "signature": "opaque-signature"},
        {"type": "redacted_thinking", "data": "opaque-redacted-state"},
        {"type": "text", "text": "I will inspect the hand."},
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "inspect_state",
            "input": {"section": "hand", "offset": 0},
        },
    ]
    operation = policy.parse({"stop_reason": "tool_use", "content": deepcopy(blocks)})
    result = {"content": "[]", "complete": True, "game_advanced": False}
    ctx, delivered = decision_context(
        observation, [exchange(policy, operation, result)]
    )
    followup = policy.request(ctx, delivered)
    assistant = next(message for message in followup["messages"] if message["role"] == "assistant")
    assert assistant["content"] == blocks
    tool_result = followup["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "toolu_1"
    assert "is_error" not in tool_result


def test_cache_transport_and_accounting_remain_conservative():
    _, _, openai, openai_body = initial("openai")
    assert openai_body["prompt_cache_options"] == {"mode": "explicit"}
    usage = {
        "usage": {
            "input_tokens": 5000,
            "output_tokens": 100,
            "input_tokens_details": {"cached_tokens": 3000, "cache_write_tokens": 1000},
        }
    }
    # 1k ordinary × $2 + 3k reads × $0.20 + 1k writes × $2.50 + 100 output × $12.
    assert openai.usage_cost(usage, 1) == pytest.approx(0.0063)
    _, _, anthropic, anthropic_body = initial("anthropic")
    assert "cache_control" not in json.dumps(anthropic_body)
    assert (
        anthropic.usage_cost(
            {
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 10,
                    "cache_creation_input_tokens": 1,
                }
            },
            0.25,
        )
        == 0.25
    )


@pytest.mark.parametrize(
    ("provider", "response", "code"),
    [
        ("openai", {"status": "completed", "output": []}, "NO_OPERATION"),
        (
            "openai",
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
            "PROVIDER_RESPONSE_INCOMPLETE",
        ),
        ("anthropic", {"stop_reason": "end_turn", "content": []}, "NO_OPERATION"),
        (
            "anthropic",
            {"stop_reason": "max_tokens", "content": []},
            "PROVIDER_RESPONSE_INCOMPLETE",
        ),
        (
            "anthropic",
            {"stop_reason": "refusal", "content": []},
            "PROVIDER_REFUSAL",
        ),
    ],
)
def test_stop_and_completion_failures_have_specific_codes(provider, response, code):
    _, _, policy, _ = initial(provider)
    with pytest.raises(ProtocolFailure) as error:
        policy.parse(response)
    assert error.value.code == code


def test_multiple_openai_calls_are_all_resolved_with_specific_feedback():
    observation, _, policy, _ = initial("openai")
    calls = [
        {
            "type": "function_call",
            "call_id": f"call_{index}",
            "status": "completed",
            "name": "calculate",
            "arguments": '{"expression":"1+1"}',
        }
        for index in (1, 2)
    ]
    with pytest.raises(ProtocolFailure) as error:
        policy.parse({"status": "completed", "output": calls})
    assert error.value.code == "MULTIPLE_OPERATIONS"
    feedback = Runner(
        None,
        config_for("openai"),
        None,
        policy,
        Spending.episode_only("/tmp/balatro-horizons-provider-feedback.json", 1),
    )._tool_feedback(
        error.value, error.value.code, observation
    )
    ctx, delivered = decision_context(
        observation,
        [exchange(policy, {"kind": "invalid"}, feedback)],
    )
    followup = policy.request(ctx, delivered)
    outputs = [item for item in followup["input"] if item.get("type") == "function_call_output"]
    assert [item["call_id"] for item in outputs] == ["call_1", "call_2"]
    assert all("MULTIPLE_OPERATIONS" in output_text(item) for item in outputs)


def test_invalid_openai_arguments_get_linked_json_feedback():
    observation, _, policy, _ = initial("openai")
    call = {
        "type": "function_call",
        "call_id": "call_bad_json",
        "status": "completed",
        "name": "calculate",
        "arguments": "{not-json",
    }
    with pytest.raises(ProtocolFailure) as error:
        policy.parse({"status": "completed", "output": [call]})
    assert error.value.code == "INVALID_OPERATION_JSON"
    feedback = Runner(
        None,
        config_for("openai"),
        None,
        policy,
        Spending.episode_only("/tmp/balatro-horizons-provider-feedback.json", 1),
    )._tool_feedback(
        error.value, error.value.code, observation
    )
    ctx, delivered = decision_context(
        observation,
        [exchange(policy, {"kind": "invalid"}, feedback)],
    )
    followup = policy.request(ctx, delivered)
    result = next(item for item in followup["input"] if item.get("type") == "function_call_output")
    assert result["call_id"] == "call_bad_json"
    assert "INVALID_OPERATION_JSON" in output_text(result)


def test_unavailable_anthropic_call_gets_linked_error_feedback():
    observation, _, policy, _ = initial("anthropic")
    call = {"type": "tool_use", "id": "toolu_bad", "name": "buy", "input": {}}
    with pytest.raises(ProtocolFailure) as error:
        policy.parse({"stop_reason": "tool_use", "content": [call]})
    assert error.value.code == "UNAVAILABLE_TOOL"
    feedback = Runner(
        None,
        config_for("anthropic"),
        None,
        policy,
        Spending.episode_only("/tmp/balatro-horizons-provider-feedback.json", 1),
    )._tool_feedback(
        error.value, error.value.code, observation
    )
    ctx, delivered = decision_context(
        observation,
        [exchange(policy, {"kind": "invalid"}, feedback)],
    )
    followup = policy.request(ctx, delivered)
    result = followup["messages"][-1]["content"][0]
    assert result["tool_use_id"] == "toolu_bad" and result["is_error"] is True
    assert "UNAVAILABLE_TOOL" in result["content"]


def test_provider_continuation_resets_after_committed_game_action(store, monkeypatch):
    config = config_for("openai")
    config.models["luna"] = model("openai")
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only")
    requests = []
    runner = None

    def receive(request):
        body = json.loads(request.content)
        requests.append(body)
        index = len(requests)
        if index == 3:
            assert "decision-one-reasoning" not in json.dumps(body)
            name, arguments = "abort_run", {"reason": "boundary checked"}
        elif index == 2:
            blind = runner.observation.state.revealed_blinds[0]
            name = "select_blind"
            arguments = {
                "observation_id": runner.observation.observation_id,
                "blind_id": runner.model_references.objects[blind.id],
                "decision_note": None,
                "note_update": None,
            }
        else:
            name, arguments = "inspect_state", {"section": "hand", "offset": 0}
        marker = "decision-one-reasoning" if index < 3 else "decision-two-reasoning"
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {"type": "reasoning", "encrypted_content": marker, "summary": []},
                    {
                        "type": "function_call",
                        "call_id": f"call_{index}",
                        "status": "completed",
                        "name": name,
                        "arguments": json.dumps(arguments),
                    },
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                },
            },
        )

    policy = counted_provider(config.models["luna"], config.budgets, receive)
    runner = Runner(store, config, FakeGame(), policy, episode_spending(store, config))
    result = runner.run()
    assert result["reason"] == "AGENT_ABORT"
    assert len(requests) == 3
    assert "decision-one-reasoning" in json.dumps(requests[1])
    assert "decision-one-reasoning" not in json.dumps(requests[2])


def test_context_retains_all_results_and_provider_protocol_shells():
    observation = project(FakeGame().observe_private())
    exchanges = []
    for index in range(5):
        operation = {"kind": "arithmetic", "expression": f"{index}+1"}
        exchanges.append(
            {
                "operation": operation,
                "result": {"result": str(index + 1)},
                "tool_call": {"name": "calculate", "arguments": {"expression": f"{index}+1"}},
                "provider_turn": {
                    "version": "provider_turn_v1",
                    "provider": "openai",
                    "items": [
                        {
                            "type": "function_call",
                            "call_id": f"call_{index}",
                            "status": "completed",
                            "name": "calculate",
                            "arguments": json.dumps({"expression": f"{index}+1"}),
                        }
                    ],
                },
            }
        )
    ctx, delivered = decision_context(observation, exchanges)
    assert len(delivered) == 5
    assert [item["result"].get("context_cleared", False) for item in delivered] == [
        False,
        False,
        False,
        False,
        False,
    ]
    assert all(
        item["provider_turn"] == exchanges[i]["provider_turn"] for i, item in enumerate(delivered)
    )
    assert ctx["context_delivery"]["loaded_exchange_indices"] == [0, 1, 2, 3, 4]


def test_public_export_omits_opaque_provider_continuation(store):
    eid = store.create(
        {
            "schema_version": "1",
            "evidence_kind": "SYNTHETIC_TEST",
            "agent": "mock",
            "config": {},
            "evaluation_eligible": False,
        },
        {"seed": "PRIVATE-SEED"},
    )
    store.append(
        eid,
        "provider_response",
        {
            "body": {
                "output": [
                    {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "public summary"}],
                        "encrypted_content": "OPENAI-OPAQUE",
                    },
                    {"type": "thinking", "thinking": "public thinking", "signature": "SIGNATURE"},
                    {"type": "redacted_thinking", "data": "REDACTED-DATA"},
                ]
            }
        },
    )
    exported = episode_export(store, eid)
    serialized = json.dumps(exported)
    assert "OPENAI-OPAQUE" not in serialized
    assert "SIGNATURE" not in serialized
    assert "REDACTED-DATA" not in serialized
    assert "public summary" in serialized and "public thinking" in serialized
    assert serialized.count("opaque_continuation_omitted") == 3


BASE_INPUT_TOKENS = 12_000


def benchmark_agent(tmp_path):
    """The benchmark agent's own config and model, with paid calls switched on for the
    scripted provider."""
    config = luna_config(tmp_path)
    config.budgets.paid_calls_enabled = True
    return config, config.models["luna6"]


def bursting_provider(config, model, store, follow_with, monkeypatch):
    """A scripted provider whose first answer reasons for a full output burst and then
    calls `follow_with(runner)`, and whose next answer ends the run. Its token count is the
    base prompt plus one burst for each burst the request carries back."""
    burst = config.budgets.max_output_tokens_per_call
    requests, counted, runner = [], [], None

    def receive(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/input_tokens"):
            tokens = BASE_INPUT_TOKENS + burst * json.dumps(body).count("long-burst")
            counted.append(tokens)
            return httpx.Response(200, json={"input_tokens": tokens})
        requests.append(body)
        first = len(requests) == 1
        name, arguments = (follow_with(runner) if first
                           else ("abort_run", {"reason": "boundary checked"}))
        response = {
            "status": "completed",
            "output": [
                {"type": "reasoning", "summary": [],
                 "encrypted_content": "long-burst" if first else "short"},
                {"type": "function_call", "call_id": f"call_{len(requests)}",
                 "status": "completed", "name": name, "arguments": json.dumps(arguments)},
            ],
            "usage": {
                "input_tokens": counted[-1],
                "output_tokens": burst if first else 20,
                "output_tokens_details": {"reasoning_tokens": burst - 20 if first else 0},
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            },
        }
        if body.get("stream"):
            return stream_response(response, model.provider)
        return httpx.Response(200, json=response)

    policy = DirectProvider(model, config.budgets,
                            client=httpx.Client(transport=httpx.MockTransport(receive)))
    monkeypatch.setenv(policy.key_name, "mock-only")
    runner = Runner(store, config, FakeGame(), policy, episode_spending(store, config))
    return runner, requests, counted


def helper(runner):
    return "inspect_state", {"section": "hand", "offset": 0}


def game_action(runner):
    blind = runner.observation.state.revealed_blinds[0]
    return "select_blind", {
        "observation_id": runner.observation.observation_id,
        "blind_id": runner.model_references.objects[blind.id],
        "decision_note": None, "note_update": None,
    }


def test_a_helper_after_a_full_reasoning_burst_is_answered_with_that_burst_carried(
        tmp_path, store, monkeypatch):
    config, agent = benchmark_agent(tmp_path)
    runner, requests, counted = bursting_provider(config, agent, store, helper, monkeypatch)
    result = runner.run()
    # The follow-up carries the decision's burst back and is sent: the run ends as the
    # model chose, not at the input cap.
    assert result["reason"] == "AGENT_ABORT", result
    assert len(requests) == 2 and "long-burst" in json.dumps(requests[1])
    assert counted[-1] == BASE_INPUT_TOKENS + config.budgets.max_output_tokens_per_call


def test_a_game_action_after_a_full_reasoning_burst_starts_a_fresh_decision(
        tmp_path, store, monkeypatch):
    config, agent = benchmark_agent(tmp_path)
    runner, requests, counted = bursting_provider(config, agent, store, game_action, monkeypatch)
    result = runner.run()
    # The action ends the decision, so the next request drops the burst and counts as the
    # base prompt alone.
    assert result["reason"] == "AGENT_ABORT", result
    assert len(requests) == 2 and "long-burst" not in json.dumps(requests[1])
    assert counted[-1] == BASE_INPUT_TOKENS

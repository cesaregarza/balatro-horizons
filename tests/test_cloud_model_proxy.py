"""The model proxy, offline: what it forwards, what it holds back, and what each attempt
costs. A fake provider stands behind it, and a client on its unix socket stands in for the
worker. Nothing leaves the machine."""

import json
import os
import threading
import time
import uuid

import httpcore
import httpx
import pytest
from model_support import (
    FAKE_KEY,
    FAKE_TOKEN,
    REAL_HANDLER,
    REASONING,
    TEN,
    TEN_LIMITS,
    UNIT,
    USAGE,
    World,
    allow_unix_sockets,
    code_of,
    completed,
    events_of,
    follow_up,
    harness_body,
    luna_config,
    model_reply,
    paid,
    sse,
    stalled,
    wait_for,
)
from runner_support import episode_spending
from test_boundary import project

from balatro_horizons.cloud import model_proxy
from balatro_horizons.cloud.ledger import ModelSpend
from balatro_horizons.cloud.model_checks import digest
from balatro_horizons.cloud.model_proxy import upstream_client
from balatro_horizons.cloud.model_spend import (
    SpendBook,
    SpendRefused,
    ceiling_charges,
    count_charges,
    micro_usd,
    read_spend,
    totals,
)
from balatro_horizons.cloud.progress import Position, Session
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.context.build import context
from balatro_horizons.harness.loop import Runner
from balatro_horizons.harness.money import reservation_usd
from balatro_horizons.harness.transport import DirectProvider, ProviderFailure
from balatro_horizons.harness.transport.base import PREFLIGHT_PATH, PROGRESS_PATH
from balatro_horizons.harness.transport.openai import (
    OpenAIResponsesRuntime,
    native_messages,
    usage_charges,
    usage_cost,
)

COUNT_PATH = "/v1/responses/input_tokens"


@pytest.fixture(autouse=True)
def unix_sockets(monkeypatch):
    allow_unix_sockets(monkeypatch)


@pytest.fixture
def ten(tmp_path):
    """The ten-unit case: a cap of ten units, at ten dollars a million tokens."""
    return World(tmp_path, TEN, TEN_LIMITS, 10 * UNIT)


@pytest.fixture
def luna(tmp_path):
    config = luna_config(tmp_path)
    return World(tmp_path, config.models["luna6"], paid(config.budgets), 1_000_000)


def attempts(world):
    return world.spend().attempts


def without(body, name):
    return {key: value for key, value in body.items() if key != name}


def with_input(body, *items):
    return body | {"input": [*body["input"], *items]}


def user_blocks(*blocks):
    return {"role": "user", "content": list(blocks)}


# Each is refused before anything goes upstream: no count and no call. The worker gets only
# the code; the spend file names the check.
BODY_REFUSALS = {
    "server-held-context": ("request_fields",
                            lambda body: body | {"previous_response_id": "resp_1"}),
    "conversation": ("request_fields", lambda body: body | {"conversation": "conv_1"}),
    "stored-prompt": ("request_fields", lambda body: body | {"prompt": {"id": "pmpt_1"}}),
    "instructions": ("request_fields", lambda body: body | {"instructions": "elsewhere"}),
    "worker-count": ("request_fields", lambda body: body | {"input_tokens": 1}),
    "missing-field": ("request_fields", lambda body: without(body, "stream")),
    "model": ("model", lambda body: body | {"model": "gpt-6-sol"}),
    "stream": ("stream", lambda body: body | {"stream": False}),
    "store": ("store", lambda body: body | {"store": True}),
    "tier": ("service_tier", lambda body: body | {"service_tier": "priority"}),
    "truncation": ("truncation", lambda body: body | {"truncation": "auto"}),
    "output-over-cap": ("max_output_tokens", lambda body: body | {"max_output_tokens": 10_001}),
    "output-missing": ("request_fields", lambda body: without(body, "max_output_tokens")),
    "built-in-tool": ("tools", lambda body: body | {"tools": [
        *body["tools"], {"type": "web_search", "name": "search"}]}),
    "image": ("user_block_type", lambda body: with_input(body, user_blocks(
        {"type": "input_image", "image_url": "https://example.invalid/a.png"}))),
    "file": ("user_block_type", lambda body: with_input(body, user_blocks(
        {"type": "input_file", "file_id": "file_1"}))),
    "item-reference": ("input_item_type", lambda body: with_input(
        body, {"type": "item_reference", "id": "msg_1"})),
    "compaction": ("input_item_type", lambda body: with_input(
        body, {"type": "compaction", "encrypted_content": "x"})),
    "annotated-text": ("assistant_block_annotations", lambda body: with_input(body, {
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "a", "annotations": [{"url": "u"}]}]})),
    "other-include": ("include", lambda body: body | {"include": ["file_search_call.results"]}),
}


@pytest.mark.parametrize(("check", "change"), BODY_REFUSALS.values(), ids=BODY_REFUSALS)
def test_a_request_outside_the_harness_shapes_is_refused_and_nothing_goes_upstream(ten, check,
                                                                                   change):
    assert code_of(ten.post(change(harness_body(TEN, TEN_LIMITS)))) == (
        400, {"code": "MODEL_REQUEST_UNSUPPORTED"})
    assert ten.provider.requests == [] and attempts(ten) == {}
    assert ten.spend().refusals == {"MODEL_REQUEST_UNSUPPORTED": 1}
    assert ten.spend().refusal_checks == {check: 1}


def test_the_harness_shapes_pass_with_the_key_in_place_of_the_token_and_no_attempt_header(ten):
    assert ten.post(harness_body(TEN, TEN_LIMITS)).status_code == 200
    count, call = ten.provider.requests
    assert str(count.url) == "https://api.openai.com/v1/responses/input_tokens"
    assert str(call.url) == "https://api.openai.com/v1/responses"
    for request in (count, call):
        assert request.headers["authorization"] == "Bearer " + FAKE_KEY
        assert "x-bh-attempt" not in request.headers
        assert FAKE_TOKEN not in str(request.headers.raw) + request.content.decode()


@pytest.mark.parametrize("token", [None, "0" * 64, FAKE_KEY, FAKE_TOKEN[:-1]],
                         ids=["none", "another", "the-key", "truncated"])
def test_a_request_without_the_runs_token_is_refused_and_nothing_goes_upstream(ten, token):
    response = ten.post(harness_body(TEN, TEN_LIMITS), token=token)
    assert code_of(response) == (401, {"code": "MODEL_TOKEN_REFUSED"})
    assert ten.provider.requests == [] and attempts(ten) == {}


def raw_request(start, *headers, body=b""):
    lines = [start, "Authorization: Bearer " + FAKE_TOKEN, *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def status_and_code(reply):
    head, _, body = reply.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body)["code"]


RAW_REFUSALS = {
    "path": (raw_request("POST /v1/files HTTP/1.1", "Content-Length: 2", body=b"{}"),
             404, "MODEL_PATH_REFUSED"),
    "query": (raw_request("POST /v1/responses?stream=true HTTP/1.1", "Content-Length: 2",
                          body=b"{}"), 404, "MODEL_PATH_REFUSED"),
    "method": (raw_request("GET /v1/responses HTTP/1.1"), 405, "MODEL_METHOD_REFUSED"),
    "size": (raw_request("POST /v1/responses HTTP/1.1",
                         f"Content-Length: {TEN_LIMITS.max_request_bytes + 1}"),
             413, "MODEL_REQUEST_TOO_LARGE"),
    "no-length": (raw_request("POST /v1/responses HTTP/1.1"), 400, "MODEL_REQUEST_UNSUPPORTED"),
    "chunked": (raw_request("POST /v1/responses HTTP/1.1", "Transfer-Encoding: chunked",
                            body=b"2\r\n{}\r\n0\r\n\r\n"), 400, "MODEL_REQUEST_UNSUPPORTED"),
    "not-an-object": (raw_request("POST /v1/responses HTTP/1.1", "Content-Length: 3",
                                  body=b"[1]"), 400, "MODEL_REQUEST_UNSUPPORTED"),
    "repeated-key": (raw_request("POST /v1/responses HTTP/1.1", "Content-Length: 16",
                                 body=b'{"a": 1, "a": 2}'), 400, "MODEL_REQUEST_UNSUPPORTED"),
}


@pytest.mark.parametrize(("data", "status", "code"), RAW_REFUSALS.values(), ids=RAW_REFUSALS)
def test_the_path_method_size_and_framing_are_checked_and_nothing_goes_upstream(ten, data,
                                                                               status, code):
    assert status_and_code(ten.raw(data)) == (status, code)
    assert ten.provider.requests == []


RAW_CHECKS = {"no-length": "body_framing", "chunked": "body_framing",
              "not-an-object": "body_not_object", "repeated-key": "body_json"}


@pytest.mark.parametrize(("name", "check"), RAW_CHECKS.items(), ids=RAW_CHECKS)
def test_a_refused_body_names_its_check_in_the_spend_file(ten, name, check):
    data, _, code = RAW_REFUSALS[name]
    ten.raw(data)
    assert ten.spend().refusals == {code: 1}
    assert ten.spend().refusal_checks == {check: 1}


# JSON holds integers past float range; a check that converts one must never run before the
# checks ahead of it have held.
HUGE = 10 ** 400
OVERLAPPING = {
    "stream-then-huge-temperature": ("stream", {"stream": False, "temperature": HUGE}),
    "store-then-huge-temperature": ("store", {"store": True, "temperature": -HUGE}),
    "huge-temperature-alone": ("temperature", {"temperature": HUGE}),
    "tier-then-tokens-then-include": ("service_tier", {
        "service_tier": "flex", "max_output_tokens": HUGE, "include": []}),
}


@pytest.mark.parametrize(("check", "change"), OVERLAPPING.values(), ids=OVERLAPPING)
def test_several_invalid_fields_are_refused_on_the_first_check_in_order(ten, check, change):
    body = harness_body(TEN, TEN_LIMITS) | {"temperature": 1} | change
    assert code_of(ten.post(body)) == (400, {"code": "MODEL_REQUEST_UNSUPPORTED"})
    assert ten.provider.requests == [] and attempts(ten) == {}
    assert ten.spend().refusal_checks == {check: 1}


def test_a_refusals_check_is_a_closed_name_and_never_request_text(ten):
    marker = "unexpected_item_kind_7f3a"
    body = with_input(harness_body(TEN, TEN_LIMITS), {"type": marker, "text": marker})
    assert code_of(ten.post(body)) == (400, {"code": "MODEL_REQUEST_UNSUPPORTED"})
    assert ten.spend().refusal_checks == {"input_item_type": 1}
    assert marker not in ten.path.read_text()
    assert totals(ten.spend()).refusal_checks == {"input_item_type": 1}


def test_sealing_keeps_each_refusal_and_check_the_proxys_own_snapshot_held():
    from balatro_horizons.cloud.controller import with_kept_refusals

    spend = {"cap_usd": 1.0, "measured_usd": 0.0, "exposure_usd": 0.0, "open_usd": 0.0,
             "paid_calls": 0, "count_calls": 0}
    kept = ModelSpend(**spend, refusals={"MODEL_REQUEST_UNSUPPORTED": 2},
                      refusal_checks={"model": 2})
    found = ModelSpend(**spend, refusals={"MODEL_REQUEST_UNSUPPORTED": 1, "MODEL_COUNT_RATE": 1},
                       refusal_checks={"model": 1, "tools": 1})
    assert with_kept_refusals(found, kept) == ModelSpend(
        **spend, refusals={"MODEL_REQUEST_UNSUPPORTED": 2, "MODEL_COUNT_RATE": 1},
        refusal_checks={"model": 2, "tools": 1})


def test_a_paid_request_needs_an_attempt_id_and_one_already_recorded_is_never_sent_again(ten):
    body = harness_body(TEN, TEN_LIMITS)
    assert code_of(ten.post(body, attempt=False)) == (400, {"code": "MODEL_ATTEMPT_MISSING"})
    assert code_of(ten.post(body, attempt="not-an-id")) == (400, {"code": "MODEL_ATTEMPT_MISSING"})
    assert ten.provider.requests == []
    attempt = uuid.uuid4().hex
    assert ten.post(body, attempt=attempt).status_code == 200
    sent = len(ten.provider.requests)
    assert code_of(ten.post(body, attempt=attempt)) == (409, {"code": "MODEL_ATTEMPT_DUPLICATE"})
    assert ten.provider.requests[sent:] == []
    assert list(attempts(ten)) == [attempt] and len(ten.provider.paid()) == 1


def test_the_reservation_is_on_disk_before_the_provider_sees_the_request(ten):
    ten.provider.counts = [50_000]
    attempt = uuid.uuid4().hex
    assert ten.post(harness_body(TEN, TEN_LIMITS), attempt=attempt).status_code == 200
    at_count, at_call = ten.provider.on_disk
    assert at_count.attempts == {}
    # The attempt was on disk, reserved and dispatched, before its call arrived.
    assert list(at_call.attempts) == [attempt]
    found = at_call.attempts[attempt]
    assert (found.state, found.reserved_micro_usd) == ("dispatched", 6 * UNIT)
    assert at_call.upstream_calls == {"paid": 1, "count": 1}


def test_the_reservation_is_the_proxys_own_count_of_the_request_never_its_bytes(ten):
    body = harness_body(TEN, TEN_LIMITS)
    ten.provider.counts = [50_000]
    attempt = uuid.uuid4().hex
    ten.post(body, attempt=attempt)
    # The count of this request's count payload, before the call.
    assert [request.url.path for request in ten.provider.requests] == [
        COUNT_PATH, "/v1/responses"]
    count, call = ten.provider.requests
    assert json.loads(count.content) == OpenAIResponsesRuntime.count_payload(body)
    # 50,000 counted tokens and the 10,000 output cap, both at ten dollars a million.
    assert attempts(ten)[attempt].reserved_micro_usd == 600_000


def test_a_count_the_worker_got_is_never_the_reservation(ten):
    body = harness_body(TEN, TEN_LIMITS)
    # The worker's count call is answered with one token; the proxy's own, with 50,000.
    ten.provider.counts = [1, 50_000]
    worker_count = ten.post(OpenAIResponsesRuntime.count_payload(body), path=COUNT_PATH)
    assert worker_count.json()["input_tokens"] == 1
    attempt = uuid.uuid4().hex
    ten.post(body, attempt=attempt)
    assert attempts(ten)[attempt].reserved_micro_usd == 6 * UNIT
    assert ten.spend().upstream_calls == {"paid": 1, "count": 2}


def test_position_protocol_is_private_and_closed_during_replay(ten, tmp_path):
    body = harness_body(TEN, TEN_LIMITS)
    ten.proxy._private_seed = "SECRET_FIXTURE"
    ten.proxy.progress = Session(Position(tmp_path / "progress"))
    begin = {"contract": "a" * 64}
    assert ten.post(begin, path=PROGRESS_PATH, token=None).status_code == 401
    assert ten.post(begin | {"note": "SECRET_FIXTURE"}, path=PROGRESS_PATH).status_code == 400
    assert ten.post(begin | {"note": "unexpected"}, path=PROGRESS_PATH).status_code == 400
    assert ten.post(begin, path=PROGRESS_PATH).json()["steps"] == 0
    assert ten.post(body).status_code == 400
    assert ten.post(body, path=PREFLIGHT_PATH).status_code == 400
    assert ten.provider.requests == [] and attempts(ten) == {}


@pytest.mark.parametrize("mode", ["same", "different", "worker_count"])
def test_only_one_identical_request_can_reuse_a_controller_preflight(ten, tmp_path, mode):
    ten.proxy._private_seed = "SECRET_FIXTURE"
    ten.proxy.progress = Session(Position(tmp_path / "progress"))
    ten.post({"contract": "a" * 64}, path=PROGRESS_PATH).raise_for_status()
    ten.post({"decision": 0, "state": "b" * 64}, path=PROGRESS_PATH).raise_for_status()
    body = harness_body(TEN, TEN_LIMITS)
    ten.provider.counts = [1, 50_000]
    if mode == "worker_count":
        ten.post(OpenAIResponsesRuntime.count_payload(body), path=COUNT_PATH).raise_for_status()
    else:
        assert ten.post(body, path=PREFLIGHT_PATH).json()["input_tokens"] == 1
        if mode == "different":
            body = with_input(body, {"role": "user", "content": "a different prompt"})
        else:
            ten.post(body).raise_for_status()
            assert ten.spend().upstream_calls == {"paid": 1, "count": 1}
    attempt = uuid.uuid4().hex
    ten.post(body, attempt=attempt).raise_for_status()
    assert attempts(ten)[attempt].reserved_micro_usd == 6 * UNIT
    assert ten.spend().upstream_calls["count"] == 2


FAILED_COUNTS = {
    "error-status": httpx.Response(500, json={"error": {"code": "server_error"}}),
    "negative": httpx.Response(200, json={"input_tokens": -1}),
    "not-a-number": httpx.Response(200, json={"input_tokens": True}),
    "not-json": httpx.Response(200, content=b"not json"),
    "too-large": httpx.Response(200, json={"input_tokens": 1, "pad": "x" * 70_000}),
    "unreachable": httpx.ConnectError("refused"),
    "timeout": httpx.ReadTimeout("slow"),
}


@pytest.mark.parametrize("answer", FAILED_COUNTS.values(), ids=FAILED_COUNTS)
def test_a_failed_count_refuses_the_request_and_nothing_is_dispatched(ten, answer):
    ten.provider.counts = [answer]
    assert code_of(ten.post(harness_body(TEN, TEN_LIMITS))) == (
        503, {"code": "MODEL_COUNT_UNAVAILABLE"})
    assert ten.provider.paid() == [] and attempts(ten) == {}


def test_a_count_over_the_configs_input_limit_is_refused(ten):
    ten.provider.counts = [60_001]
    assert code_of(ten.post(harness_body(TEN, TEN_LIMITS))) == (
        403, {"code": "MODEL_INPUT_OVER_LIMIT"})
    assert ten.provider.paid() == [] and attempts(ten) == {}


def test_each_admission_is_checked_against_what_remains_of_the_cap(ten):
    body = harness_body(TEN, TEN_LIMITS)
    # 51,000 tokens measured at ten dollars a million: 5.1 units spent.
    ten.provider.counts = [50_000, 50_000, 40_000, 30_000]
    ten.provider.replies = [sse(completed(usage=USAGE | {"input_tokens": 50_000,
                                                         "output_tokens": 1_000}))]
    assert ten.post(body).status_code == 200
    (spent,) = attempts(ten).values()
    assert spent.measured_micro_usd == 510_000
    # With 5.1 spent, another 6 doesn't fit, nor does 5; 4 does.
    assert code_of(ten.post(body)) == (403, {"code": "MODEL_RUN_CAP"})
    assert code_of(ten.post(body)) == (403, {"code": "MODEL_RUN_CAP"})
    assert ten.post(body).status_code == 200
    assert len(ten.provider.paid()) == 2
    assert ten.spend().refusals == {"MODEL_RUN_CAP": 2}


def died(world):
    """The launch's process ends: its proxy stops serving and writes nothing more."""
    world.proxy._listener.close()


def test_the_ten_unit_restart_case_holds_the_lost_attempt_and_never_resends_it(ten):
    body = harness_body(TEN, TEN_LIMITS)
    # An accepted 6-unit attempt is dispatched and loses its usage.
    ten.provider.counts = [50_000]
    ten.provider.replies = [sse(completed(usage=None))]
    first = uuid.uuid4().hex
    assert ten.post(body, attempt=first).status_code == 200
    assert attempts(ten)[first].state == "exposure"
    # The controller restarts, and a proxy is rebuilt over the same spend file.
    died(ten)
    ten.proxy = ten.start()
    sent = len(ten.provider.requests)
    assert code_of(ten.post(body, attempt=first)) == (409, {"code": "MODEL_ATTEMPT_DUPLICATE"})
    assert ten.provider.requests[sent:] == []
    # A distinct 5-unit attempt doesn't fit: 6 held and 5 more is over 10.
    ten.provider.counts = [40_000]
    assert code_of(ten.post(body)) == (403, {"code": "MODEL_RUN_CAP"})
    assert [request.url.path for request in ten.provider.requests[sent:]] == [COUNT_PATH]
    assert ten.spend().upstream_calls == {"paid": 1, "count": 2}


def test_an_attempt_open_when_its_proxy_ended_is_exposure_once_the_file_is_read_again(tmp_path):
    path = tmp_path / "spend.json"
    book = SpendBook(path, "r1", "gpt-6-luna", 10 * UNIT)
    book.admit("a" * 32, 6 * UNIT)
    book.dispatched("a" * 32)
    again = SpendBook(path, "r1", "gpt-6-luna", 10 * UNIT)
    assert again.spend.attempts["a" * 32].state == "exposure"
    assert read_spend(path).attempts["a" * 32].state == "exposure"
    with pytest.raises(ValueError, match="MODEL_SPEND_MISMATCH"):
        SpendBook(path, "r1", "gpt-6-luna", 11 * UNIT)


def test_nothing_goes_upstream_once_the_spend_file_is_final(tmp_path):
    book = SpendBook(tmp_path / "spend.json", "r1", "gpt-6-luna", 10 * UNIT)
    book.admit("a" * 32, 6 * UNIT)
    book.finalize()
    written = book.path.read_bytes()
    for send in (book.count_call, lambda: book.dispatched("a" * 32)):
        with pytest.raises(SpendRefused, match="MODEL_RUN_CLOSED"):
            send()
    assert book.path.read_bytes() == written
    assert read_spend(book.path).attempts["a" * 32].state == "exposure"


def through_the_proxy(world, monkeypatch):
    """The worker's environment for a model episode: the token where the key would be,
    and the proxy's socket."""
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_TOKEN)
    monkeypatch.setenv("BH_MODEL_PROXY_SOCKET", str(world.proxy.socket_path))
    config = luna_config(world.root)
    config.budgets = world.limits
    return config, DirectProvider(world.model, world.limits)


def carries_reasoning(request):
    return any(item.get("type") == "reasoning" for item in json.loads(request.content)["input"])


def dispatched(world):
    """Each paid call the provider saw, with the ID of the attempt the spend file held as
    dispatched when the call arrived."""
    found = []
    for request, on_disk in zip(world.provider.requests, world.provider.on_disk, strict=True):
        if request.url.path == "/v1/responses":
            (attempt_id,) = [attempt_id for attempt_id, attempt in on_disk.attempts.items()
                             if attempt.state == "dispatched"]
            found.append((request, attempt_id))
    return found


def test_the_runtime_reaches_the_provider_only_through_the_proxy_and_its_spend_is_measured(
        luna, store, monkeypatch):
    luna.provider.reply = model_reply()
    config, policy = through_the_proxy(luna, monkeypatch)
    summary = Runner(store, config, FakeGame(), policy, episode_spending(store, config)).run()
    assert summary["outcome"] == "WIN" and summary["committed_actions"] > 0
    spend = luna.spend()
    sent = luna.provider.paid()
    assert len(sent) == len(spend.attempts) == summary["provider_calls"]
    # Each call settles at 1,000 input tokens at 0.10 and 200 output at 0.50: 200
    # micro-dollars, the cost the harness recorded too.
    assert {(attempt.state, attempt.measured_micro_usd)
            for attempt in spend.attempts.values()} == {("measured", 200)}
    assert totals(spend).measured_usd == pytest.approx(summary["cost_usd"])
    assert summary["cost_usd"] == pytest.approx(len(sent) * 0.0002)
    # A follow-up that sends its decision's reasoning back is held at the ceiling; any
    # other request at the proxy's own count of it, made just before it.
    for request, attempt_id in dispatched(luna):
        reserved = spend.attempts[attempt_id].reserved_micro_usd
        if carries_reasoning(request):
            assert reserved == 287_076
        else:
            count = luna.provider.requests[luna.provider.requests.index(request) - 1]
            assert count.url.path == COUNT_PATH
            assert json.loads(count.content) == OpenAIResponsesRuntime.count_payload(
                json.loads(request.content))
            assert reserved == 16_397
    assert sum(map(carries_reasoning, sent)) == summary["committed_actions"]
    for request in luna.provider.requests:
        assert request.headers["authorization"] == "Bearer " + FAKE_KEY
        assert FAKE_TOKEN not in request.content.decode()
    assert FAKE_KEY not in json.dumps(store.events(summary["episode_id"]))
    assert not spend.reservation_exceeded and spend.refusals == {}


def test_a_harness_retry_is_a_new_attempt_with_its_own_reservation(luna, store, monkeypatch):
    # The first call meets a provider error, which the harness retries. The proxy keeps the
    # first attempt's reservation as exposure and reserves the retry anew.
    luna.provider.replies = [httpx.Response(500, headers={"retry-after": "0"},
                                            json={"error": {"code": "server_error"}})]
    luna.provider.reply = model_reply()
    config, policy = through_the_proxy(luna, monkeypatch)
    summary = Runner(store, config, FakeGame(), policy, episode_spending(store, config)).run()
    assert summary["outcome"] == "WIN"
    final = attempts(luna)
    (first, failed), (again, retried) = dispatched(luna)[:2]
    assert json.loads(first.content) == json.loads(again.content) and failed != retried
    assert (final[failed].state, final[failed].reserved_micro_usd) == ("exposure", 16_397)
    assert (final[retried].state, final[retried].reserved_micro_usd) == ("measured", 16_397)
    assert {attempt.state for key, attempt in final.items() if key != failed} == {"measured"}
    assert len(final) == len(luna.provider.paid()) == summary["provider_calls"]


def test_a_proxy_refusal_reaches_the_runtime_as_its_code_and_only_unavailable_is_retryable(
        luna, monkeypatch):
    _, policy = through_the_proxy(luna, monkeypatch)
    body = policy.request(context(project(FakeGame().observe_private())), [])
    # The worker's own count, then the proxy's, which fails.
    luna.provider.counts = [100, httpx.Response(500)]
    with pytest.raises(ProviderFailure) as raised:
        policy.send(body)
    assert (raised.value.code, raised.value.retryable) == ("MODEL_COUNT_UNAVAILABLE", True)
    luna.proxy.book.close()
    with pytest.raises(ProviderFailure) as raised:
        policy.send(body)
    assert (raised.value.code, raised.value.retryable) == ("MODEL_RUN_CLOSED", False)
    assert luna.provider.paid() == []


def test_a_reasoning_item_this_run_saw_returned_is_reserved_at_the_documented_ceiling(luna, monkeypatch):
    # The proxy must accept a verified continuation larger than the former request cap.
    monkeypatch.setitem(REASONING, "encrypted_content", "x" * 320_000)
    body = harness_body(luna.model, luna.limits)
    assert luna.post(body).status_code == 200
    assert read_spend(luna.path).reasoning_digests == [digest(REASONING)]
    counted = len(luna.provider.counted())
    attempt = uuid.uuid4().hex
    assert luna.post(follow_up(body), attempt=attempt).status_code == 200
    # No count for a request that sends reasoning back: the window at 0.25 and the 32,768
    # output cap at 0.75, both per million.
    assert len(luna.provider.counted()) == counted
    assert attempts(luna)[attempt].reserved_micro_usd == 287_076


@pytest.mark.parametrize("item", [
    REASONING | {"encrypted_content": "opaque-changed"},
    REASONING | {"status": "completed"},
    without(REASONING, "summary"),
    REASONING | {"id": "rs_other"},
], ids=["content-changed", "field-added", "field-dropped", "unrecorded"])
def test_a_reasoning_item_not_exactly_as_returned_is_refused_with_nothing_dispatched(luna,
                                                                                    item):
    body = harness_body(luna.model, luna.limits)
    luna.post(body)
    sent = len(luna.provider.requests)
    assert code_of(luna.post(follow_up(body, item))) == (
        403, {"code": "MODEL_REASONING_REPLAY_UNVERIFIED"})
    assert luna.provider.requests[sent:] == []


def test_reasoning_sent_back_without_a_documented_ceiling_is_refused_unsent(ten):
    body = harness_body(TEN, TEN_LIMITS)
    ten.post(body)
    sent = len(ten.provider.requests)
    assert code_of(ten.post(follow_up(body))) == (
        403, {"code": "MODEL_REASONING_REPLAY_UNBOUNDED"})
    assert ten.provider.requests[sent:] == []


def test_reasoning_from_a_response_that_did_not_complete_is_never_recorded(luna):
    luna.provider.replies = [sse(completed(status="incomplete"))]
    luna.post(harness_body(luna.model, luna.limits))
    assert read_spend(luna.path).reasoning_digests == []


def test_an_attempt_is_released_only_when_its_connection_failed_before_anything_went_out(ten):
    ten.provider.replies = [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow")]
    body = harness_body(TEN, TEN_LIMITS)
    for _ in range(2):
        assert code_of(ten.post(body)) == (503, {"code": "MODEL_UPSTREAM_UNREACHABLE"})
    assert [attempt.state for attempt in attempts(ten).values()] == ["released", "released"]
    assert ten.spend().upstream_calls["paid"] == 2


class Dropped(httpx.SyncByteStream):
    """A stream that loses its connection after its first events."""

    def __iter__(self):
        yield events_of(completed(), cut=True).encode()
        raise httpx.ReadError("dropped")


EXPOSURES = {
    "error-status": httpx.Response(500, json={"error": {"code": "server_error"}}),
    "rate-limited": httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}}),
    "ambiguous-status": httpx.Response(302, headers={"location": "https://example.invalid"}),
    "not-a-stream": httpx.Response(200, json=completed()),
    "timeout": httpx.ReadTimeout("slow"),
    "lost-before-anything": httpx.RemoteProtocolError("closed"),
    "disconnect": httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 stream=Dropped()),
    "cut-stream": sse(completed(), cut=True),
    "error-event": httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content='data: {"type": "error", "code": "server_error"}\n\n'),
    "missing-usage": sse(completed(usage=None)),
    "malformed-usage": sse(completed(usage=USAGE | {"input_tokens": -1})),
    "unclassified-usage": sse(completed(usage=without(USAGE, "input_tokens_details"))),
}


@pytest.mark.parametrize("name", EXPOSURES)
def test_every_dispatched_attempt_without_a_measured_usage_keeps_its_reservation(ten, name):
    ten.provider.counts = [50_000]
    ten.provider.replies = [EXPOSURES[name]]
    attempt = uuid.uuid4().hex
    try:
        ten.post(harness_body(TEN, TEN_LIMITS), attempt=attempt)
        lost = False
    except httpx.RemoteProtocolError:
        lost = True
    # A relay the proxy stopped, on a failed upstream read or on its own parse of the
    # stream, ends without its last chunk.
    assert lost == (name in ("disconnect", "error-event"))
    found = attempts(ten)[attempt]
    assert (found.state, found.reserved_micro_usd, found.measured_micro_usd) == (
        "exposure", 6 * UNIT, None)
    assert len(ten.provider.paid()) == 1 == ten.spend().upstream_calls["paid"]


def test_only_a_completed_stream_with_a_well_formed_usage_is_measured(ten):
    ten.provider.counts = [50_000]
    attempt = uuid.uuid4().hex
    ten.post(harness_body(TEN, TEN_LIMITS), attempt=attempt)
    found = attempts(ten)[attempt]
    # 1,200 tokens at ten dollars a million.
    assert (found.state, found.measured_micro_usd) == ("measured", 12_000)


def test_a_measured_cost_over_its_reservation_blocks_every_later_request(ten):
    body = harness_body(TEN, TEN_LIMITS)
    ten.provider.counts = [100]
    ten.provider.replies = [sse(completed(usage=USAGE | {"input_tokens": 100_000}))]
    ten.post(body)
    assert ten.spend().reservation_exceeded
    sent = len(ten.provider.requests)
    for path, payload in (("/v1/responses", body),
                          (COUNT_PATH, OpenAIResponsesRuntime.count_payload(body))):
        assert code_of(ten.post(payload, path=path)) == (
            403, {"code": "MODEL_RESERVATION_EXCEEDED"})
    assert ten.provider.requests[sent:] == []


def test_the_stream_passes_back_whole_with_only_the_headers_the_harness_reads(ten):
    response = completed()
    ten.provider.replies = [sse(response, headers={"openai-organization": "org-stand-in",
                                                   "x-request-id": "req_1",
                                                   "retry-after": "3"})]
    reply = ten.post(harness_body(TEN, TEN_LIMITS))
    assert reply.text == events_of(response)
    assert dict(reply.headers) == {"content-type": "text/event-stream", "retry-after": "3",
                                   "transfer-encoding": "chunked", "connection": "close"}


@pytest.mark.parametrize("phase", ["final_answer", "commentary", None])
def test_replayed_assistant_phase_survives_count_and_paid_retry(ten, phase):
    message = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
               "phase": phase, "content": [{"type": "output_text", "text": "No action yet."}]}
    retry = native_messages([message], {"error": "NO_OPERATION"})
    body = with_input(harness_body(TEN, TEN_LIMITS), *retry)
    assert ten.post(OpenAIResponsesRuntime.count_payload(body), path=COUNT_PATH).status_code == 200
    assert ten.post(body).status_code == 200
    assert len(ten.provider.counted()) == 2 and len(ten.provider.paid()) == 1
    for request in ten.provider.requests:
        assert json.loads(request.content)["input"][-2:] == retry


def test_phase_is_restricted_to_known_values_on_assistant_messages(ten):
    message = {"type": "message", "role": "assistant",
               "content": [{"type": "output_text", "text": "x"}]}
    base = harness_body(TEN, TEN_LIMITS)
    for item in (message | {"phase": "unknown"}, message | {"phase": {}},
                 {"role": "user", "content": "x", "phase": "final_answer"},
                 {"role": "developer", "content": [], "phase": None}):
        body = with_input(base, item)
        for path, payload in (("/v1/responses", body),
                              (COUNT_PATH, OpenAIResponsesRuntime.count_payload(body))):
            assert code_of(ten.post(payload, path=path)) == (
                400, {"code": "MODEL_REQUEST_UNSUPPORTED"})
    assert not ten.provider.requests and not attempts(ten)
    assert ten.spend().refusal_checks == {"message_phase": 8}


def test_a_worker_count_call_has_its_own_schema_reserves_nothing_and_goes_upstream_once(ten):
    payload = OpenAIResponsesRuntime.count_payload(harness_body(TEN, TEN_LIMITS))
    ten.provider.counts = [1234]
    response = ten.post(payload, path=COUNT_PATH)
    assert response.json() == {"object": "response.input_tokens", "input_tokens": 1234}
    assert len(ten.provider.requests) == 1 and attempts(ten) == {}
    for changed in (payload | {"stream": True}, payload | {"max_output_tokens": 10},
                    without(payload, "truncation"), payload | {"model": "gpt-6-sol"}):
        assert code_of(ten.post(changed, path=COUNT_PATH)) == (
            400, {"code": "MODEL_REQUEST_UNSUPPORTED"})
    assert len(ten.provider.requests) == 1
    assert ten.spend().upstream_calls == {"paid": 0, "count": 1}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_worker_count_calls_are_limited_to_thirty_a_minute(tmp_path):
    clock = Clock()
    world = World(tmp_path, TEN, TEN_LIMITS, 10 * UNIT, monotonic=clock)
    payload = OpenAIResponsesRuntime.count_payload(harness_body(TEN, TEN_LIMITS))
    for _ in range(30):
        assert world.post(payload, path=COUNT_PATH).status_code == 200
    clock.now += 59
    refused = world.post(payload, path=COUNT_PATH)
    assert code_of(refused) == (429, {"code": "MODEL_COUNT_RATE"})
    assert refused.headers["retry-after"] == "1"
    assert len(world.provider.requests) == 30
    clock.now += 1
    assert world.post(payload, path=COUNT_PATH).status_code == 200


def test_the_upstream_client_makes_one_connection_attempt_and_never_retries(monkeypatch):
    connects = []

    def refuse(backend, *arguments, **options):
        connects.append(options.get("host"))
        raise httpcore.ConnectError("no network in tests")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", refuse)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", REAL_HANDLER)
    with upstream_client() as client, pytest.raises(httpx.ConnectError):
        client.post("https://api.openai.com/v1/responses", content=b"{}")
    assert connects == ["api.openai.com"]


def test_a_dispatched_attempt_reaches_the_provider_once_whatever_comes_back(ten):
    ten.provider.replies = [httpx.Response(503, json={"error": {"code": "server_error"}})]
    ten.post(harness_body(TEN, TEN_LIMITS))
    assert len(ten.provider.paid()) == 1 == ten.spend().upstream_calls["paid"]


def in_background(call):
    results = []
    thread = threading.Thread(target=lambda: results.append(call()), daemon=True)
    thread.start()
    return thread, results


def test_an_attempt_in_flight_past_the_fence_is_exposure_and_its_late_settlement_is_dropped(
        ten, monkeypatch):
    monkeypatch.setattr(model_proxy, "FENCE_SECONDS", 0.3)
    stall, response = stalled(completed())
    ten.provider.counts = [50_000]
    ten.provider.replies = [response]
    attempt = uuid.uuid4().hex
    worker, _ = in_background(lambda: ten.post(harness_body(TEN, TEN_LIMITS), attempt=attempt))
    assert stall.started.wait(10)
    began = time.monotonic()
    ten.proxy.close()
    assert time.monotonic() - began < 2
    final = ten.spend()
    assert final.final and final.attempts[attempt].state == "exposure"
    before, written = os.stat(ten.path), ten.path.read_bytes()
    # The provider finishes the stream, usage and all, after the final snapshot.
    stall.go.set()
    worker.join(10)
    assert wait_for(ten.proxy._idle.is_set)
    after = os.stat(ten.path)
    assert (after.st_ino, after.st_mtime_ns, ten.path.read_bytes()) == (
        before.st_ino, before.st_mtime_ns, written)
    assert not ten.proxy.socket_path.exists()


def test_a_request_still_being_checked_when_the_fence_closes_admission_is_refused(ten,
                                                                                  monkeypatch):
    monkeypatch.setattr(model_proxy, "FENCE_SECONDS", 5)
    counting, go = threading.Event(), threading.Event()

    def slow_count(request):
        counting.set()
        go.wait(10)
        return httpx.Response(200, json={"input_tokens": 100})

    ten.provider.counts = [slow_count]
    worker, results = in_background(lambda: ten.post(harness_body(TEN, TEN_LIMITS)))
    assert counting.wait(10)
    closer, _ = in_background(ten.proxy.close)
    wait_for(lambda: ten.proxy.book.closed, 2)
    go.set()
    worker.join(10)
    closer.join(10)
    assert code_of(results[0]) == (403, {"code": "MODEL_RUN_CLOSED"})
    assert ten.provider.paid() == []
    assert ten.spend().final and attempts(ten) == {}


def held_at(book, name):
    """Hold each call to the book's `name` just before it takes the book's lock, until the
    test lets it go."""
    reached, go = threading.Event(), threading.Event()
    handoff = getattr(book, name)

    def held(*arguments):
        reached.set()
        assert go.wait(10)
        return handoff(*arguments)

    setattr(book, name, held)
    return reached, go


def held_after(book, name):
    """Hold each call to the book's `name` just after it returns, until the test lets it
    go."""
    returned, go = threading.Event(), threading.Event()
    handoff = getattr(book, name)

    def held(*arguments):
        result = handoff(*arguments)
        returned.set()
        assert go.wait(10)
        return result

    setattr(book, name, held)
    return returned, go


@pytest.mark.parametrize("let_go", ["during-the-fence-wait", "after-the-final-snapshot"])
def test_a_paid_request_that_loses_its_handoff_to_the_fence_is_released_and_never_sent(
        ten, monkeypatch, let_go):
    monkeypatch.setattr(model_proxy, "FENCE_SECONDS",
                        5 if let_go == "during-the-fence-wait" else 0.3)
    reached, go = held_at(ten.proxy.book, "dispatched")
    attempt = uuid.uuid4().hex
    worker, results = in_background(
        lambda: ten.post(harness_body(TEN, TEN_LIMITS), attempt=attempt))
    assert reached.wait(10) and attempts(ten)[attempt].state == "reserved"
    if let_go == "during-the-fence-wait":
        closer, _ = in_background(ten.proxy.close)
        assert wait_for(lambda: ten.proxy.book.closed, 2)
        go.set()
        closer.join(10)
    else:
        ten.proxy.close()
        assert ten.spend().final
        go.set()
    worker.join(10)
    assert code_of(results[0]) == (403, {"code": "MODEL_RUN_CLOSED"})
    assert ten.provider.paid() == []
    spend = ten.spend()
    assert spend.final and spend.attempts[attempt].state == "released"
    assert spend.upstream_calls["paid"] == 0


def slow_to_open(world):
    """The call is sent, and the fake upstream holds it before any response."""
    sending, go = threading.Event(), threading.Event()

    def reply(request):
        sending.set()
        assert go.wait(10)
        return sse(completed())

    world.provider.replies = [reply]
    return sending, go


def paused_after_its_handoff(world):
    """The call pauses once `dispatched()` has returned, before it enters the transport."""
    return held_after(world.proxy.book, "dispatched")


@pytest.mark.parametrize("hold", [slow_to_open, paused_after_its_handoff],
                         ids=["slow-to-open", "paused-after-its-handoff"])
def test_a_paid_request_that_won_its_handoff_stays_exposure_when_its_send_outlasts_the_fence(
        ten, monkeypatch, hold):
    monkeypatch.setattr(model_proxy, "FENCE_SECONDS", 0.3)
    held, go = hold(ten)
    attempt = uuid.uuid4().hex
    worker, _ = in_background(lambda: ten.post(harness_body(TEN, TEN_LIMITS), attempt=attempt))
    assert held.wait(10) and attempts(ten)[attempt].state == "dispatched"
    began = time.monotonic()
    ten.proxy.close()
    assert time.monotonic() - began < 2
    final = ten.spend()
    assert final.final and final.attempts[attempt].state == "exposure"
    assert totals(final).exposure_usd == micro_usd(count_charges(TEN, TEN_LIMITS, 100)) / 1e6
    before, written = os.stat(ten.path), ten.path.read_bytes()
    # At the final snapshot, the slow call has reached the provider; the paused one hasn't.
    assert len(ten.provider.paid()) == (1 if hold is slow_to_open else 0)
    # The call goes on, and the provider answers in full after the final snapshot.
    go.set()
    worker.join(10)
    assert wait_for(ten.proxy._idle.is_set)
    after = os.stat(ten.path)
    assert (after.st_ino, after.st_mtime_ns, ten.path.read_bytes()) == (
        before.st_ino, before.st_mtime_ns, written)
    assert len(ten.provider.paid()) == 1


def test_a_count_call_that_loses_its_handoff_to_the_fence_is_never_sent(ten, monkeypatch):
    monkeypatch.setattr(model_proxy, "FENCE_SECONDS", 5)
    reached, go = held_at(ten.proxy.book, "count_call")
    payload = OpenAIResponsesRuntime.count_payload(harness_body(TEN, TEN_LIMITS))
    worker, results = in_background(lambda: ten.post(payload, path=COUNT_PATH))
    assert reached.wait(10)
    closer, _ = in_background(ten.proxy.close)
    assert wait_for(lambda: ten.proxy.book.closed, 2)
    go.set()
    worker.join(10)
    closer.join(10)
    assert code_of(results[0]) == (403, {"code": "MODEL_RUN_CLOSED"})
    assert ten.provider.counted() == []
    assert ten.spend().upstream_calls["count"] == 0


def test_a_proxy_over_a_final_spend_file_refuses_everything_as_closed(ten):
    ten.proxy.close()
    ten.proxy = ten.start()
    assert code_of(ten.post(harness_body(TEN, TEN_LIMITS))) == (
        403, {"code": "MODEL_RUN_CLOSED"})
    assert ten.provider.requests == []


def test_the_ceiling_is_the_window_at_the_highest_input_rate_and_the_cap_at_the_highest_output(
        tmp_path):
    config = luna_config(tmp_path)
    model = config.models["luna6"]
    # 1,050,000 at 0.25 and 32,768 at 0.75 per million; at the standard rates, 0.125 and
    # 0.50, it would be 147,634.
    assert micro_usd(ceiling_charges(model, config.budgets)) == 287_076
    full = config.budgets.model_copy(update={"max_output_tokens_per_call": 128_000})
    assert micro_usd(ceiling_charges(model, full)) == 358_500
    assert ceiling_charges(TEN, TEN_LIMITS) is None


@pytest.mark.parametrize(("tokens", "expected"), [
    (271_999, 50_384), (272_000, 50_384), (272_001, 92_577)])
def test_a_count_over_272000_tokens_is_reserved_at_the_long_context_rates(tmp_path, tokens,
                                                                         expected):
    config = luna_config(tmp_path)
    limits = config.budgets.model_copy(update={"max_input_tokens_per_call": 300_000})
    # At or below the threshold, 0.125 a million for input and 0.50 for output; above it,
    # 0.25 and 0.75 for the whole request. Rounded up to the micro-dollar.
    assert micro_usd(count_charges(config.models["luna6"], limits, tokens)) == expected


def test_a_count_over_272000_tokens_with_no_long_context_rates_is_unbounded():
    limits = TEN_LIMITS.model_copy(update={"max_input_tokens_per_call": 300_000})
    assert count_charges(TEN, limits, 272_000) is not None
    assert count_charges(TEN, limits, 272_001) is None


def test_a_model_with_no_tier_prices_a_usage_over_272000_tokens_at_its_standard_rates():
    # Its count over 272,000 is refused as unbounded, but a usage that comes back larger is
    # still measured, so a cost over the reservation shows instead of hiding behind it.
    usage = USAGE | {"input_tokens": 272_001}
    assert usage_charges(TEN, {"usage": usage}) == [(272_001, 10), (0, 10), (0, 10), (200, 10)]


@pytest.mark.parametrize(("input_tokens", "expected"), [
    (271_999, 27_300), (272_000, 27_300), (272_001, 54_551)])
def test_usage_is_priced_at_the_tier_its_own_input_tokens_fall_in(tmp_path, input_tokens,
                                                                  expected):
    model = luna_config(tmp_path).models["luna6"]
    # The input at 0.10 and 200 output tokens at 0.50; above 272,000, at 0.20 and 0.75.
    usage = USAGE | {"input_tokens": input_tokens}
    assert micro_usd(usage_charges(model, {"usage": usage})) == expected


# Over 272,000 input tokens, of which 100,000 are cached and 50,000 cache writes, and 10,000
# output tokens, 8,000 of them reasoning.
LONG = {"input_tokens": 300_000, "output_tokens": 10_000,
        "input_tokens_details": {"cached_tokens": 100_000, "cache_write_tokens": 50_000},
        "output_tokens_details": {"reasoning_tokens": 8_000}}


def test_a_long_context_request_is_priced_in_full_reasoning_output_included(tmp_path):
    model = luna_config(tmp_path).models["luna6"]
    # 150,000 at 0.20, 100,000 cached at 0.02, 50,000 writes at 0.25 and all 10,000 output
    # tokens at 0.75.
    assert usage_cost(model, {"usage": LONG}, 1) == pytest.approx(0.052)
    assert micro_usd(usage_charges(model, {"usage": LONG})) == 52_000


def test_the_harness_reservation_uses_the_tier_its_input_limit_falls_in(tmp_path):
    config = luna_config(tmp_path)
    model = config.models["luna6"]
    # The config's own cap lies above the standard rates' limit, so the hold is at the
    # long-context tier.
    assert reservation_usd(model, config.budgets) == pytest.approx(
        (1_017_232 * 0.25 + 32_768 * 0.75) / 1e6)
    under = config.budgets.model_copy(update={"max_input_tokens_per_call": 32_768})
    assert reservation_usd(model, under) == pytest.approx(0.02048)


def test_the_benchmark_agent_may_send_its_window_less_one_full_answer(tmp_path):
    config = luna_config(tmp_path)
    budgets, model = config.budgets, config.models["luna6"]
    assert (budgets.max_input_tokens_per_call + budgets.max_output_tokens_per_call
            == model.context_window_tokens)


@pytest.mark.parametrize(("input_tokens", "usd"), [
    # 122,000 uncached, 100,000 cached reads, 50,000 cache writes and 10,000 output tokens,
    # at the standard rates.
    (272_000, 0.02445),
    # One more uncached token, and every part is billed at the long-context tier's rates.
    (272_001, 0.0464002),
])
def test_long_context_usage_bills_each_part_once_at_its_tier(tmp_path, input_tokens, usd):
    model = luna_config(tmp_path).models["luna6"]
    response = {"usage": {
        "input_tokens": input_tokens, "output_tokens": 10_000,
        "input_tokens_details": {"cached_tokens": 100_000, "cache_write_tokens": 50_000},
    }}
    charges = usage_charges(model, response)
    assert [tokens for tokens, _ in charges] == [input_tokens - 150_000, 100_000, 50_000, 10_000]
    assert usage_cost(model, response, 1) == pytest.approx(usd)


ABORT = {"type": "function_call", "call_id": "call_abort", "status": "completed",
         "name": "abort_run", "arguments": json.dumps({"reason": "checked"})}


@pytest.mark.parametrize(("short", "dispatched", "reason"), [
    # The game's ledger takes the game's cap, so both caps refuse.
    (0.000001, 1, "EPISODE_AND_CAMPAIGN_COST_CAP"),
    (0, 2, "AGENT_ABORT"),
])
def test_a_call_the_game_s_budget_left_cant_hold_at_the_long_context_tier_is_never_sent(
        tmp_path, store, monkeypatch, short, dispatched, reason):
    # A helper call spends `first`; the follow-up then needs the full hold, reserved at the
    # long-context tier the cap falls in, from what the game's cap has left.
    config = luna_config(tmp_path)
    model = config.models["luna6"]
    hold = reservation_usd(model, config.budgets)
    first = usage_cost(model, {"usage": USAGE}, hold)
    config.budgets = paid(config.budgets, episode=hold + first - short)
    replies = [completed(), completed(output=[ABORT])]
    generations = []

    def receive(request):
        if request.url.path == COUNT_PATH:
            return httpx.Response(200, json={"input_tokens": USAGE["input_tokens"]})
        generations.append(request)
        return sse(replies[len(generations) - 1])

    policy = DirectProvider(model, config.budgets,
                            httpx.Client(transport=httpx.MockTransport(receive)))
    monkeypatch.setenv(policy.key_name, "mock-only")
    summary = Runner(store, config, FakeGame(), policy, episode_spending(store, config)).run()
    assert len(generations) == dispatched
    assert summary["reason"] == reason, summary


def test_amounts_round_up_to_the_next_micro_dollar():
    assert micro_usd([(1, 0.125)]) == 1
    assert micro_usd([(3, 0.10), (1, 0.01)]) == 1
    assert micro_usd([(10, 0.10)]) == 1
    assert micro_usd([(11, 0.10)]) == 2
    assert micro_usd([]) == 0

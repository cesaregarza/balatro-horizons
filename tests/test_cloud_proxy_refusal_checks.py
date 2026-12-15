"""Which check refused a request, in the proxy's private record: every refusal names one
from a closed set, a failed token count names its cause and its route, and a provider
status behind it is kept as a number. Nothing from a request or a response enters the
record, and the worker sees the same refusal as before."""

import ast
import inspect

import httpx
import pytest
from model_support import TEN, TEN_LIMITS, UNIT, World, allow_unix_sockets, code_of, harness_body
from pydantic import ValidationError

from balatro_horizons.cloud import claude_checks, model_checks, model_proxy
from balatro_horizons.cloud.controller import with_kept_refusals
from balatro_horizons.cloud.ledger import ModelSpend
from balatro_horizons.cloud.model_checks import UNSUPPORTED
from balatro_horizons.cloud.model_spend import Spend, totals
from balatro_horizons.harness.transport.openai import OpenAIResponsesRuntime

COUNT_PATH = "/v1/responses/input_tokens"
UNAVAILABLE = (503, {"code": "MODEL_COUNT_UNAVAILABLE"})


@pytest.fixture(autouse=True)
def unix_sockets(monkeypatch):
    allow_unix_sockets(monkeypatch)


@pytest.fixture
def ten(tmp_path):
    return World(tmp_path, TEN, TEN_LIMITS, 10 * UNIT)


def worker_count(world):
    return world.post(OpenAIResponsesRuntime.count_payload(harness_body(TEN, TEN_LIMITS)),
                      path=COUNT_PATH)


def reserved(world):
    return world.post(harness_body(TEN, TEN_LIMITS))


TRANSPORT = httpx.ConnectError("refused")
OVERSIZE = httpx.Response(200, json={"input_tokens": 1, "pad": "x" * 70_000})
# A failed count on each route it can happen on: the worker's own count call passes any
# answer back as it came, so a status or a malformed answer is refused only when the proxy
# counts a paid request to reserve it.
CELLS = {
    "transport-worker": (worker_count, TRANSPORT, "count_transport.worker", {}),
    "oversize-worker": (worker_count, OVERSIZE, "count_oversize.worker", {}),
    "transport-reservation": (reserved, TRANSPORT, "count_transport.reservation", {}),
    "oversize-reservation": (reserved, OVERSIZE, "count_oversize.reservation", {}),
    "status-reservation": (reserved, httpx.Response(529, json={"error": {"code": "overloaded"}}),
                           "count_status.reservation", {529: 1}),
    "answer-reservation": (reserved, httpx.Response(200, json={"input_tokens": -1}),
                           "count_answer.reservation", {}),
}


@pytest.mark.parametrize("send, answer, check, statuses", CELLS.values(), ids=CELLS)
def test_a_failed_count_names_its_cause_and_route_and_the_worker_sees_the_same_code(
        ten, send, answer, check, statuses):
    ten.provider.counts = [answer]
    assert code_of(send(ten)) == UNAVAILABLE
    spend = ten.spend()
    assert spend.refusals == {"MODEL_COUNT_UNAVAILABLE": 1}
    assert spend.refusal_checks == {check: 1}
    assert spend.count_statuses == statuses
    assert ten.provider.paid() == [] and spend.attempts == {}
    assert totals(spend).count_statuses == statuses


def test_a_record_holds_only_closed_names_and_a_status_number(ten):
    secret = "zz-provider-text-zz"
    ten.provider.counts = [httpx.Response(503, json={"error": {"message": secret}},
                                          headers={"x-request-id": secret})]
    reserved(ten)
    text = ten.path.read_text()
    assert secret not in text and "x-request-id" not in text
    assert ten.spend().count_statuses == {503: 1}


def test_a_worker_count_answered_with_an_error_status_goes_back_as_it_came(ten):
    ten.provider.counts = [httpx.Response(500, json={"error": {"code": "server_error"}})]
    answer = worker_count(ten)
    assert code_of(answer) == (500, {"error": {"code": "server_error"}})
    spend = ten.spend()
    assert spend.refusals == {} and spend.refusal_checks == {} and spend.count_statuses == {}


@pytest.mark.parametrize("status", [99, 600])
def test_a_count_status_is_an_http_status(status):
    spend = dict(cap_usd=1, measured_usd=0, exposure_usd=0, open_usd=0, paid_calls=0,
                 count_calls=1)
    with pytest.raises(ValidationError):
        ModelSpend(**spend, count_statuses={status: 1})
    with pytest.raises(ValidationError):
        Spend(run_id="r", model="m", cap_micro_usd=1, count_statuses={status: 1})


def test_sealing_keeps_each_count_status_the_proxys_own_snapshot_held():
    spend = dict(cap_usd=1, measured_usd=0, exposure_usd=0, open_usd=0, paid_calls=0,
                 count_calls=3)
    kept = ModelSpend(**spend, count_statuses={529: 2})
    found = ModelSpend(**spend, count_statuses={529: 1, 500: 1})
    assert with_kept_refusals(found, kept).count_statuses == {529: 2, 500: 1}


# As the release before count statuses writes them: an empty field never appears, so every
# record already written, and every receipt that hashes one, stays byte for byte the same.
SPEND_FILE = ('{"run_id":"r","model":"m","cap_micro_usd":10,"attempts":{},'
              '"upstream_calls":{"paid":0,"count":1},"refusals":{"MODEL_COUNT_UNAVAILABLE":1},'
              '"reservation_exceeded":false,"reasoning_digests":[],"final":false}')
GAME_SPEND = ('{"cap_usd":1.0,"measured_usd":0.1,"exposure_usd":0.0,"open_usd":0.0,'
              '"paid_calls":2,"count_calls":1,"refusals":{"MODEL_COUNT_UNAVAILABLE":1},'
              '"reservation_exceeded":false,"final":true}')


def test_records_without_a_count_status_read_back_and_dump_byte_for_byte():
    assert Spend.model_validate_json(SPEND_FILE).model_dump_json() == SPEND_FILE
    assert ModelSpend.model_validate_json(GAME_SPEND).model_dump_json() == GAME_SPEND


SOURCES = (model_proxy, model_checks, claude_checks)
# The closed set: each refusal code, and the name of every check that raises it. A new
# refusal can't ship without a name here.
CHECKS = {
    "MODEL_TOKEN_REFUSED": {"token"},
    "MODEL_PATH_REFUSED": {"path"},
    "MODEL_METHOD_REFUSED": {"method"},
    "MODEL_REQUEST_TOO_LARGE": {"content_length"},
    "MODEL_COUNT_RATE": {"count_rate"},
    "MODEL_ATTEMPT_MISSING": {"attempt_header"},
    "MODEL_INPUT_OVER_LIMIT": {"input_limit", "input_limit_margin"},
    "MODEL_REASONING_REPLAY_UNBOUNDED": {"replay_ceiling", "calls_only_history"},
    "MODEL_REASONING_REPLAY_UNVERIFIED": {"replay_digest", "turn_replay_digest"},
    "MODEL_INPUT_UNBOUNDED": {"count_price"},
    "MODEL_COUNT_UNAVAILABLE": {"count_transport.worker", "count_oversize.worker",
                                "count_transport.reservation", "count_oversize.reservation",
                                "count_status.reservation", "count_answer.reservation"},
    "MODEL_UPSTREAM_UNREACHABLE": {"upstream_connect"},
    "MODEL_UPSTREAM_LOST": {"upstream_lost"},
}


def refusal_calls():
    """Every call that builds a refusal in the proxy and its checks, with its module."""
    for module in SOURCES:
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ("Refused", "unsupported")):
                yield module.__name__, node


def literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def labels(check):
    """The names a check argument can take: a literal, or a cause looked up in the
    route's table of count checks."""
    if literal(check) is not None:
        return {literal(check)}
    assert isinstance(check, ast.Subscript) and literal(check.slice) is not None
    cause = literal(check.slice)
    return {route[cause] for route in model_proxy.COUNT_CHECKS.values() if cause in route}


def test_every_refusal_names_a_check_from_the_closed_set():
    seen, literals = {}, []
    for name, call in refusal_calls():
        where = f"{name}:{call.lineno}"
        if call.func.id == "unsupported":
            # Request-shape checks are fixed names built where they are found.
            assert len(call.args) == 1, where
            continue
        code = literal(call.args[0]) if call.args else None
        check = next((k.value for k in call.keywords if k.arg == "check"), None)
        if code is None:
            # Only the helper that builds the request-shape refusal passes its check through.
            assert name.endswith("model_checks") and isinstance(check, ast.Name), where
            continue
        assert code != UNSUPPORTED and check is not None, where
        names = labels(check)
        assert names and names <= CHECKS.get(code, set()), where
        seen.setdefault(code, set()).update(names)
        literals += [n for n in names if literal(check) is not None]
    assert seen == CHECKS
    # A literal name belongs to one site only, so a record points at exactly one place.
    assert len(literals) == len(set(literals))


@pytest.mark.parametrize("status, kept", [(600, {}), (99, {}), (503, {503: 1})])
def test_a_count_status_outside_http_is_dropped_and_the_record_still_reads(ten, status, kept):
    ten.provider.counts = [httpx.Response(status, json={"error": {"code": "odd"}})]
    assert code_of(reserved(ten)) == UNAVAILABLE
    # The proxy's file is written and reads back through its strict reader, with the refusal
    # and its check.
    assert ten.path.exists()
    spend = ten.spend()
    assert spend.refusals == {"MODEL_COUNT_UNAVAILABLE": 1}
    assert spend.refusal_checks == {"count_status.reservation": 1}
    assert spend.count_statuses == kept

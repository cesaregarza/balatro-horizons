"""The reorder episode's Negative-joker probe and its receipt, offline.

A stub bridge stands in for the game and the bridge. It answers each inspect with the
shared six-joker state, reorders that state on a rearrange, or fails the request as the
game or a bridge would: an engine error reply goes through the harness's own classifier, as
it does live. Only a certify run shows what the game itself does with the move.
"""

import copy
import hashlib
import json
import os
import stat

import pytest
from test_native_reorder import NEGATIVE_POSITION, state_with_six_jokers_one_negative

from balatro_horizons.config import Config
from balatro_horizons.evidence.collect import acceptance, reorder_probe
from balatro_horizons.game.contract import NativeFailure, NativeRejected
from balatro_horizons.game.session import NativeGame
from balatro_horizons.game.transport import raise_rpc_error
from balatro_horizons.storage.journal import digest

# The fixture's jokers by card key, with its Negative Green Joker where the shared state
# puts the Negative one.
KEYS = ["j_dusk", "j_half", "j_supernova", "j_green_joker", "j_order", "j_abstract"]
FRONT = [NEGATIVE_POSITION, 0, 1, 2, 4, 5]
FRONTED = [KEYS[position] for position in FRONT]
TOKEN = "TOKEN_SENTINEL_" + "7" * 32
HANDLER = b"-- the installed rearrange handler\n"
LOCK = {"schema_version": 1, "platform": "linux", "mods_sha256": "0" * 64}
FIRST = ("BLIND_SELECT", True)
PACK = ("SMODS_BOOSTER_OPENED", False)
ACCEPTED = {"status": "accepted"}
# Opaque engine values, plainly synthetic: none may reach the receipt as it is.
OPAQUE = "Zq9 synthetic reply 41"
OPAQUE_CODE = "ZQ_SYNTHETIC_41"
# The pinned dispatcher's internal error carries the Lua error's text, path and all.
INTERNAL = "Mods/synthetic/src/lua/endpoints/rearrange.lua:142: attempt to index a nil value"
# The pinned server's number for each error name; any other name gets the internal one's.
NUMBERS = {"INTERNAL_ERROR": -32000, "BAD_REQUEST": -32001, "INVALID_STATE": -32002,
           "NOT_ALLOWED": -32003}
# A receipt write that fails is named, with no message text.
WRITE_FAILED = "REORDER_PROBE_RECEIPT_WRITE_FAILED"
# The OS error code's prefix with twenty digits, far more than any errno has.
LONG_OS_CODE = "WINDOWS_BRIDGE_OS_ERROR_" + "1234567890" * 2
# Synthetic unknown values inside two expected forms.
LONG_INDEX = "1234567890" * 3
UNKNOWN_STATE = "ZQ_SYNTHETIC_STATE"


class Bridge:
    """The game's side, and the bridge's. An inspect answers with the state. A rearrange gets
    the engine's error reply, or reorders the state, unless the game does not make the move,
    and may then fail in the bridge all the same; an inspect after it may fail too. The
    status call answers from the request ledger, or fails. Like the Linux bridge it adds the
    token, but into the very params it is handed, so only a copy keeps the token out. It
    keeps the error the classifier raised, so a test can ask for that very object."""

    calibration = True

    def __init__(self, raw, *, error=None, failure=None, status=None, applies=True,
                 inspect_failure=None):
        self.raw, self.error, self.failure, self.status = raw, error, failure, status
        self.applies, self.inspect_failure = applies, inspect_failure
        self.calls, self.after_move, self.raised = [], False, None

    def rpc(self, method, params=None, request_id=None):
        self.calls.append((method, request_id))
        if method == "bh_fixture":
            # A stand-in for buying the pack: the case names the state the game moves to.
            self.raw["state"] = params["case"]
        elif method == "rearrange":
            params["_bh_token"] = TOKEN
            if self.error is not None:
                try:
                    raise_rpc_error(self.error)
                except Exception as error:
                    self.raised = error
                    raise
            if self.applies:
                jokers = self.raw["jokers"]
                jokers["cards"] = [jokers["cards"][position] for position in params["jokers"]]
            self.after_move = True
            if self.failure is not None:
                raise self.failure
        elif method == "bh_request_status":
            if isinstance(self.status, Exception):
                raise self.status
            return copy.deepcopy(self.status)
        elif method == "bh_inspect" and self.after_move and self.inspect_failure is not None:
            raise self.inspect_failure
        return copy.deepcopy(self.raw)

    def verify_identity(self, state):
        """Only the real bridges check the process's identity."""


class FailingRename:
    """The probe module's os, whose rename into place fails on one receipt write, counted
    from the write before the request, as a full or failing disk would fail it. Every other
    call goes to the real os."""

    def __init__(self, failing):
        self.failing, self.renames, self.failure = failing, 0, None

    def __getattr__(self, name):
        return getattr(os, name)

    def replace(self, source, target):
        self.renames += 1
        if self.renames == self.failing:
            self.failure = OSError("Zq9 synthetic rename failure")
            raise self.failure
        return os.replace(source, target)


def game_state(phase):
    """The shared six-joker state, settled, with each joker's card key."""
    raw = state_with_six_jokers_one_negative(phase)
    raw["bh"].update(ready=True, busy=False)
    for card, key in zip(raw["jokers"]["cards"], KEYS, strict=True):
        card["key"] = key
    return raw


@pytest.fixture
def episode(tmp_path, monkeypatch):
    """Starts an episode on a stub, with the handler where the installer puts it."""
    monkeypatch.setattr(acceptance, "ROOT", tmp_path)
    monkeypatch.setattr(acceptance, "implementation_fingerprint", lambda: "source")
    handler = tmp_path / "runtime/Mods/balatrobot/src/lua/endpoints/rearrange.lua"
    handler.parent.mkdir(parents=True)
    handler.write_bytes(HANDLER)

    def start(bridge):
        def game(environment, seed):
            native = NativeGame.__new__(NativeGame)
            native._closed = False
            native.environment, native.bridge, native.lock = environment, bridge, LOCK
            native.checkpoint = lambda: {"kind": "native", "environment": LOCK}
            return native

        config = Config()
        config.environment.runtime = str(tmp_path / "runtime")
        return acceptance.Audit(config, "native_reorder_boundaries", game_factory=game)

    return start


def text_in(folder):
    """The folder's one file, the receipt, with no partial file left beside it."""
    (path,) = folder.iterdir()
    return path.read_text()


def receipt_in(folder):
    return json.loads(text_in(folder))


def sent(bridge):
    return [request_id for method, request_id in bridge.calls if method == "rearrange"]


def probe_on(bridge, episode, tmp_path):
    """A probe in a new episode over the bridge, and the folder its receipt goes in."""
    folder = tmp_path / "reports/verification"
    return reorder_probe.ReorderProbe(episode(bridge), folder), folder


def reply_error(message, name):
    """An error reply as the pinned server sends one: the message on top, the name under
    data, and the name's number."""
    return {"code": NUMBERS.get(name, -32000), "message": message, "data": {"name": name}}


def digested(field, value):
    """A value on no list, as the receipt keeps it: its sha256 and its length."""
    return {f"{field}_sha256": hashlib.sha256(value.encode()).hexdigest(),
            f"{field}_length": len(value)}


def unknown(code):
    """The reply to a call that failed without a name, which leaves its outcome unknown."""
    return {"status": "unknown", "code": code, "name": None, "message": None}


def fail_write(monkeypatch, failing):
    renames = FailingRename(failing)
    monkeypatch.setattr(reorder_probe, "os", renames)
    return renames


def outcome(call, *args, **keywords):
    """What the call raised, caught broadly so that a test asserts on the object and its
    type, or None."""
    try:
        call(*args, **keywords)
    except Exception as error:
        return error
    return None


def moved(phase, positions, request_id, **answer):
    """One probe's entry: the game's state before the move, the request, and what came of
    it: the reply, the request's status after an uncertain one, and the order seen after."""
    return {
        "phase": phase, "engine_state": phase, "joker_count": 6,
        "moved_key": "j_green_joker", "moved_edition": "NEGATIVE",
        "request": {"method": "rearrange", "params": {"jokers": positions},
                    "request_id": request_id},
        **answer,
    }


def test_both_moves_are_accepted_into_one_receipt_with_every_field(episode, tmp_path):
    bridge = Bridge(game_state("BLIND_SELECT"))
    audit = episode(bridge)
    folder = tmp_path / "reports/verification"
    probe, checks = reorder_probe.ReorderProbe(audit, folder), []
    probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    audit.fixture("SMODS_BOOSTER_OPENED")
    probe.move_negative_joker("SMODS_BOOSTER_OPENED", checks, front=False)
    first, pack = sent(bridge)
    backed = [*FRONTED[1:], FRONTED[0]]
    assert receipt_in(folder) == {
        "handler_sha256": hashlib.sha256(HANDLER).hexdigest(),
        "environment_hash": digest(LOCK),
        "probes": [
            moved("BLIND_SELECT", FRONT, first, reply=ACCEPTED,
                  observed={"order_before": KEYS, "order_after": FRONTED}),
            moved("SMODS_BOOSTER_OPENED", [1, 2, 3, 4, 5, 0], pack, reply=ACCEPTED,
                  observed={"order_before": FRONTED, "order_after": backed}),
        ],
    }
    assert [card["key"] for card in bridge.raw["jokers"]["cards"]] == backed
    assert checks == ["BLIND_SELECT:negative_joker", "SMODS_BOOSTER_OPENED:negative_joker"]
    assert "bh_request_status" not in [method for method, _ in bridge.calls]


def test_an_accepted_reply_is_on_disk_before_a_failed_inspect_that_escapes_unchanged(
        episode, tmp_path):
    failure = NativeFailure("RPC_TRANSPORT_UNKNOWN")
    bridge = Bridge(game_state("BLIND_SELECT"), inspect_failure=failure)
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    with pytest.raises(NativeFailure) as raised:
        probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    assert raised.value is failure
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [
        moved("BLIND_SELECT", FRONT, request_id, reply=ACCEPTED)]
    assert checks == []


def test_an_uncertain_reply_the_ledger_commits_keeps_the_status_word_alone(episode, tmp_path):
    committed = {"status": "committed", "response": {"state": OPAQUE}, "intent": OPAQUE}
    bridge = Bridge(game_state("BLIND_SELECT"), failure=NativeFailure("RPC_TRANSPORT_UNKNOWN"),
                    status=committed)
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=unknown("RPC_TRANSPORT_UNKNOWN"),
        request_status="committed", observed={"order_before": KEYS, "order_after": FRONTED})]
    assert OPAQUE not in text_in(folder)
    assert checks == ["BLIND_SELECT:negative_joker"]


def test_an_uncertain_reply_the_ledger_rejects_stays_unknown_and_the_rejection_escapes(
        episode, tmp_path):
    rejected = {"status": "rejected", "response": {"message": OPAQUE, "name": "BAD_REQUEST"},
                "intent": OPAQUE}
    bridge = Bridge(game_state("BLIND_SELECT"), failure=NativeFailure("RPC_TRANSPORT_UNKNOWN"),
                    status=rejected, applies=False)
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    with pytest.raises(NativeRejected) as raised:
        probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    assert (raised.value.code, raised.value.name) == ("NATIVE_ACTION_REJECTED", "BAD_REQUEST")
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=unknown("RPC_TRANSPORT_UNKNOWN"),
        request_status="rejected")]
    assert OPAQUE not in text_in(folder)
    assert checks == []


@pytest.mark.parametrize(("word", "kept"), [
    ("pending", {"request_status": "pending"}),
    ("unknown", {"request_status": "unknown"}),
    (OPAQUE, digested("request_status", OPAQUE)),
])
def test_a_status_that_settles_nothing_is_kept_by_its_word_and_the_outcome_stays_unknown(
        episode, tmp_path, word, kept):
    bridge = Bridge(game_state("BLIND_SELECT"), failure=NativeFailure("RPC_TRANSPORT_UNKNOWN"),
                    status={"status": word}, applies=False)
    probe, folder = probe_on(bridge, episode, tmp_path)
    with pytest.raises(NativeFailure) as raised:
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    assert raised.value.code == "ACTION_STATUS_UNKNOWN"
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=unknown("RPC_TRANSPORT_UNKNOWN"), **kept)]
    assert OPAQUE not in text_in(folder)


def test_a_definite_failure_is_kept_as_failed_and_escapes_without_a_status_call(
        episode, tmp_path):
    bridge = Bridge(game_state("BLIND_SELECT"), error=reply_error("BUSY", "INFRASTRUCTURE"))
    probe, folder = probe_on(bridge, episode, tmp_path)
    with pytest.raises(NativeFailure) as raised:
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    assert (raised.value.code, raised.value.name) == ("BUSY", "INFRASTRUCTURE")
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id, reply={
        "status": "failed", "code": "BUSY", "name": "INFRASTRUCTURE", "message": "BUSY"})]
    assert "bh_request_status" not in [method for method, _ in bridge.calls]


def test_any_other_failure_of_the_call_is_unknown_and_keeps_nothing_more(episode, tmp_path):
    failure = OSError(OPAQUE)
    bridge = Bridge(game_state("BLIND_SELECT"), failure=failure, applies=False)
    probe, folder = probe_on(bridge, episode, tmp_path)
    with pytest.raises(OSError) as raised:
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    assert raised.value is failure
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [
        moved("BLIND_SELECT", FRONT, request_id, reply={"status": "unknown"})]
    assert OPAQUE not in text_in(folder)


def test_a_rejection_whose_reply_cannot_be_written_escapes_as_itself_with_a_note(
        episode, tmp_path, monkeypatch):
    bridge = Bridge(game_state("BLIND_SELECT"),
                    error=reply_error("Can only rearrange one type at a time", "BAD_REQUEST"))
    probe, folder = probe_on(bridge, episode, tmp_path)
    renames = fail_write(monkeypatch, 2)
    error = outcome(probe.move_negative_joker, "BLIND_SELECT", [], front=True)
    assert error is bridge.raised and type(error) is NativeRejected
    # The note names the failed write by its error's class alone, with no message text.
    assert getattr(error, "__notes__", None) == [f"{WRITE_FAILED}: OSError"]
    assert renames.failure is not None
    (request_id,) = sent(bridge)
    assert [path.suffix for path in folder.iterdir()] == [".json"]
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id)]


def test_an_accepted_reply_that_cannot_be_written_fails_by_name_before_the_game_settles(
        episode, tmp_path, monkeypatch):
    bridge = Bridge(game_state("BLIND_SELECT"))
    probe, folder = probe_on(bridge, episode, tmp_path)
    renames = fail_write(monkeypatch, 2)
    error = outcome(probe.move_negative_joker, "BLIND_SELECT", [], front=True)
    assert type(error) is AssertionError and error.args == (WRITE_FAILED,)
    assert error.__cause__ is renames.failure
    # The rearrange is the last call: no status call and no settling inspect.
    assert bridge.calls[-1][0] == "rearrange"
    (request_id,) = sent(bridge)
    assert [path.suffix for path in folder.iterdir()] == [".json"]
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id)]


def test_a_request_that_cannot_be_written_first_is_never_sent(episode, tmp_path, monkeypatch):
    bridge = Bridge(game_state("BLIND_SELECT"))
    probe, folder = probe_on(bridge, episode, tmp_path)
    renames = fail_write(monkeypatch, 1)
    error = outcome(probe.move_negative_joker, "BLIND_SELECT", [], front=True)
    assert type(error) is AssertionError and error.args == (WRITE_FAILED,)
    assert error.__cause__ is renames.failure
    assert sent(bridge) == [] and list(folder.glob("*")) == []


def test_a_status_word_that_cannot_be_written_fails_by_name(episode, tmp_path, monkeypatch):
    committed = {"status": "committed", "response": {"state": OPAQUE}, "intent": OPAQUE}
    bridge = Bridge(game_state("BLIND_SELECT"), failure=NativeFailure("RPC_TRANSPORT_UNKNOWN"),
                    status=committed)
    probe, folder = probe_on(bridge, episode, tmp_path)
    renames = fail_write(monkeypatch, 3)
    error = outcome(probe.move_negative_joker, "BLIND_SELECT", [], front=True)
    assert type(error) is AssertionError and error.args == (WRITE_FAILED,)
    assert error.__cause__ is renames.failure
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=unknown("RPC_TRANSPORT_UNKNOWN"))]


def test_an_observation_that_cannot_be_written_fails_by_name(episode, tmp_path, monkeypatch):
    bridge = Bridge(game_state("BLIND_SELECT"))
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    renames = fail_write(monkeypatch, 3)
    error = outcome(probe.move_negative_joker, "BLIND_SELECT", checks, front=True)
    assert type(error) is AssertionError and error.args == (WRITE_FAILED,)
    assert error.__cause__ is renames.failure
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [
        moved("BLIND_SELECT", FRONT, request_id, reply=ACCEPTED)]
    assert checks == []


def test_a_reply_that_cannot_be_written_rides_on_the_next_write_that_can(
        episode, tmp_path, monkeypatch):
    committed = {"status": "committed", "response": {"state": OPAQUE}, "intent": OPAQUE}
    bridge = Bridge(game_state("BLIND_SELECT"), failure=NativeFailure("RPC_TRANSPORT_UNKNOWN"),
                    status=committed)
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    fail_write(monkeypatch, 2)
    assert outcome(probe.move_negative_joker, "BLIND_SELECT", checks, front=True) is None
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=unknown("RPC_TRANSPORT_UNKNOWN"),
        request_status="committed", observed={"order_before": KEYS, "order_after": FRONTED})]
    assert checks == ["BLIND_SELECT:negative_joker"]


@pytest.mark.parametrize(("message", "name", "code"), [
    ("Must provide exactly one of: hand, jokers, or consumables", "BAD_REQUEST",
     "NATIVE_ACTION_REJECTED"),
    ("Can only rearrange one type at a time", "BAD_REQUEST", "NATIVE_ACTION_REJECTED"),
    ("No jokers available to rearrange", "NOT_ALLOWED", "NATIVE_ACTION_REJECTED"),
    ("Arguments must be a table", "BAD_REQUEST", "NATIVE_ACTION_REJECTED"),
    ("Field 'jokers' must be an array", "BAD_REQUEST", "NATIVE_ACTION_REJECTED"),
    ("Validation failed", "BAD_REQUEST", "NATIVE_ACTION_REJECTED"),
    ("Unknown method: rearrange", "BAD_REQUEST", "NATIVE_ACTION_REJECTED"),
    # The project's dispatcher sends its code as the message.
    ("NOT_READY", "INFRASTRUCTURE", "NOT_READY"),
])
def test_an_engine_error_with_a_fixed_message_or_a_kept_code_is_kept_as_it_is(
        episode, tmp_path, message, name, code):
    bridge = Bridge(game_state("BLIND_SELECT"), error=reply_error(message, name))
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    with pytest.raises((NativeRejected, NativeFailure)) as raised:
        probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    assert (raised.value.code, raised.value.name) == (code, name)
    status = "rejected" if isinstance(raised.value, NativeRejected) else "failed"
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id, reply={
        "status": status, "code": code, "name": name, "message": message})]
    assert checks == []


@pytest.mark.parametrize(("message", "name"), [
    ("Must provide exactly 5 indices for jokers", "BAD_REQUEST"),
    ("Index out of range for jokers: 6", "BAD_REQUEST"),
    ("Duplicate index in jokers: 2", "BAD_REQUEST"),
    ("Method 'rearrange' requires one of these states: "
     "BLIND_SELECT, SHOP, SMODS_BOOSTER_OPENED", "INVALID_STATE"),
    ("Field 'jokers' array item at index 2 must be of type integer", "BAD_REQUEST"),
])
def test_an_engine_rejection_with_a_value_filled_in_is_kept_only_as_its_digest(
        episode, tmp_path, message, name):
    bridge = Bridge(game_state("BLIND_SELECT"), error=reply_error(message, name))
    probe, folder = probe_on(bridge, episode, tmp_path)
    with pytest.raises(NativeRejected):
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id, reply={
        "status": "rejected", "code": "NATIVE_ACTION_REJECTED", "name": name,
        **digested("message", message)})]


@pytest.mark.parametrize(("code", "kept"), [
    ("LINUX_RUNTIME_TOKEN_UNAVAILABLE", True),
    ("WINDOWS_BRIDGE_OS_ERROR_5", True),
    ("WINDOWS_BRIDGE_OS_ERROR_None", True),
    ("WINDOWS_SESSION_EXPIRED", True),
    # A near miss: the errno form matches only whole.
    ("WINDOWS_BRIDGE_OS_ERROR_5X", False),
    # Six digits, more than any errno has.
    ("WINDOWS_BRIDGE_OS_ERROR_123456", False),
])
def test_a_bridge_code_is_kept_whole_and_the_failed_status_call_escapes(
        episode, tmp_path, code, kept):
    # The status call fails the same way, as it does when the bridge cannot send at all.
    status_failure = NativeFailure(code)
    bridge = Bridge(game_state("BLIND_SELECT"), failure=NativeFailure(code),
                    status=status_failure, applies=False)
    probe, folder = probe_on(bridge, episode, tmp_path)
    with pytest.raises(NativeFailure) as raised:
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    assert raised.value is status_failure
    (request_id,) = sent(bridge)
    fields = {"code": code} if kept else digested("code", code)
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id, reply={
        "status": "unknown", **fields, "name": None, "message": None})]


@pytest.mark.parametrize(("message", "name", "reply"), [
    # A short message with no separator, which the old rule kept as it was.
    (OPAQUE, "BAD_REQUEST", {"status": "rejected", "code": "NATIVE_ACTION_REJECTED",
                             "name": "BAD_REQUEST", **digested("message", OPAQUE)}),
    # A bare capital word, which the classifier also takes as the code.
    (OPAQUE_CODE, "INTERNAL_ERROR", {"status": "failed", **digested("code", OPAQUE_CODE),
                                     "name": "INTERNAL_ERROR",
                                     **digested("message", OPAQUE_CODE)}),
    # A name on no list, with a fixed message.
    ("No jokers available to rearrange", OPAQUE_CODE, {
        "status": "failed", "code": "RPC_ENDPOINT_FAILURE", **digested("name", OPAQUE_CODE),
        "message": "No jokers available to rearrange"}),
    (INTERNAL, "INTERNAL_ERROR", {"status": "failed", "code": "RPC_ENDPOINT_FAILURE",
                                  "name": "INTERNAL_ERROR", **digested("message", INTERNAL)}),
    # The OS error code's prefix with too many digits, which the classifier takes as the code.
    (LONG_OS_CODE, "INTERNAL_ERROR", {"status": "failed", **digested("code", LONG_OS_CODE),
                                      "name": "INTERNAL_ERROR",
                                      **digested("message", LONG_OS_CODE)}),
])
def test_an_engine_value_on_no_list_is_kept_only_as_its_digest(
        episode, tmp_path, message, name, reply):
    bridge = Bridge(game_state("BLIND_SELECT"), error=reply_error(message, name))
    probe, folder = probe_on(bridge, episode, tmp_path)
    with pytest.raises((NativeRejected, NativeFailure)):
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [
        moved("BLIND_SELECT", FRONT, request_id, reply=reply)]
    text = text_in(folder)
    assert all(value not in text for value in (OPAQUE, OPAQUE_CODE, INTERNAL, LONG_OS_CODE))


def test_a_joker_key_outside_the_fixture_is_kept_only_as_its_digest(episode, tmp_path):
    stranger, raw = "j_zq9_synthetic", game_state("BLIND_SELECT")
    raw["jokers"]["cards"][0]["key"] = stranger
    bridge = Bridge(raw)
    (probe, folder), checks = probe_on(bridge, episode, tmp_path), []
    probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    before = [digested("key", stranger), *KEYS[1:]]
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=ACCEPTED,
        observed={"order_before": before,
                  "order_after": [before[position] for position in FRONT]})]
    assert "zq9" not in text_in(folder)
    assert checks == ["BLIND_SELECT:negative_joker"]


WINDOWS_TEXT = "Z:\\runtime\\Mods\\synthetic\\rearrange.lua:142: attempt to index a nil value"


@pytest.mark.parametrize(("error", "hidden"), [
    (None, None),
    (reply_error(INTERNAL, "INTERNAL_ERROR"), INTERNAL),
    (reply_error(WINDOWS_TEXT, "INTERNAL_ERROR"), WINDOWS_TEXT),
    # A synthetic unknown value inside an expected form.
    (reply_error(f"Index out of range for jokers: {LONG_INDEX}", "BAD_REQUEST"), LONG_INDEX),
    (reply_error(f"Method 'rearrange' requires one of these states: {UNKNOWN_STATE}",
                 "INVALID_STATE"), UNKNOWN_STATE),
])
def test_the_receipt_is_owner_only_and_holds_no_token_path_or_unknown_value(
        episode, tmp_path, error, hidden):
    bridge = Bridge(game_state("BLIND_SELECT"), error=error)
    probe, folder = probe_on(bridge, episode, tmp_path)
    if error is None:
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    else:
        with pytest.raises((NativeRejected, NativeFailure)):
            probe.move_negative_joker("BLIND_SELECT", [], front=True)
    (path,) = folder.iterdir()
    text = path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "_bh_token" not in text and TOKEN not in text
    # No path of any kind: the handler is a digest, and so is a message on no list.
    assert "/" not in text and "\\" not in text
    assert hidden is None or hidden not in text


def five_jokers(raw):
    raw["jokers"]["cards"].pop()


def another_joker(raw):
    raw["jokers"]["cards"][NEGATIVE_POSITION]["key"] = "j_joker"


def another_edition(raw):
    raw["jokers"]["cards"][NEGATIVE_POSITION]["modifier"] = {"edition": "POLYCHROME"}


def as_shared(raw):
    """The shared state, unchanged."""


@pytest.mark.parametrize(("phase", "move", "change", "code"), [
    ("BLIND_SELECT", FIRST, five_jokers, "REORDER_PROBE_JOKER_COUNT_MISMATCH"),
    ("BLIND_SELECT", FIRST, another_joker, "REORDER_PROBE_JOKER_MISMATCH"),
    ("BLIND_SELECT", FIRST, another_edition, "REORDER_PROBE_EDITION_MISMATCH"),
    # The pack probe needs the pack open: neither the shop nor an older per-pack state.
    ("SHOP", PACK, as_shared, "REORDER_PROBE_ENGINE_STATE_MISMATCH"),
    ("BUFFOON_PACK", PACK, as_shared, "REORDER_PROBE_ENGINE_STATE_MISMATCH"),
])
def test_a_failed_check_of_the_game_state_stops_the_move_before_its_request(
        episode, tmp_path, phase, move, change, code):
    raw = game_state(phase)
    change(raw)
    bridge = Bridge(raw)
    folder = tmp_path / "reports/verification"
    engine_state, front = move
    probe = reorder_probe.ReorderProbe(episode(bridge), folder)
    with pytest.raises(AssertionError, match=f"^{code}$"):
        probe.move_negative_joker(engine_state, [], front=front)
    assert sent(bridge) == [] and list(folder.glob("*")) == []


@pytest.mark.parametrize("handler", [None, b""])
def test_a_missing_or_empty_handler_is_refused_by_name_before_any_move(
        episode, tmp_path, handler):
    bridge = Bridge(game_state("BLIND_SELECT"))
    audit = episode(bridge)
    installed = tmp_path / "runtime/Mods/balatrobot/src/lua/endpoints/rearrange.lua"
    if handler is None:
        installed.unlink()
    else:
        installed.write_bytes(handler)
    with pytest.raises(AssertionError, match="^REORDER_PROBE_HANDLER_MISSING$"):
        reorder_probe.ReorderProbe(audit, tmp_path / "reports/verification")
    assert sent(bridge) == []


def test_a_move_the_game_accepts_but_does_not_make_fails_once_recorded(episode, tmp_path):
    folder, checks = tmp_path / "reports/verification", []
    bridge = Bridge(game_state("BLIND_SELECT"), applies=False)
    probe = reorder_probe.ReorderProbe(episode(bridge), folder)
    with pytest.raises(AssertionError, match="^REORDER_PROBE_ORDER_NOT_APPLIED$"):
        probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved(
        "BLIND_SELECT", FRONT, request_id, reply=ACCEPTED,
        observed={"order_before": KEYS, "order_after": KEYS})]
    assert checks == []

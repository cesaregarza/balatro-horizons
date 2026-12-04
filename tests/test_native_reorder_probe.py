"""The reorder episode's Negative-joker probe and its receipt, offline.

A stub bridge stands in for the game. It answers each inspect with the shared six-joker
state, reorders that state on a rearrange, or rejects the request as the pinned handler
does. Only a certify run shows what the game itself does with the move.
"""

import copy
import hashlib
import json
import stat

import pytest
from test_native_reorder import NEGATIVE_POSITION, state_with_six_jokers_one_negative

from balatro_horizons.config import Config
from balatro_horizons.evidence.collect import acceptance, reorder_probe
from balatro_horizons.game.contract import NativeRejected
from balatro_horizons.game.session import NativeGame
from balatro_horizons.game.transport import raise_rpc_error
from balatro_horizons.storage.journal import digest

# The fixture's jokers by card key, with its Negative Green Joker where the shared state
# puts the Negative one.
KEYS = ["j_dusk", "j_half", "j_supernova", "j_green_joker", "j_order", "j_abstract"]
FRONT = [NEGATIVE_POSITION, 0, 1, 2, 4, 5]
TOKEN = "TOKEN_SENTINEL_" + "7" * 32
HANDLER = b"-- the installed rearrange handler\n"
LOCK = {"schema_version": 1, "platform": "linux", "mods_sha256": "0" * 64}
REJECTION = "Must provide exactly 5 indices for jokers"
FIRST = ("BLIND_SELECT", True)
PACK = ("SMODS_BOOSTER_OPENED", False)


class Bridge:
    """The game's side. An inspect answers with its state, and a rearrange reorders it or
    is rejected as the pinned handler rejects one. Like the Linux bridge it adds the token,
    but into the very params it is handed, so only a copy keeps the token out."""

    calibration = True

    def __init__(self, raw, rejection=None, *, applies=True):
        self.raw, self.rejection, self.applies, self.calls = raw, rejection, applies, []

    def rpc(self, method, params=None, request_id=None):
        self.calls.append((method, request_id))
        if method == "bh_fixture":
            # A stand-in for buying the pack: the case names the state the game moves to.
            self.raw["state"] = params["case"]
        elif method == "rearrange":
            params["_bh_token"] = TOKEN
            if self.rejection is not None:
                raise_rpc_error({"data": {"name": "BAD_REQUEST", "message": self.rejection}})
            if self.applies:
                jokers = self.raw["jokers"]
                jokers["cards"] = [jokers["cards"][position] for position in params["jokers"]]
        return copy.deepcopy(self.raw)

    def verify_identity(self, state):
        """Only the real bridges check the process's identity."""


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


def receipt_in(folder):
    """The folder's one file, the receipt, with no partial file left beside it."""
    (path,) = folder.iterdir()
    return json.loads(path.read_text())


def sent(bridge):
    return [request_id for method, request_id in bridge.calls if method == "rearrange"]


def moved(phase, positions, request_id, result):
    """One probe's entry: the game's state before the move, the request and the answer."""
    return {
        "phase": phase, "engine_state": phase, "joker_count": 6,
        "moved_key": "j_green_joker", "moved_edition": "NEGATIVE",
        "request": {"method": "rearrange", "params": {"jokers": positions},
                    "request_id": request_id},
        "result": result,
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
    fronted = [KEYS[position] for position in FRONT]
    backed = [*fronted[1:], fronted[0]]
    assert receipt_in(folder) == {
        "handler_sha256": hashlib.sha256(HANDLER).hexdigest(),
        "environment_hash": digest(LOCK),
        "probes": [
            moved("BLIND_SELECT", FRONT, first,
                  {"status": "accepted", "order_before": KEYS, "order_after": fronted}),
            moved("SMODS_BOOSTER_OPENED", [1, 2, 3, 4, 5, 0], pack,
                  {"status": "accepted", "order_before": fronted, "order_after": backed}),
        ],
    }
    assert [card["key"] for card in bridge.raw["jokers"]["cards"]] == backed
    assert checks == ["BLIND_SELECT:negative_joker", "SMODS_BOOSTER_OPENED:negative_joker"]


def test_a_rejected_move_is_on_disk_with_the_engine_answer_and_still_escapes(
        episode, tmp_path):
    bridge = Bridge(game_state("BLIND_SELECT"), REJECTION)
    folder, checks = tmp_path / "reports/verification", []
    probe = reorder_probe.ReorderProbe(episode(bridge), folder)
    with pytest.raises(NativeRejected) as raised:
        probe.move_negative_joker("BLIND_SELECT", checks, front=True)
    assert (raised.value.code, raised.value.name) == ("NATIVE_ACTION_REJECTED", "BAD_REQUEST")
    (request_id,) = sent(bridge)
    assert receipt_in(folder)["probes"] == [moved("BLIND_SELECT", FRONT, request_id, {
        "status": "rejected", "code": "NATIVE_ACTION_REJECTED", "name": "BAD_REQUEST",
        "message": REJECTION})]
    assert checks == []


@pytest.mark.parametrize(("message", "kept"), [
    ("Duplicate index in jokers: 3", True),
    ("x" * 199, True),
    ("x" * 200, False),
    ("Error in src/lua/endpoints/rearrange.lua", False),
    ("Error in Z:\\runtime\\Mods", False),
])
def test_the_engine_message_is_kept_only_when_short_and_free_of_path_separators(
        episode, tmp_path, message, kept):
    folder = tmp_path / "reports/verification"
    bridge = Bridge(game_state("BLIND_SELECT"), message)
    probe = reorder_probe.ReorderProbe(episode(bridge), folder)
    with pytest.raises(NativeRejected):
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    fields = {"message": message} if kept else {
        "message_sha256": hashlib.sha256(message.encode()).hexdigest(),
        "message_length": len(message)}
    assert receipt_in(folder)["probes"][0]["result"] == {
        "status": "rejected", "code": "NATIVE_ACTION_REJECTED", "name": "BAD_REQUEST",
        **fields}


@pytest.mark.parametrize("rejection", [
    None, "Z:\\runtime\\Mods\\balatrobot/src/lua/endpoints/rearrange.lua:142"])
def test_the_receipt_is_owner_only_and_holds_no_token_or_path(episode, tmp_path, rejection):
    folder = tmp_path / "reports/verification"
    bridge = Bridge(game_state("BLIND_SELECT"), rejection)
    probe = reorder_probe.ReorderProbe(episode(bridge), folder)
    if rejection is None:
        probe.move_negative_joker("BLIND_SELECT", [], front=True)
    else:
        with pytest.raises(NativeRejected):
            probe.move_negative_joker("BLIND_SELECT", [], front=True)
    (path,) = folder.iterdir()
    text = path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "_bh_token" not in text and TOKEN not in text
    # No path of any kind: the handler is a digest, and a message with a separator is hashed.
    assert "/" not in text and "\\" not in text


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
    assert receipt_in(folder)["probes"][0]["result"] == {
        "status": "accepted", "order_before": KEYS, "order_after": KEYS}
    assert checks == []

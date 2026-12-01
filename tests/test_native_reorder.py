"""Offline legality and installer regressions; native certification is separate."""

import hashlib
from pathlib import Path

import pytest
from test_boundary import project

from balatro_horizons.actions.validation import InvalidAction, validate_action
from balatro_horizons.contracts import ActionEnvelope
from balatro_horizons.game import patches
from balatro_horizons.game.session import NativeGame
from balatro_horizons.game.state import normalize
from balatro_horizons.harness.context.build import context
from balatro_horizons.observations.projection import HandleIssuer

ROOT = Path(__file__).resolve().parents[1]


def state(phase):
    return {
        "state": phase,
        "bh": {"blind_on_deck": "Big"},
        "blinds": {"big": {"name": "Big Blind", "score": 450}},
        **{
            area: {"cards": [{"id": i, "label": f"{area}-{i}"} for i in range(2)]}
            for area in ("hand", "jokers", "consumables")
        },
    }


NEGATIVE_POSITION = 3


def state_with_six_jokers_one_negative(phase):
    raw = state(phase)
    joker_ids = (17, 4, 29, 8, 13, 21)
    jokers = [{"id": i, "label": f"jokers-{i}"} for i in joker_ids]
    jokers[NEGATIVE_POSITION]["modifier"] = {"edition": "NEGATIVE"}
    # A Negative joker adds a slot, so the base limit of 5 becomes 6.
    raw["jokers"] = {"cards": jokers, "limit": 6}
    return raw


@pytest.mark.parametrize(
    "phase", ["BLIND_SELECT", "ROUND_EVAL", "SHOP", "SELECTING_HAND", "SMODS_BOOSTER_OPENED"]
)
def test_owned_ordering_is_advertised_validated_and_sent_once(phase):
    raw = state(phase)
    issuer = HandleIssuer(b"r" * 32)
    obs = project(normalize(raw), issuer)
    expected = ["jokers", "consumables"]
    if phase in ("SELECTING_HAND", "SMODS_BOOSTER_OPENED"):
        expected.insert(0, "hand")
    assert obs.action_constraints["reorder"]["areas"] == expected
    harness = context(obs)
    schema = next(tool for tool in harness["tools"] if tool["name"] == "reorder")
    assert schema["parameters"]["properties"]["area"]["enum"] == [
        "hand",
        "jokers",
        "consumables",
    ]
    assert "reorder" in harness["allowed_tools"]
    calls = []

    class Bridge:
        def rpc(self, method, params, request_id):
            calls.append((method, params, request_id))

    game = NativeGame.__new__(NativeGame)
    game._closed = False
    game.raw, game.bridge = raw, Bridge()
    game.wait_ready = lambda: None
    for area in expected:
        action = ActionEnvelope.model_validate(
            {
                "observation_id": 0,
                "action": {
                    "type": "reorder",
                    "area": area,
                    "ordered_ids": [card.id for card in getattr(obs.state, area)][::-1],
                },
            }
        )
        validate_action(action, obs)
        game.apply_public_action(action.action, issuer, request_id=area)
    assert calls == [("rearrange", {area: [1, 0]}, area) for area in expected]


@pytest.mark.parametrize(
    "phase", ["BLIND_SELECT", "ROUND_EVAL", "SHOP", "SELECTING_HAND", "SMODS_BOOSTER_OPENED"]
)
def test_six_jokers_with_a_negative_joker_reorder_only_as_full_permutations(phase):
    raw = state_with_six_jokers_one_negative(phase)
    issuer = HandleIssuer(b"r" * 32)
    obs = project(normalize(raw), issuer)
    assert len(obs.state.jokers) == 6
    assert "edition: NEGATIVE" in obs.state.jokers[NEGATIVE_POSITION].effects
    assert obs.state.resources.joker_capacity == 6
    assert "jokers" in obs.action_constraints["reorder"]["areas"]
    handles = [card.id for card in obs.state.jokers]

    def reorder(ordered_ids):
        action = {"type": "reorder", "area": "jokers", "ordered_ids": ordered_ids}
        return ActionEnvelope.model_validate({"observation_id": 0, "action": action})

    negative_first = [NEGATIVE_POSITION, 0, 1, 2, 4, 5]
    others_swapped = [0, 1, 2, NEGATIVE_POSITION, 5, 4]
    for order in (negative_first, others_swapped):
        assert order != list(range(6))
        validate_action(reorder([handles[i] for i in order]), obs)

    calls = []

    class Bridge:
        def rpc(self, method, params, request_id):
            calls.append((method, params, request_id))

    game = NativeGame.__new__(NativeGame)
    game._closed = False
    game.raw, game.bridge = raw, Bridge()
    game.wait_ready = lambda: None
    sent = reorder([handles[i] for i in negative_first])
    game.apply_public_action(sent.action, issuer, request_id="reorder-six")
    # The request carries each card's position in its area, not its ID.
    assert calls == [("rearrange", {"jokers": negative_first}, "reorder-six")]

    repeated_and_missing = [*handles[:5], handles[0]]
    five_of_six = handles[:5]
    consumable_in_place = [*handles[:5], obs.state.consumables[0].id]
    with pytest.raises(InvalidAction, match="INVALID_PERMUTATION"):
        validate_action(reorder(repeated_and_missing), obs)
    with pytest.raises(InvalidAction, match="INVALID_PERMUTATION"):
        validate_action(reorder(five_of_six), obs)
    with pytest.raises(InvalidAction, match="INVALID_PERMUTATION"):
        validate_action(reorder(consumable_in_place), obs)


@pytest.mark.parametrize("phase", ["BLIND_SELECT", "ROUND_EVAL", "SHOP"])
def test_unavailable_hand_and_empty_areas_are_rejected_before_native_execution(phase):
    raw = state(phase)
    raw["consumables"]["cards"] = []
    obs = project(normalize(raw))
    assert obs.action_constraints["reorder"]["areas"] == ["jokers"]
    for area in ("hand", "consumables"):
        action = ActionEnvelope.model_validate(
            {
                "observation_id": 0,
                "action": {
                    "type": "reorder",
                    "area": area,
                    "ordered_ids": [card.id for card in getattr(obs.state, area)],
                },
            }
        )
        with pytest.raises(InvalidAction, match="REORDER_AREA_NOT_AVAILABLE"):
            validate_action(action, obs)


@pytest.mark.parametrize("phase", ["MENU", "GAME_OVER", "HAND_PLAYED", "TAROT_PACK"])
def test_unsupported_phases_do_not_offer_ordering(phase):
    assert "reorder" not in project(normalize(state(phase))).available_action_types


def test_installer_patches_admission_and_both_owned_completion_predicates():
    upstream = ROOT / "vendor/balatrobot/src/lua/endpoints/rearrange.lua"
    if not upstream.is_file():
        pytest.skip("Pinned BalatroBot checkout is not cached locally")
    original = upstream.read_text()
    assert hashlib.sha256(original.encode()).hexdigest() == patches.REARRANGE_SHA256
    patched = patches.patch_rearrange(original)
    assert patched.count("G.STATES.BLIND_SELECT") == 3
    assert patched.count("G.STATES.ROUND_EVAL") == 3
    assert (
        "if G.STATE ~= G.STATES.SELECTING_HAND and G.STATE ~= G.STATES.SMODS_BOOSTER_OPENED then"
        in patched
    )
    assert upstream.read_text() == original
    for unexpected in (original + "-- upstream drift", patched):
        with pytest.raises(ValueError, match="UNEXPECTED_REARRANGE_SOURCE"):
            patches.patch_rearrange(unexpected)

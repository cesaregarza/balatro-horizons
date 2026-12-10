"""The Soul check's rule, on synthetic raw observations.

The check reads `raw_engine`, and the state decides which areas it must read. The Soul,
by its internal label or its key, stops the game in any of them and outranks an unrelated
malformed entry. An observation with no Soul that can't be fully read stops as unreadable:
a required area missing or not an object, a card list that isn't one, a card with neither
a label nor a key, an empty pack in a pack phase, or a state the check can't trust.
"""

import importlib
import importlib.util

import pytest

SOUL = {"label": "The Soul", "key": "c_soul", "state": [], "modifier": []}
TAROT = {"label": "The Fool", "key": "c_fool", "state": [], "modifier": [], "counters": []}
# A playing card in a Standard pack carries no label, only its key.
PLAYING = {"label": "", "key": "S_A", "value": {"rank": "A", "suit": "Spades"}}
OFFERS = {"SHOP": ("shop", "vouchers", "packs", "consumables"),
          "SMODS_BOOSTER_OPENED": ("pack", "consumables"),
          "BLIND_SELECT": ("consumables",)}


def soul():
    """The check's module; a tree without it fails the test's assertion."""
    assert importlib.util.find_spec("balatro_horizons.harness.soul"), "no Soul check"
    return importlib.import_module("balatro_horizons.harness.soul")


def area(*cards):
    return {"count": len(cards), "limit": 2, "highlighted_limit": 1, "cards": list(cards)}


def raw(state, **areas):
    """An observation in `state` whose required areas each hold an ordinary card, with
    `areas` over them; None removes an area."""
    required = OFFERS.get(state, ("consumables",))
    engine = {"state": state, **{name: area(TAROT) for name in required}}
    engine.update(areas)
    return {"raw_engine": {name: value for name, value in engine.items() if value is not None},
            "visible": {"offers": []}}


def check(observation):
    found = soul().soul_check(observation)
    return None if found is None else found[0]


@pytest.mark.parametrize(("state", "name"), [
    ("SHOP", "shop"), ("SHOP", "vouchers"), ("SHOP", "packs"), ("SHOP", "consumables"),
    ("SMODS_BOOSTER_OPENED", "pack"), ("SMODS_BOOSTER_OPENED", "consumables"),
    ("SPECTRAL_PACK", "pack"), ("BLIND_SELECT", "consumables"), ("GAME_OVER", "consumables"),
    ("NEW_ROUND", "consumables")])
@pytest.mark.parametrize("card", [SOUL, {"label": "The Soul"}, {"key": "c_soul"}],
                         ids=["both", "label-only", "key-only"])
def test_the_soul_in_any_checked_area_stops_the_game(state, name, card):
    observation = raw(state, **{name: area(TAROT, card)})
    if state == "SPECTRAL_PACK":
        observation["raw_engine"]["consumables"] = area()
    code, receipt = soul().soul_check(observation)
    assert code == "SOUL_OFFERED"
    assert (receipt["state"], receipt["area"], receipt["index"]) == (state, name, 1)


@pytest.mark.parametrize("state", ["SHOP", "SMODS_BOOSTER_OPENED", "TAROT_PACK",
                                   "BLIND_SELECT", "SELECTING_HAND", "ROUND_EVAL",
                                   "NEW_ROUND", "GAME_OVER"])
def test_an_observation_without_the_soul_reads_clean(state):
    observation = raw(state)
    if state == "TAROT_PACK":
        observation["raw_engine"].update(pack=area(TAROT), consumables=area())
    assert check(observation) is None


def test_empty_areas_but_the_pack_and_card_shapes_the_encoder_writes_read_clean():
    assert check(raw("SHOP", shop=area(), vouchers=area(), packs=area(),
                     consumables=area())) is None
    assert check(raw("SMODS_BOOSTER_OPENED", pack=area(PLAYING, TAROT))) is None
    # A won game follows its state's row.
    won = raw("SHOP")
    won["raw_engine"]["won"] = True
    assert check(won) is None


def test_only_the_areas_the_state_requires_are_read():
    # The shop's areas are live under a pack opened from the shop, and read on return.
    assert check(raw("SMODS_BOOSTER_OPENED", shop=area(SOUL))) is None
    assert check(raw("SMODS_BOOSTER_OPENED", shop=None)) is None
    # Outside the shop its areas are removed copies, and a pack is absent.
    assert check(raw("BLIND_SELECT", shop="anything")) is None


@pytest.mark.parametrize(("observation", "problem"), [
    ({"visible": {}}, "engine_unreadable"),
    ({"raw_engine": {"state": 7}}, "engine_unreadable"),
    (raw("MENU"), "state_unchecked"),
    (raw("HAND_PLAYED"), "state_unchecked"),
    (raw("DRAW_TO_HAND"), "state_unchecked"),
    (raw("PLAY_TAROT"), "state_unchecked"),
    (raw("SHOP", vouchers=None), "area_missing"),
    (raw("SMODS_BOOSTER_OPENED", pack=None), "area_missing"),
    (raw("BLIND_SELECT", consumables=None), "area_missing"),
    (raw("SHOP", packs=[]), "area_unreadable"),
    (raw("SHOP", packs={"count": 0}), "area_unreadable"),
    (raw("SHOP", packs={"cards": {}}), "area_unreadable"),
    (raw("SMODS_BOOSTER_OPENED", pack=area()), "pack_empty"),
    (raw("SHOP", shop=area("c_soul")), "card_unidentified"),
    (raw("SHOP", shop=area({"label": "", "key": ""})), "card_unidentified"),
    (raw("SHOP", shop=area({"label": None, "key": ["c_soul"]})), "card_unidentified"),
], ids=["no-engine", "state-not-text", "menu", "hand-played", "draw-to-hand", "play-tarot",
        "shop-area-missing", "pack-missing", "consumables-missing", "area-not-object",
        "cards-missing", "cards-not-list", "pack-empty", "card-not-object",
        "card-empty-fields", "card-fields-not-text"])
def test_an_observation_the_check_can_t_fully_read_is_unreadable(observation, problem):
    code, receipt = soul().soul_check(observation)
    assert (code, receipt["problem"]) == ("SOUL_CHECK_UNREADABLE", problem)


@pytest.mark.parametrize("malformed", [
    {"consumables": None}, {"consumables": area({"label": ""})}, {"vouchers": "broken"}])
def test_a_soul_outranks_an_unrelated_malformed_entry(malformed):
    # The malformed entry comes before the Soul in the order the areas are read.
    observation = raw("SHOP", packs=area(TAROT, SOUL), **malformed)
    if "vouchers" in malformed:
        observation["raw_engine"]["consumables"] = area(SOUL)
    assert check(observation) == "SOUL_OFFERED"


def test_the_receipt_holds_no_card_text_beyond_where_and_what_matched():
    code, receipt = soul().soul_check(raw("SHOP", packs=area({"key": "c_soul"})))
    assert receipt == {"state": "SHOP", "area": "packs", "index": 0, "matched": "key"}

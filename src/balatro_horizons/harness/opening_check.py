"""Drive one seeded opening to its first shop and describe it in a private receipt.

The check creates its game through the same service path as ``bh run``, so the run gate and
the frozen-profile check apply unchanged. It uses no episode runtime, store or checkpoint and
writes nothing itself: the receipt is built in memory from named public fields only, never
from a raw dict, and the seed is compared in memory and never stored.
"""

import contextlib
import fcntl
import json
import re
import uuid
from pathlib import Path

import yaml

from balatro_horizons.config import ROOT, Config, load_config
from balatro_horizons.contracts import ActionEnvelope, RemainingBudget
from balatro_horizons.harness.baselines import Baseline
from balatro_horizons.harness.context.freeze import require_known_selection
from balatro_horizons.harness.contract import EnvironmentLockedGame
from balatro_horizons.observations.projection import HandleIssuer, project_public
from balatro_horizons.storage.journal import digest

RECEIPT_KEYS = (
    "schema", "kind", "outcome", "deck", "stake", "game_version", "environment_hash",
    "seed_matches", "ante1_blinds", "first_hand", "actions_before_shop",
    "touched_shop_randomness", "first_shop",
)
OUTCOMES = ("reached_shop", "opening_ended_before_shop")
STEP_CAP = 300
# Actions that consume or reveal shop randomness, or open a pack, before the first shop.
RANDOMNESS_ACTIONS = {
    "skip_blind", "reroll_shop", "reroll_boss", "skip_pack", "choose_pack", "use_consumable",
}
TARGET_FIELDS = ("blind_id", "offer_id", "owned_id", "consumable_id", "card_ids", "target_ids")
CHOICE = re.compile(r"[A-Z][A-Z_]{0,31}")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.~-]{0,31}")
HASH = re.compile(r"[0-9a-f]{64}")
TEXT = re.compile(r"[^\x00-\x1f\x7f]{1,120}")


def read_check_config(path):
    """The config for a check, refused before any game unless it names Gold explicitly."""
    require_gold(yaml.safe_load(Path(path).read_text()))
    return load_config(path)


def require_gold(raw):
    """Refuse a parsed config that doesn't name its deck and stake, or whose stake isn't Gold."""
    environment = raw.get("environment") if isinstance(raw, dict) else None
    if not isinstance(environment, dict) or any(
        environment.get(key) is None for key in ("deck", "stake")
    ):
        raise ValueError("SEED_CHECK_DECK_OR_STAKE_UNSET")
    if environment["stake"] != "GOLD":
        raise ValueError("SEED_CHECK_STAKE_NOT_GOLD")


def check_opening(config: Config, seed: str, *, offline: bool = False) -> dict:
    """Play the heuristic baseline to the first shop and return the (unvalidated) receipt."""
    from balatro_horizons.evidence.certification import profile_only_admission
    from balatro_horizons.service import RunService, require_session

    require_known_selection(config.environment)
    if not offline:
        require_session(config.environment.platform)
    with _worker_lock(offline):
        # create_game reads no service state; it is the one place both run paths build a game.
        with profile_only_admission():
            game = RunService(None, None).create_game(config, seed, offline=offline)
        try:
            return _drive(game, seed)
        finally:
            game.close()


@contextlib.contextmanager
def _worker_lock(offline):
    """The native worker lock `bh run` holds; an offline fake needs none and leaves no file."""
    if offline:
        yield
        return
    with (ROOT / "private/native-worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _drive(game, seed):
    receipt = {
        "schema": 1, "kind": "opening_check", "outcome": None,
        "deck": "UNKNOWN", "stake": "UNKNOWN", "game_version": "unknown",
        "environment_hash": digest(
            game.lock if isinstance(game, EnvironmentLockedGame) else {"kind": "synthetic"}
        ),
        "seed_matches": False, "ante1_blinds": [], "first_hand": [],
        "actions_before_shop": [], "touched_shop_randomness": False, "first_shop": None,
    }
    issuer, baseline = HandleIssuer(), Baseline("heuristic")
    for step in range(STEP_CAP + 1):
        game.wait_ready()
        raw = game.observe_private()
        obs = project_public(
            raw, episode_id="opening-check", observation_id=step, issuer=issuer, memory="",
            remaining_budget=RemainingBudget(game_actions=STEP_CAP, provider_calls=0),
        )
        if step == 0:
            _record_identity(receipt, raw, seed)
        _record_boundary(receipt, obs)
        if obs.phase == "SHOP" or obs.phase == "GAME_OVER" or game.terminal_status():
            receipt["outcome"] = "reached_shop" if obs.phase == "SHOP" else OUTCOMES[1]
            return receipt
        if step == STEP_CAP:
            break
        _act(game, baseline, obs, issuer, receipt)
    raise ValueError("SEED_CHECK_NO_SHOP")


def _record_identity(receipt, raw, seed):
    """What the game itself reports, never what was asked of it: the deck and stake the
    configuration collector also reads, the version, and whether the engine's own random
    state holds the requested seed. Only the comparison is kept."""
    engine = raw.get("raw_engine") or {}
    bh = engine.get("bh") or {}
    for key in ("deck", "stake"):
        value = engine.get(key)
        receipt[key] = value if isinstance(value, str) and CHOICE.fullmatch(value) else "UNKNOWN"
    rng = bh.get("rng")
    reported = rng.get("seed") if isinstance(rng, dict) else None
    receipt["seed_matches"] = isinstance(reported, str) and reported == seed
    receipt["game_version"] = str(bh.get("game_version") or "unknown")


def _record_boundary(receipt, obs):
    """Record each field once, at the first observation of the phase that shows it."""
    state = obs.state
    if obs.phase == "BLIND_SELECT" and not receipt["ante1_blinds"]:
        receipt["ante1_blinds"] = [
            {"kind": blind.kind, "label": blind.label,
             "skip_tag": blind.skip_reward.label if blind.skip_reward else None}
            for blind in state.revealed_blinds
        ]
    if obs.phase == "SELECTING_HAND" and not receipt["first_hand"]:
        receipt["first_hand"] = [card.label for card in state.hand]
    if obs.phase == "SHOP" and receipt["first_shop"] is None:
        receipt["first_shop"] = {
            field: [offer.label for offer in state.offers if offer.kind == kind]
            for field, kind in (("jokers", "joker"), ("vouchers", "voucher"), ("packs", "pack"))
        }


def _act(game, baseline, obs, issuer, receipt):
    choice = baseline.decide({"observation": obs.model_dump(mode="json")}, [])
    if choice["kind"] != "action":
        raise ValueError("SEED_CHECK_NO_SHOP")
    action = ActionEnvelope.model_validate(choice["envelope"]).action
    receipt["actions_before_shop"].append(_describe(action, obs))
    if action.type in RANDOMNESS_ACTIONS:
        receipt["touched_shop_randomness"] = True
    game.apply_public_action(action, issuer, uuid.uuid4().hex)


def _describe(action, obs):
    """The action's type and the public labels of what it targets; handles carry no meaning."""
    state = obs.state
    labels = {
        item.id: item.label
        for area in (state.hand, state.jokers, state.consumables, state.offers,
                     state.revealed_blinds)
        for item in area
    }
    targets = []
    for field in TARGET_FIELDS:
        value = getattr(action, field, None) or []
        targets += [value] if isinstance(value, str) else value
    return action.type + "".join(":" + labels.get(handle, "?") for handle in targets)


def validate_receipt(data, *, seed=None):
    """Return the receipt if it has exactly the allowlisted keys and bounded values.

    A receipt that contains the seed anywhere is refused, as the controller checks it again.
    """
    if not _valid(data) or (seed and seed in json.dumps(data)):
        raise ValueError("RECEIPT_REFUSED")
    return data


def _valid(data):
    if not isinstance(data, dict) or set(data) != set(RECEIPT_KEYS):
        return False
    shop = data["first_shop"]
    return (
        type(data["schema"]) is int and data["schema"] == 1
        and data["kind"] == "opening_check"
        and data["outcome"] in OUTCOMES
        and _match(CHOICE, data["deck"]) and _match(CHOICE, data["stake"])
        and _match(VERSION, data["game_version"]) and _match(HASH, data["environment_hash"])
        and isinstance(data["seed_matches"], bool)
        and isinstance(data["touched_shop_randomness"], bool)
        and isinstance(data["ante1_blinds"], list) and len(data["ante1_blinds"]) <= 3
        and all(_valid_blind(blind) for blind in data["ante1_blinds"])
        and _texts(data["first_hand"], 20) and _texts(data["actions_before_shop"], STEP_CAP)
        and (shop is None) == (data["outcome"] != "reached_shop")
        and (shop is None or _valid_shop(shop))
    )


def _match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _texts(value, limit):
    return isinstance(value, list) and len(value) <= limit and all(_match(TEXT, v) for v in value)


def _valid_blind(blind):
    return (
        isinstance(blind, dict) and set(blind) == {"kind", "label", "skip_tag"}
        and _match(CHOICE, blind["kind"]) and _match(TEXT, blind["label"])
        and (blind["skip_tag"] is None or _match(TEXT, blind["skip_tag"]))
    )


def _valid_shop(shop):
    return (
        isinstance(shop, dict) and set(shop) == {"jokers", "vouchers", "packs"}
        and all(_texts(items, 10) for items in shop.values())
    )

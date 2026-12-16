"""A study game's stop when The Soul is offered, or when its observation can't be read.

The check reads the engine's own observation, `raw["raw_engine"]`, never the public view,
which turns a missing label into the card's set and a missing area into an empty list. The
game's state decides which areas must be read: the shop's three and the consumables in the
shop, the pack and the consumables in a pack phase, the consumables in the run's other
settled states, and nothing it can trust in any other state. A required area is readable
only as an object whose `cards` is an array, and a card only when its label or key is a
non-empty string. The Soul is the card whose label is the game's internal name "The Soul"
or whose key is "c_soul"; either alone stops the game.

The whole observation is read before it is judged, so a Soul in any area outranks an
unrelated malformed entry, and an observation with no Soul that can't be fully read is
never "no Soul". An empty pack in a pack phase can't be read either: a settled pack has
cards until it closes, so an empty one is the window before it fills or a bad read. Both
stops end the game with their own outcome, never retried, before any decision is made on
the observation or the game is scored.

A study game, one `bh run` checks under a run ID the controller launched, leaves two
private records. Its policy is written before its first observation, so a restore can tell
it from an unchecked game; a game whose policy record isn't durable ends there, unplayed.
Its coverage attestation is written only once the check has read
every observation clean and the game ended in a valid result (WIN, GAME_LOSS or an agent's
failure, abort or budget): each observation is read through the check before the runner acts
on it or asks for the terminal, and the summary holds its digest once the write completed.
Homecoming alone turns an attestation into the public marker, after comparing it with the
launched record and finding that digest. Without a run ID the game is
still checked and stopped, but never attested, so it can never count as covered.
"""

from balatro_horizons.game.state.legal import PACK_PHASES

CHECK = "soul-check-v1"
# The policy `bh run --soul-check` enforces.
POLICY = "no-soul-v1"
SOUL_LABEL = "The Soul"
SOUL_KEY = "c_soul"
SOUL_OFFERED = "SOUL_OFFERED"
SOUL_CHECK_UNREADABLE = "SOUL_CHECK_UNREADABLE"
# Either stop's reason when its receipt isn't durable: a failed write leaves no evidence a
# replacement could trust, so only SOUL_OFFERED vouches for the receipt.
SOUL_RECEIPT_UNWRITTEN = "SOUL_RECEIPT_UNWRITTEN"
# A fresh checked game whose policy record isn't durable ends before its first observation,
# as an infrastructure failure: a restore could otherwise resume it unchecked.
SOUL_POLICY_UNWRITTEN = "SOUL_POLICY_UNWRITTEN"
# Each stop's outcome; neither is a game result, and neither is an infrastructure failure,
# which a batch retries.
OUTCOMES = {SOUL_OFFERED: "SOUL_STOP", SOUL_CHECK_UNREADABLE: "SOUL_CHECK_UNREADABLE"}
# A checked fresh game's private records: its policy, and its attestation.
STUDY_RECORD = "soul-policy.json"
ATTESTATION = "soul-coverage.json"
ATTESTATION_SCHEMA = "soul-coverage-v1"
SHOP_AREAS = ("shop", "vouchers", "packs", "consumables")
PACK_AREAS = ("pack", "consumables")
# The settled states with no offer on screen. HAND_PLAYED, DRAW_TO_HAND and PLAY_TAROT are
# left out: nothing shows a settled observation can land in them, so they read unreadable.
QUIET_STATES = frozenset({"BLIND_SELECT", "SELECTING_HAND", "ROUND_EVAL", "NEW_ROUND",
                          "GAME_OVER"})


class SoulStop(Exception):
    """The game stops on The Soul, or on an observation the check can't read. The receipt
    says where, and holds nothing of the seed."""

    def __init__(self, code, receipt):
        super().__init__(code)
        self.code = code
        self.outcome = OUTCOMES[code]
        self.receipt = receipt


class StudyStop(Exception):
    """A study game ends before it plays, since its policy record isn't durable."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def required_areas(state):
    """The areas `state` must show, or None for a state the check can't trust."""
    if state == "SHOP":
        return SHOP_AREAS
    if state in PACK_PHASES:
        return PACK_AREAS
    if state in QUIET_STATES:
        return ("consumables",)
    return None


def card_finding(card):
    """`soul` with the field that matched, `unidentified`, or None for any other card."""
    if not isinstance(card, dict):
        return "unidentified", None
    matched = [field for field, value in (("label", SOUL_LABEL), ("key", SOUL_KEY))
               if card.get(field) == value]
    if matched:
        return "soul", "+".join(matched)
    if not any(isinstance(card.get(field), str) and card[field] for field in ("label", "key")):
        return "unidentified", None
    return None


def area_findings(name, area):
    """Every finding in one required area: the area itself unreadable, or each card's."""
    if not isinstance(area, dict) or not isinstance(area.get("cards"), list):
        return [("unreadable", {"area": name, "problem": "area_unreadable"})]
    cards = area["cards"]
    if name == "pack" and not cards:
        return [("unreadable", {"area": name, "problem": "pack_empty"})]
    found = []
    for index, card in enumerate(cards):
        finding = card_finding(card)
        if finding is None:
            continue
        kind, matched = finding
        if kind == "soul":
            found.append(("soul", {"area": name, "index": index, "matched": matched}))
        else:
            found.append(("unreadable", {"area": name, "index": index,
                                         "problem": "card_unidentified"}))
    return found


def soul_check(raw):
    """None for an observation that shows no Soul and reads in full, else the stop's code
    and receipt. Every required area is read before the observation is judged."""
    engine = raw.get("raw_engine") if isinstance(raw, dict) else None
    state = engine.get("state") if isinstance(engine, dict) else None
    if not isinstance(state, str):
        return SOUL_CHECK_UNREADABLE, {"state": None, "problem": "engine_unreadable"}
    areas = required_areas(state)
    if areas is None:
        return SOUL_CHECK_UNREADABLE, {"state": state, "problem": "state_unchecked"}
    findings = []
    for name in areas:
        if name not in engine:
            findings.append(("unreadable", {"area": name, "problem": "area_missing"}))
        else:
            findings += area_findings(name, engine[name])
    for wanted, code in (("soul", SOUL_OFFERED), ("unreadable", SOUL_CHECK_UNREADABLE)):
        for kind, detail in findings:
            if kind == wanted:
                return code, {"state": state, **detail}
    return None


class SoulGame:
    """The game, with every private observation checked for The Soul before the runner
    sees it. Everything else passes through."""

    def __init__(self, game, policy=POLICY, run_id=None):
        self._game = game
        self.policy, self.run_id = policy, run_id
        self._observations = 0
        self._stopped = False

    def __getattr__(self, name):
        return getattr(self._game, name)

    def observe_private(self):
        raw = self._game.observe_private()
        self.check(raw, self._observations)
        self._observations += 1
        return raw

    def check(self, raw, observation):
        """Replay verifies earlier observations again without advancing the study count."""
        found = soul_check(raw)
        if found is not None:
            code, detail = found
            self._stopped = True
            raise SoulStop(code, {"check": CHECK, "observation": observation, **detail})

    def study_record(self):
        """The policy record a fresh checked game writes before its first action."""
        return {"check": CHECK, "policy": self.policy}

    def attestation(self, episode_id):
        """The attestation that the check read every observation of `episode_id` clean, or
        None: without a run ID, once it stopped, or before it read anything. The runner
        writes it only for a valid result."""
        if self.run_id is None or self._stopped or not self._observations:
            return None
        return {"schema": ATTESTATION_SCHEMA, "check": CHECK, "policy": self.policy,
                "run_id": self.run_id, "episode_id": episode_id,
                "observations": self._observations}

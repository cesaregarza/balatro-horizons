import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from balatro_horizons.cli import main
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.opening_check import (
    RECEIPT_KEYS,
    STEP_CAP,
    check_opening,
    validate_receipt,
)

SENTINEL = "ZZSENTNL"
BLUE_GOLD = ROOT / "configs/check/blue-gold.yaml"


class EngineFake(FakeGame):
    """The offline fake with the engine's named `bh` keys the real game reports."""

    reported = SENTINEL
    deck = "BLUE"

    def observe_private(self):
        raw = super().observe_private()
        raw["raw_engine"] = {"deck": self.deck, "stake": "GOLD",
                             "bh": {"game_version": "1.0.1o-FULL", "rng": {"seed": self.reported}}}
        return raw


class OtherSeedFake(EngineFake):
    reported = "OTHERSD1"


class OtherDeckFake(EngineFake):
    deck = "RED"


class StuckFake(EngineFake):
    def apply_public_action(self, action, issuer, request_id=None):
        return None


class LostFake(EngineFake):
    def apply_public_action(self, action, issuer, request_id=None):
        self.phase, self._terminal = "GAME_OVER", "GAME_LOSS"


class NoGameAllowed:
    def __init__(self, *args):
        raise AssertionError("a refused check must not create a game")


@pytest.fixture
def use_fake(monkeypatch):
    def use(kind):
        monkeypatch.setattr("balatro_horizons.service.FakeGame", kind)

    use(EngineFake)
    return use


def write_config(tmp_path, environment):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"environment": environment}))
    return path


def write_seed(tmp_path, seed=SENTINEL):
    path = tmp_path / "seed.json"
    path.write_text(json.dumps({"seeds": ["UNUSED01", seed]}))
    return path


def command(tmp_path, config=BLUE_GOLD, *extra):
    return ["--data-dir", str(tmp_path / "data"), "check-opening", "--config", str(config),
            "--receipt", str(tmp_path / "receipt.json"), "--slot", "1", "--offline", *extra]


def error_code(capsys):
    return json.loads(capsys.readouterr().err)["error"]


def test_check_config_names_blue_gold():
    environment = load_config(BLUE_GOLD).environment
    assert (environment.deck, environment.stake) == ("BLUE", "GOLD")


@pytest.mark.parametrize("environment,code", [
    ({"stake": "GOLD"}, "SEED_CHECK_DECK_OR_STAKE_UNSET"),
    ({"deck": "BLUE"}, "SEED_CHECK_DECK_OR_STAKE_UNSET"),
    ({"deck": "BLUE", "stake": None}, "SEED_CHECK_DECK_OR_STAKE_UNSET"),
    ({"deck": "BLUE", "stake": "WHITE"}, "SEED_CHECK_STAKE_NOT_GOLD"),
])
def test_config_refusals_come_before_any_game(tmp_path, monkeypatch, capsys, environment, code):
    monkeypatch.setattr("balatro_horizons.service.FakeGame", NoGameAllowed)
    seed_file = write_seed(tmp_path)
    config = write_config(tmp_path, environment)
    assert main(command(tmp_path, config, "--seed-file", str(seed_file))) == 1
    assert error_code(capsys) == code
    assert not (tmp_path / "receipt.json").exists()


def test_seed_file_is_required(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("balatro_horizons.service.FakeGame", NoGameAllowed)
    assert main(command(tmp_path)) == 1
    assert error_code(capsys) == "SEED_CHECK_SEED_FILE_REQUIRED"


def test_receipt_has_exactly_the_allowlisted_keys(use_fake):
    receipt = validate_receipt(check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True))
    assert tuple(sorted(receipt)) == tuple(sorted(RECEIPT_KEYS))
    assert receipt["seed_matches"] is True
    assert (receipt["deck"], receipt["stake"], receipt["game_version"]) == (
        "BLUE", "GOLD", "1.0.1o-FULL")
    assert receipt["outcome"] == "reached_shop"
    assert receipt["ante1_blinds"] == [{"kind": "SMALL", "label": "Small Blind", "skip_tag": None}]
    assert receipt["first_hand"] == ["Ace of Hearts", "Ace of Spades", "Two of Clubs"]
    assert [a.split(":")[0] for a in receipt["actions_before_shop"]] == [
        "select_blind", "play_hand", "cash_out"]
    assert receipt["touched_shop_randomness"] is False
    assert receipt["first_shop"] == {"jokers": ["Test Joker"], "vouchers": [], "packs": []}


def test_seed_matches_is_false_when_the_game_reports_another_seed(use_fake):
    use_fake(OtherSeedFake)
    assert check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)["seed_matches"] is False


def test_seed_matches_is_false_without_engine_state(monkeypatch):
    receipt = check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    assert receipt["seed_matches"] is False and receipt["game_version"] == "unknown"


def test_deck_and_stake_are_what_the_game_reports(use_fake):
    use_fake(OtherDeckFake)
    receipt = check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    assert (receipt["deck"], receipt["stake"]) == ("RED", "GOLD")


def test_deck_and_stake_are_unknown_without_engine_state():
    receipt = check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    assert (receipt["deck"], receipt["stake"]) == ("UNKNOWN", "UNKNOWN")


def test_step_cap_refuses_without_a_shop(use_fake):
    use_fake(StuckFake)
    with pytest.raises(ValueError, match="SEED_CHECK_NO_SHOP") as caught:
        check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    assert STEP_CAP == 300 and str(caught.value) == "SEED_CHECK_NO_SHOP"


def test_game_over_before_the_shop_is_an_outcome(use_fake):
    use_fake(LostFake)
    receipt = validate_receipt(check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True))
    assert receipt["outcome"] == "opening_ended_before_shop" and receipt["first_shop"] is None


def test_the_game_is_always_closed(use_fake, monkeypatch):
    closed = []
    monkeypatch.setattr(StuckFake, "close", lambda self: closed.append(True))
    use_fake(StuckFake)
    with pytest.raises(ValueError, match="SEED_CHECK_NO_SHOP"):
        check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    assert closed == [True]


def test_validate_receipt_refuses_an_extra_key(use_fake):
    receipt = check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    for change in ({"extra": 1}, {"first_hand": "Ace"}, {"schema": True}, {"stake": "gold"}):
        with pytest.raises(ValueError, match="RECEIPT_REFUSED"):
            validate_receipt({**receipt, **change})
    with pytest.raises(ValueError, match="RECEIPT_REFUSED"):
        validate_receipt({key: value for key, value in receipt.items() if key != "kind"})


def test_validate_receipt_refuses_a_receipt_containing_the_seed(use_fake):
    receipt = check_opening(load_config(BLUE_GOLD), SENTINEL, offline=True)
    leaked = {**receipt, "first_hand": [*receipt["first_hand"], "A " + SENTINEL]}
    assert validate_receipt(leaked)["first_hand"][-1].endswith(SENTINEL)
    with pytest.raises(ValueError, match="RECEIPT_REFUSED"):
        validate_receipt(leaked, seed=SENTINEL)


def test_sentinel_stays_in_the_seed_file_end_to_end(tmp_path, use_fake, capsys):
    seed_file = write_seed(tmp_path)
    assert main(command(tmp_path, BLUE_GOLD, "--seed-file", str(seed_file))) == 0
    receipt_path = tmp_path / "receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert receipt["seed_matches"] is True
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    holders = [
        Path(root) / name
        for root, _, names in os.walk(tmp_path) for name in names
        if SENTINEL.encode() in (Path(root) / name).read_bytes()
    ]
    assert holders == [seed_file]
    assert SENTINEL not in capsys.readouterr().out
    assert not (tmp_path / "data").exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["receipt.json", "seed.json"]


def test_an_error_that_carries_the_seed_prints_only_its_type(tmp_path, monkeypatch, capsys):
    seed_file = write_seed(tmp_path)

    def leaky(*arguments, **options):
        raise ValueError(SENTINEL)

    monkeypatch.setattr("balatro_horizons.cli.check_opening.check_opening", leaky)
    assert main(command(tmp_path, BLUE_GOLD, "--seed-file", str(seed_file))) == 1
    assert error_code(capsys) == "ValueError"

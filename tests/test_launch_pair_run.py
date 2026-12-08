"""`bh run --deck --stake`: a launch's pair, applied to the run's own copy of its config.

The pair is checked before play: the run's effective config must hold the pair it was
given, compared at the first private observation, before the agent sees the game or any
model request is made. A run whose config lost the pair on the way stops there, exits 82,
and plays nothing. The config file never changes. The human agent's path sends the names
to the server in place of the `pilot` preset, as the browser's choices are sent.

Every run here is offline, on the heuristic agent and the fake game.
"""

import json

import pytest

from balatro_horizons.cli import batch, main
from balatro_horizons.config import ROOT
from balatro_horizons.game.fake import FakeGame

SMOKE = ROOT / "configs/smoke.yaml"
CONFIGURATION_NOT_APPLIED = "CONFIGURATION_NOT_APPLIED"


def bh(argv):
    """`bh` as the worker runs it; a parser that refuses an argument fails the test's
    assertion, not its run."""
    try:
        return main([str(argument) for argument in argv])
    except SystemExit as stopped:
        raise AssertionError(f"bh refused its arguments: exit {stopped.code}") from None


def run(tmp_path, *pair):
    return bh(["--data-dir", tmp_path / "store", "run", "--offline", "--agent", "heuristic",
               "--config", SMOKE, *pair])


def protocol(tmp_path):
    """The one episode's frozen protocol."""
    (path,) = (tmp_path / "store" / "private_runs").glob("*/agent-protocol.json")
    return json.loads(path.read_text())


@pytest.fixture
def actions(monkeypatch):
    """Every action the fake game receives."""
    applied = []
    original = FakeGame.apply_public_action

    def recording(self, *arguments, **options):
        applied.append(arguments)
        return original(self, *arguments, **options)

    monkeypatch.setattr(FakeGame, "apply_public_action", recording)
    return applied


@pytest.mark.parametrize(("flags", "pair"), [
    (["--deck", "PLASMA", "--stake", "GOLD"], {"deck": "PLASMA", "stake": "GOLD"}),
    (["--deck", "PLASMA"], {"deck": "PLASMA", "stake": "WHITE"}),
    (["--stake", "GOLD"], {"deck": "RED", "stake": "GOLD"}),
    ([], {"deck": "RED", "stake": "WHITE"}),
], ids=["both", "deck-alone", "stake-alone", "neither"])
def test_the_run_plays_its_pair_and_freezes_it_with_the_config_file_unchanged(
        tmp_path, capsys, actions, flags, pair):
    before = SMOKE.read_bytes()
    assert run(tmp_path, *flags) == 0
    assert json.loads(capsys.readouterr().out).get("reason") != CONFIGURATION_NOT_APPLIED
    frozen = protocol(tmp_path)
    assert frozen["run_configuration"] == pair
    assert frozen["rules_kernel"].endswith(
        f"Run configuration: deck={pair['deck']}; stake={pair['stake']}.")
    assert actions
    assert SMOKE.read_bytes() == before


@pytest.mark.parametrize(("flags", "pair"), [
    (["--deck", "PLASMA", "--stake", "GOLD"], {"deck": "PLASMA", "stake": "GOLD"}),
    (["--deck", "PLASMA"], {"deck": "PLASMA", "stake": "WHITE"}),
    (["--stake", "GOLD"], {"deck": "RED", "stake": "GOLD"}),
], ids=["both", "deck-alone", "stake-alone"])
def test_a_dry_run_previews_the_pair_the_run_would_play(tmp_path, capsys, flags, pair):
    assert run(tmp_path, "--dry-run", *flags) == 0
    config = json.loads(capsys.readouterr().out)["config"]
    assert {"deck": config["deck"], "stake": config["stake"]} == pair


@pytest.mark.parametrize(("flags", "code"), [
    (["--deck", "PURPLE"], "UNKNOWN_DECK"), (["--stake", "PLASMA"], "UNKNOWN_STAKE")])
def test_an_unknown_name_is_refused_before_any_game(tmp_path, capsys, monkeypatch, flags,
                                                    code):
    def no_game(*arguments, **options):
        raise AssertionError("a refused run must not create a game")

    monkeypatch.setattr("balatro_horizons.service.FakeGame", no_game)
    assert run(tmp_path, *flags) == 1
    assert json.loads(capsys.readouterr().err) == {"error": code}


def test_a_pair_lost_before_play_stops_the_run_before_any_action(
        tmp_path, capsys, monkeypatch, actions):
    """The Plasma/Gold override is ignored on the way, and the engine
    correctly starts the smoke config's Red/White pair. The run stops before the heuristic
    acts, and exits with its own code."""
    monkeypatch.setattr(batch, "apply_pair", lambda config, deck, stake: None, raising=False)
    assert run(tmp_path, "--deck", "PLASMA", "--stake", "GOLD") == 82
    assert json.loads(capsys.readouterr().out)["reason"] == CONFIGURATION_NOT_APPLIED
    assert actions == []


def test_the_gate_is_off_without_a_pair(tmp_path, capsys, monkeypatch, actions):
    monkeypatch.setattr(batch, "apply_pair", lambda config, deck, stake: None, raising=False)
    assert run(tmp_path) == 0
    assert actions


def test_the_exit_codes_are_distinct():
    try:
        from balatro_horizons.cli import EXIT_CODES
    except ImportError as error:
        raise AssertionError(f"no exit code table: {error}") from None
    assert EXIT_CODES[CONFIGURATION_NOT_APPLIED] == 82
    assert len({0, 1, 2, *EXIT_CODES.values()}) == 3 + len(EXIT_CODES)


@pytest.mark.parametrize(("flags", "sent"), [
    (["--deck", "PLASMA", "--stake", "GOLD"], {"deck": "PLASMA", "stake": "GOLD"}),
    (["--deck", "PLASMA"], {"deck": "PLASMA"}),
    (["--stake", "GOLD"], {"stake": "GOLD"}),
    ([], {"preset": "pilot"}),
], ids=["both", "deck-alone", "stake-alone", "neither"])
def test_the_human_path_sends_the_names_in_place_of_the_preset(
        tmp_path, capsys, monkeypatch, flags, sent):
    requests = []
    monkeypatch.setattr(batch, "operator_request",
                        lambda path, method="GET", payload=None: requests.append(
                            (path, method, payload)) or {"ok": True})
    assert bh(["--data-dir", tmp_path / "store", "run", "--offline", "--agent", "human",
               *flags]) == 0
    ((path, method, payload),) = requests
    assert (path, method) == ("/runs", "POST")
    assert {key: payload[key] for key in ("preset", "deck", "stake") if key in payload} == sent

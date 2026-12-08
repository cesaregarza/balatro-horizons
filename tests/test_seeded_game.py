"""The seeded cloud episode's two guards: the engine's seed check and the boundary mark.

Unit tests drive SeededGame over a recording stub; the CLI tests run `bh run` offline on the
heuristic agent. The guards are off unless `--boundary-file` is passed.
"""

import json
import os
import stat

import pytest

from balatro_horizons.cli import main
from balatro_horizons.game.fake import FakeGame

SENTINEL = "ZZSENTNL"
SEED_NOT_APPLIED = "SEED_NOT_APPLIED"
BOUNDARY_UNWRITABLE = "BOUNDARY_UNWRITABLE"


def guards():
    """The guards' module, imported where it is used, so a tree without it fails a test's
    assertion rather than its collection."""
    try:
        from balatro_horizons.harness import seeded
    except ImportError as error:
        raise AssertionError(f"no seeded guards: {error}") from None
    return seeded


def bh(argv):
    """`bh` as the worker runs it; a parser that refuses an argument fails the test's
    assertion, not its run."""
    try:
        return main(argv)
    except SystemExit as stopped:
        raise AssertionError(f"bh refused its arguments: exit {stopped.code}") from None


def engine_raw(seed):
    return {"raw_engine": {"bh": {"rng": {"seed": seed}}}}


class StubGame:
    """Records the calls it receives; observations come from a queue, the last one repeats."""

    marker = "inner-attribute"

    def __init__(self, observations, boundary=None):
        self.observations = list(observations)
        self.boundary = boundary
        self.applied = []
        self.boundary_present_at_apply = []

    def observe_private(self):
        return self.observations.pop(0) if len(self.observations) > 1 else self.observations[0]

    def apply_public_action(self, *arguments, **options):
        if self.boundary is not None:
            self.boundary_present_at_apply.append(self.boundary.exists())
        self.applied.append((arguments, options))
        return "applied"


def seeded(tmp_path, observations, name="boundary"):
    boundary = tmp_path / name
    inner = StubGame(observations, boundary)
    return guards().SeededGame(inner, SENTINEL, boundary), inner, boundary


def test_matching_seed_passes_and_later_observations_are_not_rechecked(tmp_path):
    first = engine_raw(SENTINEL)
    game, _, _ = seeded(tmp_path, [first, {"visible": "no engine state at all"}])
    assert game.observe_private() is first
    # Only the first observation is checked; the engine does not re-report on every call.
    assert game.observe_private() == {"visible": "no engine state at all"}


@pytest.mark.parametrize("raw", [
    engine_raw("OTHERSD1"),
    {"visible": "no raw_engine"},
    {"raw_engine": {"bh": {"rng": "not-a-dict"}}},
    engine_raw(12345678),
    engine_raw(None),
])
def test_a_seed_not_applied_stops_at_the_first_observation_with_nothing_played(tmp_path, raw):
    game, inner, boundary = seeded(tmp_path, [raw])
    with pytest.raises(guards().SeededStop) as stop:
        game.observe_private()
    assert stop.value.code == SEED_NOT_APPLIED
    assert inner.applied == []
    assert not boundary.exists()


def test_the_boundary_is_durable_before_the_first_action_and_written_once(tmp_path):
    game, inner, boundary = seeded(tmp_path, [engine_raw(SENTINEL)])
    assert game.apply_public_action("go", issuer="agent") == "applied"
    # The stub looked at the file from inside the inner action: the mark came first.
    assert inner.boundary_present_at_apply == [True]
    assert boundary.read_text() == "crossed\n"
    assert stat.S_IMODE(boundary.stat().st_mode) == 0o600
    boundary.unlink()
    game.apply_public_action("again")
    assert not boundary.exists()
    assert len(inner.applied) == 2


@pytest.mark.parametrize("kind", ["missing_directory", "symlink"])
def test_an_unwritable_boundary_stops_before_anything_is_played(tmp_path, kind):
    if kind == "missing_directory":
        boundary = tmp_path / "absent" / "boundary"
    else:
        # O_NOFOLLOW refuses a symlink even when its target is writable.
        target = tmp_path / "target"
        target.write_text("")
        boundary = tmp_path / "link"
        os.symlink(target, boundary)
    inner = StubGame([engine_raw(SENTINEL)])
    game = guards().SeededGame(inner, SENTINEL, boundary)
    with pytest.raises(guards().SeededStop) as stop:
        game.apply_public_action("go")
    assert stop.value.code == BOUNDARY_UNWRITABLE
    assert inner.applied == []
    if kind == "symlink":
        assert target.read_text() == ""


def test_other_attributes_pass_through_to_the_inner_game(tmp_path):
    game, inner, _ = seeded(tmp_path, [engine_raw(SENTINEL)])
    assert game.marker == "inner-attribute"
    assert game.observations is inner.observations
    with pytest.raises(AttributeError):
        _ = game.no_such_attribute


def test_exit_codes_are_distinct_from_the_cli_s_own():
    assert guards().EXIT_CODES == {SEED_NOT_APPLIED: 80, BOUNDARY_UNWRITABLE: 81}
    assert len({0, 1, 2, *guards().EXIT_CODES.values()}) == 5


# --- through `bh run`, offline, heuristic agent -------------------------------------------


@pytest.fixture
def engine_seed_reported(monkeypatch):
    """The fake game reports its seed the way the native engine does."""
    original = FakeGame.observe_private

    def observe_private(self):
        raw = original(self)
        raw["raw_engine"] = {"bh": {"rng": {"seed": self.private_seed}}}
        return raw

    monkeypatch.setattr(FakeGame, "observe_private", observe_private)


def run_command(tmp_path, *extra, seed_file=True):
    argv = ["--data-dir", str(tmp_path / "store"), "run", "--offline", "--agent", "heuristic"]
    if seed_file:
        path = tmp_path / "seeds.json"
        path.write_text(json.dumps({"seeds": [SENTINEL]}))
        path.chmod(0o600)
        argv += ["--seed-file", str(path), "--slot", "0"]
    return argv + list(extra)


def test_a_matching_engine_seed_runs_to_the_end_and_marks_the_boundary(
        tmp_path, capsys, engine_seed_reported):
    boundary = tmp_path / "boundary"
    assert bh(run_command(tmp_path, "--boundary-file", str(boundary))) == 0
    assert boundary.read_text() == "crossed\n"
    assert json.loads(capsys.readouterr().out).get("reason") not in guards().EXIT_CODES


def test_an_engine_that_reports_no_seed_exits_80_with_no_boundary(tmp_path, capsys):
    boundary = tmp_path / "boundary"
    assert bh(run_command(tmp_path, "--boundary-file", str(boundary))) == 80
    assert not boundary.exists()
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == SEED_NOT_APPLIED


def test_an_unwritable_boundary_exits_81_before_any_action_is_committed(
        tmp_path, capsys, engine_seed_reported, monkeypatch):
    committed = []
    original = FakeGame.apply_public_action

    def recording(self, *arguments, **options):
        committed.append(arguments)
        return original(self, *arguments, **options)

    monkeypatch.setattr(FakeGame, "apply_public_action", recording)
    boundary = tmp_path / "absent" / "boundary"
    assert bh(run_command(tmp_path, "--boundary-file", str(boundary))) == 81
    # The seed check passed (else the code would be 80); the first action never reached the game.
    assert committed == []
    assert json.loads(capsys.readouterr().out)["reason"] == BOUNDARY_UNWRITABLE


def test_a_boundary_file_without_a_seed_file_is_refused_and_runs_nothing(
        tmp_path, capsys, monkeypatch):
    class NoGameAllowed:
        def __init__(self, *args):
            raise AssertionError("a refused run must not create a game")

    monkeypatch.setattr("balatro_horizons.service.FakeGame", NoGameAllowed)
    boundary = tmp_path / "boundary"
    code = bh(run_command(tmp_path, "--boundary-file", str(boundary), seed_file=False))
    assert code == 1
    assert json.loads(capsys.readouterr().err) == {"error": "BOUNDARY_NEEDS_SEED_FILE"}
    assert not boundary.exists()


def test_without_a_boundary_file_the_guards_are_off(tmp_path, capsys):
    # The unpatched fake reports no engine seed, which would stop a guarded run with 80.
    assert bh(run_command(tmp_path)) == 0
    assert json.loads(capsys.readouterr().out).get("reason") not in guards().EXIT_CODES

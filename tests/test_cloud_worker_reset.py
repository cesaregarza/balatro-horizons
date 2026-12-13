"""The reset before every game, and a second game on the same machine, on the fake
machine.

Setup runs once; each game then starts with its reset. The reset ends the game user's
processes, deletes the user with its home, its entries in the temporary directories and
shared memory, its runtime directory, the display's socket and lock, the harness and the
bundle's staging, and empties each earlier game's directory but its status and its reset
record; the game's own stages rebuild the rest from their checked archives. It proves each
is gone and writes its record, root-only, in the game's directory. A reset that proves less
fails the game at its first stage, which the controller treats as retiring the worker.

The fake machine's game user has the test's own user ID, so the reset's sweep finds what a
test leaves in the layout's temporary roots, which are the test's own directories.
"""

import hashlib
import json
import os
import stat
from datetime import timedelta
from pathlib import Path

import pytest
from worker_support import (
    BUNDLE,
    START,
    Clock,
    FakeMachine,
    bind,
    harness_leaves,
    layout_in,
    run,
)

from balatro_horizons.cloud.worker import harness_setup, reset, worker
from balatro_horizons.game.linux_bridge import MACHINE_VARIABLES

DEADLINE = START + timedelta(seconds=3000, microseconds=5)


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path, game_id="g1")


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def record_of(layout):
    path = layout.game_dir / reset.RECORD_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return json.loads(path.read_text())


def leave_what_a_game_user_could_write(machine, layout):
    """What a game, and its user, leave behind: files in its home, entries in each
    temporary root and shared memory, its runtime directory, a running process, and the
    display's socket and lock. Each path is returned."""
    uid = os.getuid()
    left = [layout.home / ".wine-leftover", layout.prefix / "drive_c" / "save.dat",
            *(root / f"bh-left-{n}" for n, root in enumerate(layout.temporary)),
            layout.temporary[0] / "nested" / "deep.txt",
            layout.user_runtime / str(uid) / "bus",
            layout.display_socket, layout.display_lock]
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("left by the last game")
    machine.processes = True
    return left


def next_game(machine, layout, game_id, **arguments):
    """Bind the layout to the next game, as the controller's push does, and run it."""
    bind(layout, game_id)
    return run(machine, layout, game_id=game_id, **arguments)


def test_a_second_game_on_the_same_machine_starts_clean_and_runs(machine, layout):
    code, first, _ = run(machine, layout, deadline=DEADLINE)
    assert (code, first["state"]) == (0, "finished")
    first_dir, first_lock = layout.game_dir, (layout.harness / "private/environment.lock.json")
    first_environment = machine.watched[-1][1]
    left = leave_what_a_game_user_could_write(machine, layout)
    code, second, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, second["state"], second["stage"]) == (0, "finished", "episode")
    assert (second["game_id"], second["assignment"], second["worker_id"]) == ("g2", 1, "g2")
    # Setup ran once; the reset ran before each game.
    assert [c for c in machine.commands if c[:2] == ["cloud-init", "status"]] == [
        ["cloud-init", "status", "--wait"], ["cloud-init", "status", "--long"]]
    assert second["started_at"]["reset"] and first["started_at"]["reset"]
    record = record_of(layout)
    assert record["result"] == "clean" and all(record["proofs"].values())
    assert record["game_user_uid"] == os.getuid()
    # Nothing the last game's user could write survived to this game: the paths it left
    # are gone, or made anew by this game's own stages.
    assert not [path for path in left if path.exists()
                and path.read_text() == "left by the last game"]
    assert machine.processes is False
    assert any(c[:2] == ["pkill", "--signal"] for c in machine.commands)
    # The earlier game keeps only its status and its reset record.
    assert sorted(p.name for p in first_dir.iterdir()) == ["reset.json", "status.json"]
    # The certified inputs and the runtime contract are the same: the harness and its native
    # lock, the runtime's copy and the machine's variables keep their paths.
    # The lock was written afresh, by this game's own `bh native lock`, at the same path.
    assert layout.harness / "private/environment.lock.json" == first_lock
    assert record["removed"]["harness"] == "deleted"
    assert json.loads(first_lock.read_text()) == {"lock": hashlib.sha256(BUNDLE).hexdigest()}
    variables = MACHINE_VARIABLES.values()
    assert {name: first_environment[name] for name in variables} == {
        name: machine.watched[-1][1][name] for name in variables}
    assert machine.watched[-1][1] == first_environment


def test_the_reset_ends_every_unit_and_rebuilds_the_user_and_harness(machine, layout):
    run(machine, layout, deadline=DEADLINE)
    del machine.commands[:], machine.stages[:]
    next_game(machine, layout, "g2", deadline=DEADLINE)
    reset_commands = [c for c, (_, stage) in zip(machine.commands, machine.stages, strict=True)
                      if stage == "reset"]
    assert reset_commands[:2] == [["id", "-u", worker.RUN_USER],
                                  ["systemctl", "stop", *reset.UNITS]]
    assert ["userdel", "--remove", worker.RUN_USER] in reset_commands
    # The user, the runner and the harness are made again from their checked archives.
    made = [c[0] for c in machine.commands if c[0] in ("useradd", "tar")]
    assert made == ["tar", "tar", "useradd", "tar"]


@pytest.mark.parametrize(("break_it", "unproved"), [
    (lambda machine, layout: setattr(machine, "stubborn", True), "processes"),
    (lambda machine, layout: setattr(machine, "listed_units", "bh-game-1a.service\n"), "units"),
    (lambda machine, layout: machine.exits.update({"userdel": 1}), "user"),
], ids=["process-survives", "unit-survives", "user-survives"])
def test_a_reset_that_proves_less_fails_the_game_at_its_first_stage(machine, layout,
                                                                    break_it, unproved):
    run(machine, layout, deadline=DEADLINE)
    leave_what_a_game_user_could_write(machine, layout)
    break_it(machine, layout)
    del machine.watched[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "reset", f"reset unproved: {unproved}")
    record = record_of(layout)
    assert record["result"] == "unproved" and record["proofs"][unproved] is False
    # Nothing of the game ran.
    assert machine.watched == [] and "bundle" not in status["started_at"]


def test_a_reset_that_cannot_check_fails_the_game_and_still_writes_its_record(machine,
                                                                             layout):
    run(machine, layout, deadline=DEADLINE)
    machine.processes = True
    machine.exits["pgrep"] = 2
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["stage"], status["reason"]) == (1, "reset", "pgrep exit 2")
    assert record_of(layout)["result"] == "failed"


def test_the_display_the_game_units_and_the_worker_end_by_the_games_deadline(machine,
                                                                            layout):
    run(machine, layout, deadline=DEADLINE)
    display = machine.started("bh-display-g1")
    timer = machine.started("bh-deadline-g1")
    # Whole seconds left at the display's stage, as the controller gives the worker's unit.
    assert "--property=RuntimeMaxSec=3000" in display
    assert timer[timer.index("--on-active=3000")] and "--timer-property=AccuracySec=1s" in timer
    # The timer stops every game unit the Linux bridge starts, which it leaves unbounded.
    assert timer[-3:] == ["systemctl", "stop", "bh-game-*.service"]
    # The next game's reset stops the earlier game's display and deadline as well.
    assert {"bh-display-*.service", "bh-deadline-*.timer"} <= set(reset.UNITS)


def test_the_reset_never_follows_a_link_out_of_a_temporary_root(machine, layout, tmp_path):
    run(machine, layout, deadline=DEADLINE)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the game user's to lose")
    (layout.temporary[1] / "link").symlink_to(outside, target_is_directory=True)
    code, _, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert code == 0 and (outside / "keep.txt").read_text() == "not the game user's to lose"


def test_the_paths_a_certificate_and_its_lock_name_are_the_ones_before_games_had_their_own():
    # The lock binds the game's executable, its injector and mod tree under the runtime, and
    # the harness's private lock; the runtime contract names the home, the runner and the
    # prefix. Each keeps its path, rebuilt in place, as these literals pin.
    layout = worker.Layout()
    assert (layout.worker, layout.harness, layout.home, layout.game, layout.runners,
            layout.prefix, layout.evidence) == (
        Path("/var/lib/bh-worker"), Path("/var/lib/bh-worker/harness"), Path("/srv/player"),
        Path("/srv/player/game"), Path("/srv/player/runners"), Path("/srv/player/prefix"),
        Path("/srv/player/evidence"))
    setup = harness_setup.HarnessSetup(worker.Worker(None, layout), worker)
    assert (setup.harness, setup.bh, setup.uv, setup.archive) == (
        layout.harness, layout.harness / ".venv/bin/bh", Path("/var/lib/bh-worker/uv/uv"),
        Path("/var/lib/bh-worker/harness.tar.gz"))
    # Only what a game reports, and the files it alone reads, moved to its own directory.
    layout.bind("g1")
    assert (layout.status, layout.log, setup.evidence) == (
        Path("/var/lib/bh-worker/games/g1/status.json"),
        Path("/var/lib/bh-worker/games/g1/worker.log"),
        Path("/var/lib/bh-worker/games/g1/evidence.tar.gz"))


@pytest.mark.parametrize(("argv", "stage"), [
    (["game", "--game-id", "../g1"], "packages"),
    (["setup"], "packages"),
], ids=["bad-game", "bad-setup"])
def test_arguments_that_do_not_parse_are_reported_in_setups_status(tmp_path, argv, stage):
    # Before its arguments parse a game has no directory of its own, so its failure is
    # written where setup's is, with no identity: the controller then refuses it as no
    # status of the run's.
    layout = layout_in(tmp_path)
    layout.status, layout.log, layout.game_dir = layout.setup_status, layout.worker / "x", None
    machine = FakeMachine(layout, Clock())
    assert worker.main(argv, machine=machine, layout=layout) == 1
    status = json.loads(layout.setup_status.read_text())
    assert (status["state"], status["stage"], status["reason"]) == ("failed", stage,
                                                                    "bad arguments")
    # No game directory was made: only the one the layout was made with is there.
    assert "worker_id" not in status
    assert [path.name for path in layout.games.iterdir()] == ["run-1"]


def test_the_fake_machine_refuses_the_real_temporary_roots(tmp_path):
    with pytest.raises(AssertionError):
        FakeMachine(worker.Layout(worker=tmp_path / "w", home=tmp_path / "h"), Clock())


def test_a_game_reports_setups_cloud_init_status(machine, layout):
    _, status, _ = run(machine, layout, deadline=DEADLINE)
    assert status["observed"]["cloud_init"] == "exit 0: status: done\nerrors: []\n"
    assert "packages" not in status["started_at"]
    setup = json.loads(layout.setup_status.read_text())
    assert (setup["state"], setup["worker_id"], "game_id" in setup) == ("finished", "g1", False)


def test_the_harness_leaves_are_swept_with_the_harness(machine, layout):
    harness_leaves(machine, layout, harness=[("private/linux-game/0123.stop.json", "{}")])
    run(machine, layout, deadline=DEADLINE)
    assert (layout.harness / "private/linux-game/0123.stop.json").exists()
    next_game(machine, layout, "g2", deadline=DEADLINE)
    # The second game's own episode leaves it again; the first's copy went with the reset.
    assert record_of(layout)["removed"]["harness"] == "deleted"

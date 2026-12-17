"""The worker's unit check as systemctl answers it, on the fake machine.

`systemctl is-active` exits 0 for a unit that runs, 3 for one that is not active and 4 for
one it does not know. Any other exit is a check that failed, which never reads as a game
or the display having stopped. These tests keep the worker's own `Machine.unit_active` and
`Machine.run`, and stand in for the process call alone.
"""

import subprocess

import pytest
from worker_support import Clock, FakeMachine, layout_in, run

from balatro_horizons.cloud.worker import worker

# A check that fails, a unit that is not active, and a unit systemctl does not know.
IDS = ["check-fails", "not-active", "unknown"]
# A game unit the Linux bridge starts for the episode.
GAME = "bh-game-" + "1a" * 16


class CheckedMachine(FakeMachine):
    """The fake machine with the worker's own unit check. Each `systemctl is-active` exits as
    `exit_of(unit)` says."""

    unit_active = worker.Machine.unit_active

    def __init__(self, layout, clock):
        super().__init__(layout, clock)
        self.exit_of = lambda unit: 0

    def run(self, argv, **options):
        if argv[:2] == ["systemctl", "is-active"]:
            return worker.Machine.run(self, argv, **options)
        return super().run(argv, **options)


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout, monkeypatch):
    machine = CheckedMachine(layout, Clock())

    def process(argv, **options):
        # Only the unit check reaches the process call. Every other command is the fake's.
        assert argv[:3] == ["systemctl", "is-active", "--quiet"]
        # The image's package upgrades are not active, as setup leaves them.
        code = 3 if argv[3] in worker.UPGRADE_UNITS else machine.exit_of(argv[3])
        return subprocess.CompletedProcess(argv, code, b"", b"")

    monkeypatch.setattr(subprocess, "run", process)
    return machine


@pytest.mark.parametrize(("code", "running"), [(1, "unavailable"), (3, "no"), (4, "no")],
                         ids=IDS)
def test_a_bridge_game_reads_as_stopped_only_when_systemctl_reports_it(machine, layout, code,
                                                                      running):
    # The episode fails, and the check of the game unit the bridge started exits `code`.
    machine.journals = {f"{GAME}.service": [{"UNIT": f"{GAME}.service", "MESSAGE_ID": "0" * 32}]}
    machine.exit_of = lambda unit: code if unit == GAME else 0
    machine.episode_exit = 1
    _, status, _ = run(machine, layout)
    assert (status["stage"], status["reason"]) == ("episode", "bh run exit 1")
    assert status["observed"]["game_units"] == (
        f"unit 1: running={running} main=unavailable result=unavailable journal_oom=no stop=none")


@pytest.mark.parametrize(("code", "reason"), [
    (1, "systemctl exit 1"), (3, "display exited"), (4, "display exited"),
], ids=IDS)
def test_the_display_reads_as_exited_only_when_systemctl_reports_it(machine, layout, code,
                                                                    reason):
    machine.display_up = False
    machine.exit_of = lambda unit: code
    _, status, _ = run(machine, layout)
    assert (status["stage"], status["reason"]) == ("display", reason)

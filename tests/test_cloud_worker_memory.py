"""The game's memory cap: the worker sets it from the host's total memory, less a reserve
from the cloud settings and never below the bridge's floor, and refuses a host left too
little above it. The harness gets the cap in its machine variables, and the capture keeps
the host's total and the cap beside each other."""

import pytest
from worker_support import (
    Clock,
    FakeMachine,
    job_arguments,
    layout_in,
    run,
)

from balatro_horizons.cloud.settings import CloudSettings
from balatro_horizons.cloud.worker import worker
from balatro_horizons.game import linux_bridge

MEBIBYTE = 1 << 20
FLOOR = 6656 * MEBIBYTE
RESERVE = 2048 * MEBIBYTE
HOST_FLOOR = 256 * MEBIBYTE


def meminfo(total_kib):
    return f"MemTotal: {total_kib} kB\nMemAvailable: 6000000 kB\n"


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def test_the_floor_and_the_variable_are_the_bridges():
    assert worker.GAME_MEMORY_FLOOR == linux_bridge.GAME_MEMORY_FLOOR == FLOOR
    assert worker.GAME_MEMORY_VARIABLE == linux_bridge.GAME_MEMORY_VARIABLE


def test_the_settings_reserve_2_gib_and_leave_the_host_256_mib():
    settings = CloudSettings(controller_id="c", infrastructure_budget_usd=1)
    assert (settings.game_memory_reserve_mib, settings.host_memory_floor_mib) == (2048, 256)


@pytest.mark.parametrize("total_kib", [7_812_500, 8_138_000, 8_388_608])
def test_an_8_gb_like_host_gives_exactly_todays_cap(total_kib):
    # Any total up to the floor plus the reserve clamps to the floor.
    assert worker.game_memory(meminfo(total_kib), 2048, 256) == (total_kib * 1024, FLOOR)


@pytest.mark.parametrize("total_kib", [16_375_000, 16_777_216])
def test_a_16_gb_like_host_gives_its_total_less_the_reserve(total_kib):
    total = total_kib * 1024
    assert worker.game_memory(meminfo(total_kib), 2048, 256) == (total, total - RESERVE)


def test_a_host_with_too_little_above_the_floor_is_refused():
    least = (FLOOR + HOST_FLOOR) // 1024
    assert worker.game_memory(meminfo(least), 2048, 256) == (least * 1024, FLOOR)
    with pytest.raises(worker.StageFailed, match="^host memory too small for the game$"):
        worker.game_memory(meminfo(least - 1), 2048, 256)


@pytest.mark.parametrize("text", ["", "MemAvailable: 6000000 kB\n", "MemTotal: lots kB\n"])
def test_a_total_that_cannot_be_read_is_refused(text):
    with pytest.raises(worker.StageFailed, match="^host memory unreadable$"):
        worker.game_memory(text, 2048, 256)


def test_the_harness_runs_with_the_cap_in_its_machine_variables(machine, layout):
    code, status, _ = run(machine, layout)
    assert code == 0
    # The test host's 8,000,000 KiB clamps to the floor.
    assert {variables[worker.GAME_MEMORY_VARIABLE] for _, variables, _ in machine.watched} == {
        str(FLOOR)}


def test_a_host_too_small_fails_the_game_before_the_harness_runs(machine, layout):
    layout.meminfo.write_text(meminfo((FLOOR + HOST_FLOOR) // 1024 - 1))
    code, status, _ = run(machine, layout)
    assert code == 1 and machine.watched == []
    assert (status["state"], status["stage"], status["reason"]) == (
        "failed", "lock", "host memory too small for the game")


@pytest.mark.parametrize("arguments", [
    ("--game-memory-reserve-mib", "2048"), ("--host-memory-floor-mib", "256"),
    ("--game-memory-reserve-mib", "0", "--host-memory-floor-mib", "256"),
    ("--game-memory-reserve-mib", "2048", "--host-memory-floor-mib", "-1"),
])
def test_a_job_with_one_memory_setting_or_a_bad_one_is_refused(arguments):
    argv = job_arguments(memory=False)
    with pytest.raises(worker.StageFailed, match="^bad arguments$"):
        worker.parse_job([*argv, *arguments])


def test_an_earlier_controllers_job_runs_at_the_floor_on_any_host(machine, layout):
    # A controller from before the cap followed the host sends neither setting. The worker
    # still gives the bridge a cap, the floor, however large the host.
    layout.meminfo.write_text(meminfo(16_777_216))
    parsed = worker.parse_job(job_arguments(memory=False))
    assert (parsed.game_memory_reserve_mib, parsed.host_memory_floor_mib) == (None, None)
    code, _, _ = run(machine, layout, memory=False)
    assert code == 0
    assert {variables[worker.GAME_MEMORY_VARIABLE] for _, variables, _ in machine.watched} == {
        str(FLOOR)}


def test_the_job_carries_the_controllers_settings():
    from worker_support import job

    parsed = job()
    assert (parsed.game_memory_reserve_mib, parsed.host_memory_floor_mib) == (2048, 256)

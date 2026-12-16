"""The game's memory and the host's at each decision, kept privately beside the decision's
raw state, so a run whose game process goes away shows how memory stood before it did.

Only a Linux worker's game has a unit of its own: the Linux bridge starts each launch with
`systemd-run` as `bh-game-<instance>.service`, which systemd places under `system.slice`.
The harness runs as root there, so it reads that unit's cgroup files and the host's memory
counts directly, with no command and no call to the game. The cgroup's own `memory.peak`
sits beside systemd's figure for the same unit, and its process count shows whether the
game's processes are in that cgroup at all. Every value is a whole number or unavailable,
and no read can fail a decision: a sample that cannot be taken is simply not kept.
"""

import re
from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")
SLICE = "system.slice"
MEMINFO = Path("/proc/meminfo")
READ_BYTES = 64 * 1024
NUMBER = re.compile(r"[0-9]{1,20}")
UNAVAILABLE = "unavailable"


def sample(game, cgroup_root=CGROUP_ROOT, meminfo=MEMINFO):
    """The game unit's memory, its out-of-memory kills and its process count, and the
    host's available memory and swap in use, in bytes; None for a game with no unit."""
    environment, bridge = getattr(game, "environment", None), getattr(game, "bridge", None)
    instance = getattr(bridge, "instance_id", None)
    if getattr(environment, "platform", None) != "linux" or not isinstance(instance, str):
        return None
    from balatro_horizons.game.linux_bridge import unit_name

    group = cgroup_root / SLICE / f"{unit_name(instance)}.service"
    events = fields(read(group / "memory.events"), " ")
    procs = read(group / "cgroup.procs")
    host = fields(read(meminfo), ":")
    return {
        "unit_memory_current": number(read(group / "memory.current")),
        "unit_memory_peak": number(read(group / "memory.peak")),
        "unit_oom_kill": number(events.get("oom_kill")),
        "unit_processes": UNAVAILABLE if procs is None else str(len(procs.split())),
        "host_memory_available": kibibytes(host.get("MemAvailable")),
        "host_swap_used": swap_used(host),
    }


def read(path):
    try:
        with path.open("rb") as stream:
            return stream.read(READ_BYTES).decode()
    except (OSError, ValueError):
        return None


def fields(text, separator):
    """A `name<separator>value` file's lines as a mapping, the value stripped."""
    pairs = (line.split(separator, 1) for line in (text or "").split("\n") if separator in line)
    return {name.strip(): value.strip() for name, value in pairs}


def number(text):
    value = text.strip() if isinstance(text, str) else ""
    return value if NUMBER.fullmatch(value) else UNAVAILABLE


def kibibytes(text):
    """A meminfo value, which the kernel writes in kB, as bytes."""
    found = number((text or "").removesuffix("kB"))
    return found if found == UNAVAILABLE else str(int(found) * 1024)


def swap_used(host):
    total, free = kibibytes(host.get("SwapTotal")), kibibytes(host.get("SwapFree"))
    if UNAVAILABLE in (total, free):
        return UNAVAILABLE
    return str(max(int(total) - int(free), 0))

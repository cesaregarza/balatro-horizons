"""The game's memory and the host's as decisions go by, kept privately in the episode, so a
run whose game process goes away shows how memory stood before it did.

Only a Linux worker's game has a unit of its own: the Linux bridge starts each launch with
`systemd-run` as `bh-game-<instance>.service`, which systemd places under `system.slice`.
The harness runs as root there, so it reads that unit's cgroup files and the host's memory
counts directly, with no command and no call to the game. The cgroup's own `memory.peak`
sits beside systemd's figure for the same unit, and its process count shows whether the
game's processes are in that cgroup at all. Every value is a whole number or unavailable.

None of it is on a decision's path. The sampler starts with play, before the first
decision, and a decision hands it its number without waiting; a full queue drops the
sample. It writes in batches, with no sync per decision. At the episode's end it is told
to stop and waited for only briefly, and any failure leaves a gap, never a stopped game.
"""

import json
import os
import queue
import re
import threading
import time
from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")
SLICE = "system.slice"
MEMINFO = Path("/proc/meminfo")
READ_BYTES = 64 * 1024
NUMBER = re.compile(r"[0-9]{1,20}")
UNAVAILABLE = "unavailable"
# The episode's file of samples, one JSON object per line, in an owner-only folder of the
# store beside the episode's own folders, never in them: a cloud worker packs the episode's
# folders as its result and adds this file only as an optional diagnostic.
DIAGNOSTICS = "diagnostics"
SAMPLES = "game-memory.jsonl"
# Decisions waiting for a sample; one more is dropped rather than waited for.
WAITING = 4
# Samples written together, and the most one episode keeps (about 1 MiB).
BATCH = 16
SAMPLES_KEPT = 4096
POLL_SECONDS = 0.1
# How long the episode's end waits for the last samples to be written; what is still
# waiting then is a gap.
CLOSE_SECONDS = 0.25


def linux(game):
    """Whether the game runs on a Linux worker, the only kind whose game has a unit."""
    return getattr(getattr(game, "environment", None), "platform", None) == "linux"


def unit_instance(game):
    """The instance of the Linux unit the game runs in, the only kind sampled, or None."""
    instance = getattr(getattr(game, "bridge", None), "instance_id", None)
    return instance if linux(game) and isinstance(instance, str) else None


def sample(game, cgroup_root=CGROUP_ROOT, meminfo=MEMINFO):
    """The game unit's memory, its out-of-memory kills and its process count, and the
    host's available memory and swap in use, in bytes; None for a game with no unit."""
    instance = unit_instance(game)
    if instance is None:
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


class Sampler:
    """Samples taken off the decision path and appended to the episode's private file."""

    def __init__(self, root, episode, game):
        folder = root / DIAGNOSTICS / episode
        for made in (folder.parent, folder):
            made.mkdir(mode=0o700, exist_ok=True)
        self.path, self.game = folder / SAMPLES, game
        self.waiting = queue.Queue(WAITING)
        self.stopping = threading.Event()
        self.batch, self.kept, self.dropped, self.gaps = [], 0, 0, 0
        self.thread = threading.Thread(target=self._run, name="game-memory", daemon=True)
        self.thread.start()

    def offer(self, decision):
        """Hand a decision over without waiting; with the queue full, its sample is dropped."""
        try:
            self.waiting.put_nowait(decision)
        except queue.Full:
            self.dropped += 1

    def close(self, timeout=None):
        """Tell the sampler to finish what is waiting and write it, waiting at most
        `timeout`; it runs on as a daemon thread, so a stuck write never holds the end."""
        self.stopping.set()
        self.thread.join(CLOSE_SECONDS if timeout is None else timeout)

    def _run(self):
        while not (self.stopping.is_set() and self.waiting.empty()):
            try:
                decision = self.waiting.get(timeout=POLL_SECONDS)
            except queue.Empty:
                continue
            self._take(decision)
        self._write()

    def _take(self, decision):
        try:
            found = sample(self.game)
            if found is None or self.kept >= SAMPLES_KEPT:
                return
            self.batch.append({"decision": decision, "at_ms": int(time.time() * 1000), **found})
            self.kept += 1
            if len(self.batch) >= BATCH:
                self._write()
        except Exception:
            self.gaps += 1

    def _write(self):
        """Append the batch, owner-only and never through a link, with no sync."""
        lines, self.batch = self.batch, []
        if not lines:
            return
        try:
            text = "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
            with os.fdopen(os.open(self.path, flags, 0o600), "w") as stream:
                stream.write(text)
        except Exception:
            self.gaps += len(lines)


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

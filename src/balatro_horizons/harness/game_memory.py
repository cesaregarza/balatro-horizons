"""The game's memory and the host's as decisions go by, kept privately in the episode, so a
run whose game process goes away shows how memory stood before it did.

Only a Linux worker's game has a unit of its own: the Linux bridge starts each launch with
`systemd-run` as `bh-game-<instance>.service`, which systemd places under `system.slice`.
The harness runs as root there, so it reads that unit's cgroup files and the host's memory
counts directly, with no command and no call to the game. The cgroup's own `memory.peak`
sits beside systemd's figure for the same unit, and its process count shows whether the
game's processes are in that cgroup at all. Every value is a whole number or unavailable,
except a mapping's placement and a map collection's reason, which are words.

Each sample also splits the unit's memory by kind, from its `memory.stat`, and by process,
from each listed process's `status`, so a unit that grows shows whether a process's heap,
its mapped files or shared memory grew. The kernel counts shared memory inside `file`, so
the two are not to be added. A process is named by its kernel name alone, never by its
command line, which can carry paths and arguments.

For the game process alone, each sample also reads its memory maps, to tell where its own
memory sits. From `smaps_rollup` come its resident, anonymous, private dirty, huge-page
and swapped totals. From `smaps` come its mappings that hold anonymous pages: their count
and total, and the five largest with their sizes. The game's LuaJIT keeps every Lua object
below 2 GiB, so each mapping is placed below, across or above that line as a whole:
`smaps` gives a mapping's anonymous bytes but not where in the mapping they sit, so these
are classifications of whole mappings, not byte locations. No path, address or mapping
name is kept.

Under Wine the process holds thousands of mappings, and a kernel read can't be
interrupted, so the maps are read in a thread of their own, one collection at a time, and
no sample waits for one. A sample takes the result of a collection that finished since
the last sample, so the maps lag by one sample. While a collection runs, a sample's maps
are unavailable, with the reason `in_flight`, or `timeout` once it has run past its
timeout; no other collection starts until it ends, and the episode's end never waits for
it, so a stuck read costs the maps and nothing else. Each result records when its
collection started and how long it took. A recovery can restart the game in a new unit
while the collector carries on, so each collection remembers, in memory only, the unit
instance and process it reads. A result is taken only by a sample of that same game; one
for an earlier game is thrown away, and that sample's maps read `target_changed`.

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
PROC_ROOT = Path("/proc")
# The unit's memory by kind; `file` includes `shmem`.
STAT_KINDS = ("anon", "file", "shmem", "file_mapped")
# Each process's resident memory, from its status: the total and its three parts.
STATUS_SIZES = {"vm_rss": "VmRSS", "rss_anon": "RssAnon", "rss_file": "RssFile",
                "rss_shmem": "RssShmem"}
# The game process's totals, from its `smaps_rollup`.
ROLLUP_SIZES = {"rss": "Rss", "anonymous": "Anonymous", "private_dirty": "Private_Dirty",
                "anon_huge_pages": "AnonHugePages", "swap": "Swap"}
# The address below which the game's LuaJIT 2.0 places every Lua object.
LUA_HEAP_END = 1 << 31
# The largest anonymous mappings kept per sample.
MAPPINGS_KEPT = 5
# Where a whole mapping lies against the Lua heap's end.
PLACEMENTS = ("below", "crossing", "above")
# The most of the game process's `smaps` one collection reads; past it, its mappings are
# unavailable.
MAPS_BYTES = 32 << 20
# A collection still running is reported `in_flight` until it is this old, then `timeout`.
MAPS_SECONDS = 2.0
IN_FLIGHT, TIMEOUT = "in_flight", "timeout"
# A finished collection made for a game other than the one sampled now, as after a restart.
TARGET_CHANGED = "target_changed"
# A mapping's first line starts with its address range.
MAPPING = re.compile(r"([0-9a-f]+)-([0-9a-f]+) ")
# The most processes read per sample, and the most names kept, the largest first.
PROCESSES_READ = 256
PROCESS_NAMES_KEPT = 32
PID = re.compile(r"[1-9][0-9]{0,9}")
# A kernel process name, cut to its 15 characters; any other character reads as `_`.
NAME_CHARACTER = re.compile(r"[^A-Za-z0-9._:+-]")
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
# Samples written together, and the most one episode keeps (about 12 MiB with its
# processes and the game process's maps).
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


def sample(game, cgroup_root=CGROUP_ROOT, meminfo=MEMINFO, proc_root=PROC_ROOT, maps=None):
    """The game unit's memory, by kind and by process, its out-of-memory kills and its
    process count, the game process's maps from `maps`, the episode's collector, and the
    host's available memory and swap in use, in bytes; None for a game with no unit."""
    instance = unit_instance(game)
    if instance is None:
        return None
    from balatro_horizons.game.linux_bridge import unit_name


    group = cgroup_root / SLICE / f"{unit_name(instance)}.service"
    events = fields(read(group / "memory.events"), " ")
    procs = read(group / "cgroup.procs")
    host = fields(read(meminfo), ":")
    stat = fields(read(group / "memory.stat"), " ")
    statuses = None if procs is None else listed_statuses(procs, proc_root)
    return {
        "unit_memory_current": number(read(group / "memory.current")),
        "unit_memory_peak": number(read(group / "memory.peak")),
        "unit_oom_kill": number(events.get("oom_kill")),
        "unit_processes": UNAVAILABLE if procs is None else str(len(procs.split())),
        "host_memory_available": kibibytes(host.get("MemAvailable")),
        "host_swap_used": swap_used(host),
        **{f"unit_memory_{kind}": number(stat.get(kind)) for kind in STAT_KINDS},
        **unit_processes(statuses),
        "game_process_maps": game_process_maps(statuses, proc_root, instance,
                                               MapCollector() if maps is None else maps),
    }


def listed_statuses(procs, proc_root):
    """Each listed process's id and status fields, read once; a process gone before its
    status could be read has no fields."""
    return [(pid, fields(read(proc_root / pid / "status"), ":"))
            for pid in [pid for pid in procs.split() if PID.fullmatch(pid)][:PROCESSES_READ]]


def unit_processes(statuses):
    """Each process name's count and resident memory, summed over its processes, and how
    many listed processes were gone before their status could be read. A process can exit
    at any point after the listing, so a status that can't be read is counted, not an
    error."""
    if statuses is None:
        return {"unit_process_memory": UNAVAILABLE, "unit_processes_vanished": UNAVAILABLE}
    totals, vanished = {}, 0
    for _, status in statuses:
        if "Name" not in status:
            vanished += 1
            continue
        name = process_name(status)
        found = totals.setdefault(name, {"count": 0} | dict.fromkeys(STATUS_SIZES, 0))
        found["count"] += 1
        for key, field in STATUS_SIZES.items():
            size = kibibytes(status.get(field))
            # One unreadable size leaves that name's total unavailable.
            found[key] = UNAVAILABLE if UNAVAILABLE in (size, found[key]) else (
                found[key] + int(size))
    largest = sorted(totals.items(), key=lambda item: -resident(item[1]))[:PROCESS_NAMES_KEPT]
    return {"unit_process_memory": {name: {key: str(value) for key, value in found.items()}
                                    for name, found in largest},
            "unit_processes_vanished": str(vanished)}


def resident(found):
    return found["vm_rss"] if isinstance(found["vm_rss"], int) else -1


def process_name(status):
    """A process's kernel name, cut to its 15 characters, any other character read as `_`."""
    return NAME_CHARACTER.sub("_", status["Name"])[:15]


def game_process_maps(statuses, proc_root, instance, maps):
    """The game process's maps, as `maps` collects them for this unit instance and process,
    or unavailable when the unit lists no process of the game's name. The first such
    process is read."""
    from balatro_horizons.game.environment import GAME_EXECUTABLE

    game = GAME_EXECUTABLE[:15]
    pid = next((pid for pid, status in statuses or ()
                if "Name" in status and process_name(status) == game), None)
    return UNAVAILABLE if pid is None else maps.take(instance, proc_root / pid)


class Collection:
    """One collection of a process's maps: the unit instance and process it reads, kept in
    memory only and never in a sample, and when it started, by the wall clock for the
    record and by the monotonic clock for its age."""

    def __init__(self, target, started_ms, began):
        self.target, self.started_ms, self.began = target, started_ms, began

    def timing(self, milliseconds=UNAVAILABLE):
        return {"started_at_ms": str(self.started_ms), "milliseconds": milliseconds}

    def pending(self, now):
        """The maps of a sample taken while this collection runs: all unavailable, for
        `in_flight` while it is young and `timeout` once it is older than the timeout."""
        return unread(TIMEOUT if now - self.began >= MAPS_SECONDS else IN_FLIGHT,
                      self.timing())


def unread(reason, timing):
    return {**dict.fromkeys(ROLLUP_SIZES, UNAVAILABLE), "anonymous_mappings": UNAVAILABLE,
            "reason": reason, "collection": timing}


class MapCollector:
    """The game process's maps, read in a thread of their own, at most one collection in
    flight. No sample waits for it: each takes the result a collection finished since the
    last one, or, with none ready, the running collection's `pending` maps, and starts a
    collection when none is running. A result so lags its sample by one; its start time
    places it. A result is taken only by a sample of the unit instance and process it was
    collected for: after a restart, a result for the earlier game is thrown away as
    `target_changed`, and a collection still running for it holds the new game's samples
    to `in_flight` until it ends."""

    def __init__(self, wall=time.time, clock=time.monotonic):
        self.wall, self.clock = wall, clock
        self.lock = threading.Lock()
        self.in_flight = self.ready = None

    def take(self, instance, process):
        target = (instance, process)
        with self.lock:
            ready, self.ready = self.ready, None
            running = self.in_flight
            if running is None:
                running = self.in_flight = Collection(target, int(self.wall() * 1000),
                                                      self.clock())
                threading.Thread(target=self._collect, args=(running, process),
                                 name="game-memory-maps", daemon=True).start()
        if ready is None:
            return running.pending(self.clock())
        collection, found = ready
        if collection.target != target:
            return unread(TARGET_CHANGED, collection.timing(found["collection"]["milliseconds"]))
        return found

    def _collect(self, collection, process):
        try:
            found = process_maps(process)
        except Exception:
            found = {**dict.fromkeys(ROLLUP_SIZES, UNAVAILABLE),
                     "anonymous_mappings": UNAVAILABLE}
        took = round((self.clock() - collection.began) * 1000)
        with self.lock:
            self.ready = collection, found | {"collection": collection.timing(str(max(took, 0)))}
            self.in_flight = None


def process_maps(process):
    """A process's totals from its `smaps_rollup` and its anonymous mappings from `smaps`,
    each unavailable on its own when it can't be read."""
    rollup = fields(read(process / "smaps_rollup"), ":")
    return {**{key: kibibytes(rollup.get(field)) for key, field in ROLLUP_SIZES.items()},
            "anonymous_mappings": anonymous_mappings(process / "smaps")}


def anonymous_mappings(path):
    """The mappings in `smaps` that hold anonymous pages, in bytes: their count and total,
    the totals of those lying wholly below, across and wholly above the Lua heap's end, and
    the largest few, each with its size and the same placement. Unavailable for a read
    that fails, reads empty, as an exited process's does, or passes its size bound."""
    taken, mappings = 0, []
    try:
        with path.open("rb") as stream:
            for line in stream:
                taken += len(line)
                if taken > MAPS_BYTES:
                    return UNAVAILABLE
                mappings = read_mapping_line(line.decode(), mappings)
    except (OSError, ValueError):
        return UNAVAILABLE
    if not mappings:
        return UNAVAILABLE
    anonymous = [found for found in mappings if found["anonymous"]]
    totals = {f"{placement}_2gib": str(sum(found["anonymous"] for found in anonymous
                                           if found["placement"] == placement))
              for placement in PLACEMENTS}
    largest = sorted(anonymous, key=lambda found: -found["anonymous"])[:MAPPINGS_KEPT]
    return {"count": str(len(anonymous)),
            "total": str(sum(found["anonymous"] for found in anonymous)), **totals,
            "largest": [{"size": str(found["size"]), "anonymous": str(found["anonymous"]),
                         "placement": found["placement"]} for found in largest]}


def placement(start, end):
    """Where a whole mapping lies against the Lua heap's end."""
    if end <= LUA_HEAP_END:
        return "below"
    return "above" if start >= LUA_HEAP_END else "crossing"


def read_mapping_line(line, mappings):
    """One line of `smaps`: a range starts a mapping, kept only as its placement, and its
    `Size` and `Anonymous` lines give its sizes. A size the kernel did not write as a
    number makes the whole read unavailable."""
    head = MAPPING.match(line)
    if head:
        mappings.append({"placement": placement(int(head[1], 16), int(head[2], 16)),
                         "size": 0, "anonymous": 0})
        return mappings
    name, separator, value = line.partition(":")
    if separator and mappings and name in ("Size", "Anonymous"):
        size = kibibytes(value.strip())
        if size == UNAVAILABLE:
            raise ValueError(name)
        mappings[-1][name.lower()] = int(size)
    return mappings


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
        self.maps = MapCollector()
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
            found = sample(self.game, maps=self.maps)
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

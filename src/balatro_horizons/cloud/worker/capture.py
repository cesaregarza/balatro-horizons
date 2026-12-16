"""What a play game keeps of how its game process ran, privately in its own episode, so a
game that ends because the process went away can be explained after the worker is gone.

The worker's cleanup deletes the game's request ledger and its Lovely log, and the worker
itself is torn down, so both are copied into the episode's private folder before the store
is packed: the ledger's tail and the log's tail, each bounded. Beside them goes one record:
- how the host stood as the episode began: the game's order on this worker, available
  memory, swap in use, bytes used on the shared-memory and temporary filesystems, and each
  process name's count and resident memory, the largest first;
- how the game's own unit ended, from systemd's journal records about it: when a stop job
  began, when its main process exited and how, whether the out-of-memory killer struck,
  and when the stop job finished, each time in microseconds since the epoch. A stop job
  that began before the main process exited means something stopped the unit; one that
  began after means the process ended first.
- what was kept of the ledger and the log, and whether each was cut to its bound.

These files go only into the private folder, which the import keeps in the run's store and
nothing else reads: never the status file, the public journal or the agent. A seeded
game's ledger names its seed, as its private manifest already does. Nothing here can fail
or change the game: each part that cannot be read is recorded as unavailable.

The worker loads this file by its path for a play job and hands it the worker and the
worker's module. It uses only the standard library and imports nothing from the
controller's package.
"""

import json
import mmap
import os
import re
import stat

RECORD = "game-capture.json"
LEDGER_COPY = "game-request-ledger.txt"
LOG_COPY = "game-log-tail.txt"
LEDGER_BYTES = 1024 * 1024
PROCESS_NAMES_KEPT = 32
PROCESS_SCAN = 4096
PID = re.compile(r"[1-9][0-9]{0,9}")
# A kernel process name, cut to its 15 characters; any other character reads as `_`.
NAME_CHARACTER = re.compile(r"[^A-Za-z0-9._:+-]")
NUMBER = re.compile(r"[0-9]{1,20}")
EPISODE = re.compile(r"[0-9a-f]{32}")
UNAVAILABLE = "unavailable"
NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
# systemd's catalog IDs for a unit's stop job beginning and finishing; the out-of-memory
# kill's is the diagnostics' own. A process's exit is the record that carries EXIT_CODE.
STOP_BEGAN = "de5b426a63be47a7b6ac3eaac82e2f6f"
STOP_FINISHED = "9d1aaa27d60140bd96365438aad20286"


class Capture:
    def __init__(self, worker, base):
        self.worker = worker
        self.base = base
        self.diagnostics = base.load_beside("diagnostics")
        self.host = None
        self.began_us = None

    def start(self):
        """How the host stands as the episode begins, before the game launches."""
        self.began_us = int(self.worker.clock().timestamp() * 1_000_000)
        self.host = self.base.guarded("capture.host", host_state, self.worker.layout,
                                      fallback=UNAVAILABLE)

    def keep(self, store):
        """Write the copies and the record into the store's one episode, if it has one."""
        folder = episode_folder(store)
        if folder is None:
            return
        guarded, game = self.base.guarded, self.worker.layout.game
        ledger = guarded("capture.ledger", self.copy_ledger, game, folder, fallback=UNAVAILABLE)
        log = guarded("capture.log", self.copy_log, game, folder, fallback=UNAVAILABLE)
        record = {"host_start": self.host or UNAVAILABLE,
                  "unit_end": guarded("capture.unit", self.unit_end, fallback=UNAVAILABLE),
                  "request_ledger": ledger, "game_log": log}
        guarded("capture.record", write_new, folder / RECORD,
                (json.dumps(record, sort_keys=True) + "\n").encode())

    def copy_ledger(self, game, folder):
        """The ledger's tail, or the previous copy's while the dispatcher has it aside."""
        for name in (self.diagnostics.REQUEST_LEDGER, self.diagnostics.PREVIOUS_LEDGER):
            found = read_regular_tail(game / name, LEDGER_BYTES)
            if found is not None:
                return kept(folder / LEDGER_COPY, *found)
        return "none"

    def copy_log(self, game, folder):
        found = self.diagnostics.newest_log_tail(game, self.base)
        return found if isinstance(found, str) else kept(folder / LOG_COPY, *found)

    def unit_end(self):
        """How the newest game unit started since this episode began ended, from systemd's
        records about it; none when the bridge started no unit in that time."""
        output = self.worker.diagnostics.unit_read(self.diagnostics.BRIDGE_JOURNAL)
        records = self.diagnostics.journal_records(output)
        if records is None:
            return UNAVAILABLE
        units = {}
        for record in records:
            name, at = record.get("UNIT"), microseconds(record.get("__REALTIME_TIMESTAMP"))
            if isinstance(name, str) and self.diagnostics.BRIDGE_UNIT.fullmatch(name) and at:
                units.setdefault(name, []).append((at, record))
        ours = [found for found in units.values() if found[0][0] >= self.began_us]
        return self.ending(ours[-1]) if ours else "none"

    def ending(self, records):
        """The first time each kind of the unit's records gives, how its main process
        first exited, and whether its stop job began before that exit."""
        def first(message):
            return next((at for at, record in records
                         if record.get("MESSAGE_ID") == message), None)
        exit_at, exit_record = next(((at, record) for at, record in records
                                     if record.get("EXIT_CODE")), (None, {}))
        code, status = exit_record.get("EXIT_CODE"), exit_record.get("EXIT_STATUS")
        stop_at = first(STOP_BEGAN)
        return {"stop_began_at": stop_at or "none", "process_exited_at": exit_at or "none",
                "main": f"{code}/{status}" if code in ("exited", "killed", "dumped")
                and NUMBER.fullmatch(str(status)) else "none",
                "out_of_memory_at": first(self.diagnostics.OOM_KILLED) or "none",
                "stop_finished_at": first(STOP_FINISHED) or "none",
                "stop_before_exit": "unknown" if None in (stop_at, exit_at)
                else "yes" if stop_at <= exit_at else "no"}


def microseconds(value):
    return int(value) if isinstance(value, str) and NUMBER.fullmatch(value) else None


def host_state(layout):
    """The game's order on this worker and the host's memory, swap, shared memory,
    temporary files and processes, as numbers."""
    host = fields(read_small(layout.meminfo))
    games = sum(1 for entry in os.scandir(layout.games) if entry.is_dir(follow_symlinks=False))
    return {"order_on_worker": games,
            "memory_available": kibibytes(host.get("MemAvailable")),
            "swap_used": swap_used(host),
            "shared_memory_used": used(layout.shared_memory),
            "temporary_filesystem_used": used(layout.temporary),
            **processes(layout.proc_root)}


def processes(root):
    """How many processes run, and for the names holding the most resident memory, each
    name's count and resident bytes."""
    page = mmap.PAGESIZE
    totals, count = {}, 0
    with os.scandir(root) as entries:
        for entry in entries:
            if count >= PROCESS_SCAN or not PID.fullmatch(entry.name):
                continue
            count += 1
            name = NAME_CHARACTER.sub("_", (read_small(root / entry.name / "comm") or "?")
                                      .strip()[:15]) or "?"
            pages = (read_small(root / entry.name / "statm") or "").split()
            resident = int(pages[1]) * page if len(pages) > 1 and pages[1].isdigit() else 0
            found = totals.setdefault(name, [0, 0])
            found[0] += 1
            found[1] += resident
    largest = sorted(totals.items(), key=lambda item: -item[1][1])[:PROCESS_NAMES_KEPT]
    return {"process_count": count,
            "processes": {name: {"count": n, "resident": b} for name, (n, b) in largest}}


def used(path):
    """The bytes in use on the filesystem holding `path`."""
    found = os.statvfs(path)
    return (found.f_blocks - found.f_bfree) * found.f_frsize


def fields(text):
    pairs = (line.split(":", 1) for line in (text or "").split("\n") if ":" in line)
    return {name.strip(): value.strip() for name, value in pairs}


def kibibytes(text):
    value = (text or "").removesuffix("kB").strip()
    return int(value) * 1024 if NUMBER.fullmatch(value) else UNAVAILABLE


def swap_used(host):
    total, free = kibibytes(host.get("SwapTotal")), kibibytes(host.get("SwapFree"))
    return UNAVAILABLE if UNAVAILABLE in (total, free) else max(total - free, 0)


def episode_folder(store):
    """The store's one private episode folder, or None without exactly one, or with a link."""
    private = store / "private_runs"
    try:
        names = [name for name in os.listdir(private) if EPISODE.fullmatch(name)]
    except OSError:
        return None
    folder = private / names[0] if len(names) == 1 else None
    return folder if folder and folder.is_dir() and not folder.is_symlink() else None


def read_regular_tail(path, limit):
    """A regular file's tail and whether it was cut, never through a link; None without one."""
    try:
        descriptor = os.open(path, NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("not a regular file")
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(size - limit, 0))
        return stream.read(limit), size > limit


def kept(path, data, cut):
    write_new(path, data)
    return {"bytes": len(data), "cut": "yes" if cut else "no"}


def write_new(path, data):
    """Root-only bytes in a new file; nothing is written through a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(data)


def read_small(path):
    try:
        with open(path, "rb") as stream:
            return stream.read(4096).decode(errors="replace")
    except OSError:
        return None

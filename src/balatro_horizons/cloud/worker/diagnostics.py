"""What a failure in the battery or the episode leaves for the controller: how the Linux
bridge's game units stood, how large the game's request ledger grew, and the game's own log.

The worker loads this file by its path, as it loads its stages, and hands it the worker
and the worker's module: the diagnostics run read-only commands through the worker's
machine and read its layout. It uses only the standard library and imports nothing from
the controller's package.
"""

import json
import os
import re
import stat

UNIT_READ_SECONDS = 20
# Only the fields the worker parses: a record's text never leaves the journal.
JOURNAL_FIELDS = "MESSAGE_ID,EXIT_CODE,EXIT_STATUS,UNIT_RESULT"
# The Linux bridge runs each game in its own unit, named for its instance. systemd's own
# records about those units name each one; the games' output does not.
BRIDGE_UNIT = re.compile(r"bh-game-[0-9a-f]{32}\.service")
BRIDGE_JOURNAL = ("journalctl", "--unit=bh-game-*.service", "--identifier=systemd",
                  "--output=json", "--lines=200", "--quiet",
                  f"--output-fields={JOURNAL_FIELDS},UNIT", "--no-pager")
UNITS_REPORTED = 32
# The message IDs systemd gives a unit's records when the unit succeeds, and when the
# kernel's out-of-memory killer kills one of its processes.
UNIT_SUCCEEDED = "7ad2d189f7e94e70a38c781354912448"
OOM_KILLED = "fe6faa94e7774663a0da52717891d8ef"
UNIT_RESULT = re.compile(r"[a-z-]{1,20}")
NUMBER = re.compile(r"[0-9]{1,20}")
# An absolute cgroup path, with no part that is . or ..
CGROUP_PATH = re.compile(r"(/(?!\.\.?(?:/|$))[A-Za-z0-9_.@-]+)+")
UNAVAILABLE = "unavailable"
UNLISTED = "UNLISTED"
# A game unit's line stays within this, and the units together within the worker's tail.
UNIT_LINE_CHARS = 400
# Just before the Linux bridge stops a game's unit, it keeps what systemd knows of it in a
# root-only file under the harness, named for the unit's instance, since the stop unloads
# the unit and its cgroup. The bridge writes the values unchecked; the worker closes each
# one against the lists below. The names match the bridge's, which a test checks.
BRIDGE_PRIVATE = "private/linux-game"
STOP_SNAPSHOT = ".stop.json"
UNIT_PROPERTIES = ("LoadState", "ActiveState", "SubState", "Result", "ExecMainCode",
                   "ExecMainStatus", "MemoryPeak", "MemoryCurrent")
MEMORY_EVENTS = ("oom", "oom_kill", "max")
LOAD_STATES = frozenset({"loaded", "not-found", "bad-setting", "error", "masked", "stub",
                         "merged"})
ACTIVE_STATES = frozenset({"active", "reloading", "inactive", "failed", "activating",
                           "deactivating", "maintenance", "refreshing"})
# A service unit's substates and results, as systemd names them.
SUB_STATES = frozenset({
    "dead", "condition", "start-pre", "start", "start-post", "running", "exited", "reload",
    "reload-signal", "reload-notify", "stop", "stop-watchdog", "stop-sigterm", "stop-sigkill",
    "stop-post", "final-watchdog", "final-sigterm", "final-sigkill", "failed",
    "dead-before-auto-restart", "failed-before-auto-restart", "dead-resources-pinned",
    "auto-restart", "auto-restart-queued", "cleaning",
})
RESULTS = frozenset({"success", "protocol", "timeout", "exit-code", "signal", "core-dump",
                     "watchdog", "start-limit-hit", "resources", "oom-kill", "exec-condition"})
# systemctl shows how the main process ended as its CLD_* number; 0 while it has not.
EXEC_MAIN_CODES = {"0": "none", "1": "exited", "2": "killed", "3": "dumped"}
# The game's own log: Lovely writes one per launch under the mod directory, which the
# bridge points at the runtime's, named for the launch's local time, so the newest sorts
# last. The game's printed output, a Lua crash's stack among it, lands there.
LOVELY_LOG_DIRECTORY = ("lovely", "log")
LOVELY_LOG = re.compile(r"lovely-\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2}\.log")
# The project's dispatcher rewrites its request ledger, whole, at the runtime's top.
REQUEST_LEDGER = "request-ledger.json"


class FailureDiagnostics:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its tail and its mod directory.
        self.base = base

    def observed(self):
        """How the bridge's game units stand and how large the request ledger grew, each
        unavailable alone when collecting it fails."""
        guarded = self.base.guarded
        return {"game_units": guarded("game_units", self.bridge_units),
                "request_ledger_bytes": guarded("request_ledger_bytes", ledger_bytes,
                                                self.worker.layout.game)}

    def game_log(self):
        """The tail of the game's own log, or None when there is none."""
        return game_log_tail(self.worker.layout.game, self.base)

    def game_unit(self, unit, records):
        """One line of closed values and numbers: whether a game's unit still runs, then its
        memory while it runs, or how it ended once it has stopped, and whether its journal
        records show an out-of-memory kill. A value that cannot be read is unavailable."""
        try:
            running = "yes" if self.worker.machine.unit_active(unit) else "no"
        except self.base.StageFailed:
            running = UNAVAILABLE
        fields = {"running": running}
        # A transient unit is unloaded once it stops, so only the journal knows how it ended.
        fields |= self.unit_memory(unit) if running == "yes" else unit_end(records)
        fields["journal_oom"] = (
            "yes" if any(record.get("MESSAGE_ID") == OOM_KILLED for record in records) else "no")
        fields |= self.base.guarded("game_units.stop", self.stop_snapshot, unit,
                                    fallback={"stop": UNAVAILABLE})
        return " ".join(f"{name}={value}" for name, value in fields.items())[:UNIT_LINE_CHARS]

    def stop_snapshot(self, unit):
        """How systemd saw the unit just before the Linux bridge stopped it, each value on
        its list or UNLISTED, and unavailable where the bridge could not read it, after the
        stop attempt that took the snapshot and when, in whole seconds since the epoch.
        `stop` reads none when the bridge kept no snapshot, and unavailable when it can't be
        read."""
        instance = unit.removeprefix("bh-game-")
        path = self.worker.setup.harness / BRIDGE_PRIVATE / f"{instance}{STOP_SNAPSHOT}"
        if not path.exists():
            return {"stop": "none"}
        try:
            values = json.loads(read_small(path) or "")
        except ValueError:
            values = None
        if not isinstance(values, dict):
            return {"stop": UNAVAILABLE}
        values = {name: value for name, value in values.items() if isinstance(value, str)}
        how = values.get("ExecMainCode")
        how = UNAVAILABLE if how is None else EXEC_MAIN_CODES.get(how, UNLISTED)
        return {
            "stop.attempt": count(values.get("attempt")),
            "stop.at": count(values.get("at")),
            "stop.load": closed(values.get("LoadState"), LOAD_STATES),
            "stop.active": closed(values.get("ActiveState"), ACTIVE_STATES),
            "stop.sub": closed(values.get("SubState"), SUB_STATES),
            "stop.result": closed(values.get("Result"), RESULTS),
            "stop.main": f"{how}/{count(values.get('ExecMainStatus'))}",
            "stop.memory.peak": count(values.get("MemoryPeak")),
            "stop.memory.current": count(values.get("MemoryCurrent")),
            **{f"stop.{name}": count(values.get(name)) for name in MEMORY_EVENTS},
        }

    def bridge_units(self):
        """Each of the Linux bridge's game units the journal names, numbered in launch
        order. A unit's name holds its instance ID, so the report never shows it."""
        records = journal_records(self.unit_read(BRIDGE_JOURNAL))
        if records is None:
            return UNAVAILABLE
        units = {}
        for record in records:
            name = record.get("UNIT")
            if isinstance(name, str) and BRIDGE_UNIT.fullmatch(name):
                units.setdefault(name.removesuffix(".service"), []).append(record)
        lines = [f"unit {number}: {self.game_unit(unit, found)}" for number, (unit, found)
                 in enumerate(list(units.items())[:UNITS_REPORTED], 1)]
        return "; ".join(lines)[:self.base.TAIL_CHARS] or "none"

    def unit_read(self, command):
        """A read-only command's output, or None when it fails or cannot be decoded."""
        try:
            completed = self.worker.machine.run(list(command), timeout=UNIT_READ_SECONDS,
                                                check=False)
            return completed.stdout.decode() if completed.returncode == 0 else None
        except (self.base.StageFailed, ValueError):
            return None

    def unit_memory(self, unit):
        """The running unit's memory use and events, from the cgroup its ControlGroup names."""
        command = ("systemctl", "show", "--property=ControlGroup", "--value", f"{unit}.service")
        path = (self.unit_read(command) or "").strip()
        root = self.worker.layout.cgroup_root
        cgroup = root / path.lstrip("/") if CGROUP_PATH.fullmatch(path) else None
        files = {name: cgroup and read_small(cgroup / name)
                 for name in ("memory.peak", "memory.current", "memory.events")}
        events = dict(line.split(" ", 1) for line in (files["memory.events"] or "").split("\n")
                      if " " in line)
        return {"memory.peak": number(files["memory.peak"]),
                "memory.current": number(files["memory.current"]),
                **{name: number(events.get(name)) for name in ("oom", "oom_kill", "max")}}


def unit_end(records):
    """How the unit's main process ended and its result, from the latest records giving them."""
    end = {"main": UNAVAILABLE, "result": UNAVAILABLE}
    for record in records or ():
        code, status = record.get("EXIT_CODE"), number(record.get("EXIT_STATUS"))
        if code in ("exited", "killed", "dumped") and status != UNAVAILABLE:
            end["main"] = f"{code}/{status}"
        result = record.get("UNIT_RESULT")
        if isinstance(result, str) and UNIT_RESULT.fullmatch(result):
            end["result"] = result
        elif record.get("MESSAGE_ID") == UNIT_SUCCEEDED:
            end["result"] = "success"
    return end


def journal_records(output):
    """The records in journalctl's JSON output; None without output, or if a line is not one."""
    try:
        records = [json.loads(line) for line in (output or "").split("\n") if line]
    except ValueError:
        return None
    return records if output is not None and all(isinstance(r, dict) for r in records) else None


def read_small(path):
    """The start of a small file such as a cgroup's, or None if it cannot be read."""
    try:
        with path.open("rb") as stream:
            return stream.read(4096).decode()
    except (OSError, ValueError):
        return None


def number(text):
    value = text.strip() if isinstance(text, str) else ""
    return value if NUMBER.fullmatch(value) else UNAVAILABLE


def game_log_tail(game, base):
    """The tail of the newest Lovely log under the runtime, or None when there is none or it
    can't be read. The run user owns each folder on the way, so the worker, as root, opens
    every part without following a link and reads only a regular file."""
    folder = None
    nofollow = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        folder = os.open(game, nofollow | os.O_DIRECTORY)
        for part in (base.MOD_DIRECTORY, *LOVELY_LOG_DIRECTORY):
            inner = os.open(part, nofollow | os.O_DIRECTORY, dir_fd=folder)
            os.close(folder)
            folder = inner
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries if LOVELY_LOG.fullmatch(entry.name))
        if not names:
            return None
        descriptor = os.open(names[-1], nofollow | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            return base.stream_tail(stream)
    except OSError:
        return None
    finally:
        if folder is not None:
            os.close(folder)


def ledger_bytes(game):
    """The request ledger's size as a number, none when the game never wrote one, and
    unavailable when it can't be read or isn't a regular file."""
    try:
        status = os.lstat(game / REQUEST_LEDGER)
    except FileNotFoundError:
        return "none"
    except OSError:
        return UNAVAILABLE
    return str(status.st_size) if stat.S_ISREG(status.st_mode) else UNAVAILABLE


def closed(value, allowed):
    """A value on its list as it is, any other UNLISTED, and a missing one unavailable."""
    if value is None:
        return UNAVAILABLE
    return value if value in allowed else UNLISTED


def count(value):
    """A bounded whole number as it is, any other value UNLISTED, a missing one unavailable."""
    if value is None:
        return UNAVAILABLE
    return value if NUMBER.fullmatch(value) else UNLISTED

"""What a failure in the battery or the episode leaves for the controller: how the Linux
bridge's game units stood, how large the game's request ledger grew, and the game's own log.

The worker loads this file by its path, as it loads its stages, and hands it the worker
and the worker's module: the diagnostics run read-only commands through the worker's
machine and read its layout. It uses only the standard library and imports nothing from
the controller's package.
"""

import itertools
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
# The game's own output. The bridge's unit sets no output of its own, so systemd sends the
# game's standard output and error to the journal, which stamps each record with the unit's
# name. Matching that field leaves out systemd's own records about the unit. Only the newest
# unit is read: its counts go with the game log, which is the newest launch's too. The read
# takes its newest entries first, as text only, so a read cut at its byte cap keeps the
# latest, and it stops at its entry, byte and time caps.
GAME_OUTPUT_ENTRIES = 2000
GAME_OUTPUT_BYTES = 256 * 1024
GAME_OUTPUT_SECONDS = 5
# Lines counted in that output, each by a fixed part of its text. A line may hold more than
# one, as Wine's debugger's `Unhandled exception: page fault` does.
GAME_OUTPUT_MARKERS = (
    # LuaJIT's default panic handler, for an error no protected call caught (inferred).
    ("panic", "PANIC: unprotected error"),
    # Lua's and LuaJIT's message for a failed allocation (inferred).
    ("no_memory", "not enough memory"),
    # Wine's reports of an exception nothing handled: its general form, and those for a page
    # fault, a stack overflow and an illegal instruction (inferred).
    ("unhandled_exception", "Unhandled exception"),
    ("page_fault", "Unhandled page fault"),
    ("stack_overflow", "Unhandled stack overflow"),
    ("illegal_instruction", "Unhandled illegal instruction"),
)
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
# It holds a line whose values are each at their widest likely size; a test checks that.
UNIT_LINE_CHARS = 440
# Just before the Linux bridge stops a game's unit, it keeps what systemd knows of it in a
# root-only file under the harness, named for the unit's instance, since the stop unloads
# the unit and its cgroup. The bridge writes the values unchecked; the worker closes each
# one against the lists below. The names match the bridge's, which a test checks.
BRIDGE_PRIVATE = "private/linux-game"
STOP_SNAPSHOT = ".stop.json"
UNIT_PROPERTIES = ("LoadState", "ActiveState", "SubState", "Result", "ExecMainCode",
                   "ExecMainStatus", "MemoryPeak", "MemoryCurrent")
MEMORY_EVENTS = ("oom", "oom_kill", "max")
# The unit's processes at the probe: the bridge keeps the cgroup's count and the kernel's
# names, cut to 15 characters, for the first 64 of them. Each name on this list is counted,
# and every other name as other. The game's executable, as Wine names its process
# (inferred; Balatro.exe is under the cut), and Wine's server (inferred); umu-run, the
# command the bridge's unit runs, named for its script (inferred); and pv-adverb, the
# runtime's wrapper, which the pinned umu finds by that process name.
PROCESS_VALUES = ("procs", "comms")
PROCESS_NAMES = ("Balatro.exe", "wineserver", "umu-run", "pv-adverb")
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
# last. The game's printed output, a Lua crash's stack among it, lands there. The run user
# owns the folder, so its scan stops after this many entries, far more than a run's
# launches, and past them the log reads too_many rather than sorting an unbounded list.
LOVELY_LOG_DIRECTORY = ("lovely", "log")
LOVELY_LOG = re.compile(r"lovely-\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2}\.log")
LOG_SCAN_ENTRIES = 1024
TOO_MANY = "too_many"
# Only the summary's closed values leave the worker, so its tail can be longer than the
# worker's own: after a crash, SMODS prints the error line, then a stack traceback that
# lists each frame's locals, which can run well past a few kilobytes.
GAME_LOG_TAIL_BYTES = 256 * 1024
NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
# Lovely writes each record as `<LEVEL> - <text>`, the game's printed output as
# `INFO - [G] <text>`, and a record's later lines with no prefix. Lovely's logger keeps
# INFO and above, but each level the log crate names is counted.
LOVELY_LEVELS = ("error", "warn", "info", "debug", "trace")
LOVELY_RECORD = re.compile(r"(ERROR|WARN|INFO|DEBUG|TRACE) - ")
GAME_RECORD = re.compile(r"(?:ERROR|WARN|INFO|DEBUG|TRACE) - \[G\] ")
# SMODS's logger prints `<date> <time> :: <LEVEL> :: <logger> :: <message>`, padding INFO
# and WARN to five letters, and Lovely files that printed line as INFO. Such a line is
# counted at the logger's level, which adds FATAL to Lovely's.
SMODS_RECORD = re.compile(r"(?:ERROR|WARN|INFO|DEBUG|TRACE) - \[G\] \d{4}-\d\d-\d\d "
                          r"\d\d:\d\d:\d\d :: (FATAL|ERROR|WARN |INFO |DEBUG|TRACE) :: ")
COUNTED_LEVELS = ("fatal", *LOVELY_LEVELS)
# Lines counted by what they hold, each by a fixed part of its text. The pinned bot mod logs
# an endpoint that raised as `<method>: <error>` under BB.EXEC, and a reply it could not
# encode, which it then never sends, under BB.SERVER; Lua and LuaJIT report a failed
# allocation as `not enough memory`; the project's dispatcher warns when a ledger write
# fails.
MARKERS = (
    ("bb_exec", " :: ERROR :: BB.EXEC :: "),
    ("encode_failed", " :: DEBUG :: BB.SERVER :: Failed to encode response: "),
    ("no_memory", "not enough memory"),
    ("ledger_write", " :: WARN  :: BH.LEDGER :: request ledger write failed: "),
)
# SMODS's crash handler prints `Oops! The game crashed`, then the error on the next line,
# through its logger (`<time> :: ERROR :: StackTrace :: <message>`) or, before its logger
# loads, through a bare print.
CRASH_MARKER = re.compile(r"INFO - \[G\] (?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d :: ERROR :: "
                          r"StackTrace :: )?Oops! The game crashed")
# Where a Lua error was raised, as the error's text starts: the chunk's short name, then
# the line. SMODS names a mod's file `[SMODS <mod> "<path>"]`, its own `[SMODS _ "<path>"]`,
# and Lovely a module `[lovely <name> "<path>"]`; the game's own files go by their path.
LOCATED = re.compile(r'(?:\[(SMODS|lovely) ([^\s"\]]{1,64}) "([^"\]]{1,128})"\]'
                     r"|([A-Za-z0-9_./-]{1,128})):([0-9]+): ")
LINE_NUMBER = re.compile(r"[1-9][0-9]{0,6}")
# Lua's and LuaJIT's runtime errors, by how each message starts, and the form reported.
ERROR_FORMS = (
    ("attempt to index", "index"),
    ("attempt to call", "call"),
    ("attempt to compare", "compare"),
    ("attempt to perform arithmetic on", "arithmetic"),
    ("attempt to concatenate", "concatenate"),
    ("attempt to get length of", "length"),
    ("attempt to yield across", "yield_across_boundary"),
    ("bad argument #", "bad_argument"),
    ("stack overflow", "stack_overflow"),
    ("C stack overflow", "stack_overflow"),
    ("not enough memory", "not_enough_memory"),
    ("table index is nil", "table_index_nil"),
    ("table index is NaN", "table_index_nan"),
    ("error in error handling", "error_in_error_handling"),
    ("cannot resume dead coroutine", "dead_coroutine"),
    ("'for' initial value must be a number", "for_not_number"),
    ("'for' limit must be a number", "for_not_number"),
    ("'for' step must be a number", "for_not_number"),
    ("assertion failed!", "assertion_failed"),
)
# LÖVE reports a file that fails to compile as `Syntax error: <where>: <message>`.
SYNTAX_ERROR = "Syntax error: "
# The game's files that the pinned SMODS patches, each loaded under its own path.
GAME_FILES = frozenset({
    "main.lua", "game.lua", "globals.lua", "card.lua", "cardarea.lua", "blind.lua",
    "back.lua", "tag.lua", "card_character.lua", "event.lua", "functions/UI_definitions.lua",
    "functions/button_callbacks.lua", "functions/common_events.lua",
    "functions/misc_functions.lua", "functions/state_events.lua",
    "engine/animatedsprite.lua", "engine/controller.lua", "engine/event.lua",
    "engine/http_manager.lua", "engine/moveable.lua", "engine/node.lua",
    "engine/save_manager.lua", "engine/sound_manager.lua", "engine/sprite.lua",
    "engine/text.lua", "engine/ui.lua",
})
# The files the pinned SMODS loads as its own chunks, and its Lovely modules by name.
SMODS_FILES = frozenset({
    "src/ui.lua", "src/index.lua", "src/utils.lua", "src/overrides.lua", "src/game_object.lua",
    "src/compat_0_9_8.lua", "src/utils/weights.lua", "src/utils/run_select.lua",
    "src/card_draw.lua", "src/game_objects/attributes.lua", "src/game_objects/blind.lua",
    "src/game_objects/state_sprite.lua", "src/game_objects/sprite_particles.lua",
    "src/game_objects/runselectpage.lua",
})
LOVELY_MODULES = {
    "SMODS.version": "version.lua", "SMODS.release": "release.lua",
    "json": "libs/json/json.lua", "nativefs": "libs/nativefs/nativefs.lua",
    "SMODS.nativefs": "libs/nativefs/nativefs.lua", "luajit-curl": "libs/https/luajit-curl.lua",
    "SMODS.https": "libs/https/smods-https.lua",
    **{f"SMODS.preflight.{name}": f"src/preflight/{name}.lua"
       for name in ("sharedUtil", "logging", "loader", "sharedUI", "core")},
}
# The pinned balatrobot mod's files, and the project's own, which the bundle copies into
# balatrobot's folder, so SMODS names both by that mod.
BALATROBOT_FILES = frozenset({
    "balatrobot.lua", "src/lua/settings.lua",
    *(f"src/lua/core/{name}.lua" for name in ("dispatcher", "server", "validator")),
    *(f"src/lua/endpoints/{name}.lua" for name in (
        "add", "buy", "cash_out", "discard", "gamestate", "health", "load", "menu",
        "next_round", "pack", "play", "rearrange", "reroll", "save", "screenshot", "select",
        "sell", "set", "skip", "start", "use")),
    *(f"src/lua/utils/{name}.lua" for name in (
        "debugger", "enums", "errors", "gamestate", "logger", "types")),
})
HORIZONS_FILES = frozenset(f"{name}.lua" for name in (
    "action", "dispatch", "horizons", "horizons_fixtures", "horizons_hud", "horizons_public",
    "horizons_reset", "horizons_settlement", "inspect", "settle"))
# The project's dispatcher rewrites its request ledger, whole, at the runtime's top. It
# writes a new file and renames it into place; where a rename cannot replace a file, as
# under Wine, it first moves the old one to the previous name, so for that moment the last
# complete copy is there.
REQUEST_LEDGER = "request-ledger.json"
PREVIOUS_LEDGER = "request-ledger.json.prev"


class FailureDiagnostics:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its failure, its tail reader, its guard and its mod
        # directory.
        self.base = base
        # The newest game unit the journal names, once the units are read: None without
        # one, and unavailable until they are read or when reading them fails.
        self.newest_unit = UNAVAILABLE

    def observed(self):
        """How the bridge's game units stand and how large the request ledger grew, each
        unavailable alone when collecting it fails."""
        guarded, game = self.base.guarded, self.worker.layout.game
        # The units are read first: the game log's output counts read the newest of them.
        return {"game_units": guarded("game_units", self.bridge_units),
                "request_ledger_bytes": guarded("request_ledger_bytes", ledger_bytes, game),
                "game_log": guarded("game_log", self.game_log)}

    def game_log(self):
        """A closed summary of the newest Lovely log's tail, or log= none, too_many or
        unavailable when there is none to read, then the newest unit's output counts. No
        text from either is kept."""
        found = newest_log_tail(self.worker.layout.game, self.base)
        log = f"log={found}" if isinstance(found, str) else "log=read " + summary(*found)
        output = self.base.guarded("game_log.output", self.game_output,
                                   fallback="output=unavailable")
        return f"{log} {output}"

    def game_output(self):
        """output=read, or cut when the read stopped at its byte cap, then how many lines of
        the newest game unit's output in the journal hold each marker; output=none without a
        unit, and unavailable when the units or the output cannot be read in time."""
        unit = self.newest_unit
        if unit is None or unit == UNAVAILABLE:
            return f"output={unit or 'none'}"
        command = ["journalctl", f"_SYSTEMD_UNIT={unit}.service", "--output=cat",
                   f"--lines={GAME_OUTPUT_ENTRIES}", "--reverse", "--quiet", "--no-pager"]
        read = self.worker.machine.read_output(command, timeout=GAME_OUTPUT_SECONDS,
                                               limit=GAME_OUTPUT_BYTES)
        if read is None:
            return "output=unavailable"
        data, cut = read
        lines = data.decode(errors="replace").split("\n")
        if cut:
            # The read stopped mid-entry, so its last line is only part of one.
            lines = lines[:-1]
        counts = " ".join(f"output.{name}={sum(marker in line for line in lines)}"
                          for name, marker in GAME_OUTPUT_MARKERS)
        return f"output={'cut' if cut else 'read'} {counts}"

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
            "stop.procs": count(values.get("procs")),
            "stop.comm": process_names(values.get("comms")),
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
        self.newest_unit = list(units)[-1] if units else None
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


def newest_log_tail(game, base):
    """The newest Lovely log's bounded tail and whether it starts mid-line, or none,
    too_many or unavailable. The run user owns each folder on the way, so the worker, as
    root, opens every part without following a link and reads only a regular file."""
    folder = None
    try:
        folder = open_folder(game, (base.MOD_DIRECTORY, *LOVELY_LOG_DIRECTORY))
        name = newest_log_name(folder)
        if name is None or name == TOO_MANY:
            return name or "none"
        descriptor = os.open(name, NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return UNAVAILABLE
            return base.read_tail(stream, GAME_LOG_TAIL_BYTES)
    except FileNotFoundError:
        return "none"
    except OSError:
        return UNAVAILABLE
    finally:
        if folder is not None:
            os.close(folder)


def open_folder(top, parts):
    """A descriptor for the folder `parts` lead to under `top`, no part followed as a link."""
    folder = os.open(top, NOFOLLOW | os.O_DIRECTORY)
    try:
        for part in parts:
            inner = os.open(part, NOFOLLOW | os.O_DIRECTORY, dir_fd=folder)
            os.close(folder)
            folder = inner
    except BaseException:
        os.close(folder)
        raise
    return folder


def newest_log_name(folder):
    """The newest log's name, None without one, or too_many when the folder holds more
    entries than the scan examines."""
    with os.scandir(folder) as entries:
        names = [entry.name for entry in itertools.islice(entries, LOG_SCAN_ENTRIES + 1)]
    if len(names) > LOG_SCAN_ENTRIES:
        return TOO_MANY
    return max((name for name in names if LOVELY_LOG.fullmatch(name)), default=None)


def summary(data, cut):
    """Closed values for a log's tail: whether it shows SMODS's crash marker, the form and
    place of the error it reports, and how many of its lines Lovely wrote at each level."""
    lines = [line.removesuffix("\r") for line in data.decode(errors="replace").split("\n")]
    if cut:
        # The tail began mid-line, so its first line is only part of one.
        lines = lines[1:]
    crash = max((index for index, line in enumerate(lines) if CRASH_MARKER.fullmatch(line)),
                default=None)
    form, where = error_values(error_line(lines, crash))
    fields = {"crash": "no" if crash is None else "yes", "error": form, "where": where,
              **level_counts(lines), **marker_counts(lines)}
    return " ".join(f"{name}={value}" for name, value in fields.items())


def error_line(lines, crash):
    """The error's line: the one after the last crash marker, or without one, the last line
    of the game's output that starts where a Lua error does. None without either."""
    if crash is not None:
        return (lines[crash + 1] if crash + 1 < len(lines) else "") or None
    located = [text for text in map(game_text, lines) if LOCATED.match(text)]
    return located[-1] if located else None


def game_text(line):
    """A line without Lovely's prefix for the game's output, if it has one."""
    record = GAME_RECORD.match(line)
    return line[record.end():] if record else line


def error_values(line):
    """The error's form and where it was raised, each from its closed list or UNLISTED; both
    none without an error line, and the place none when the error names none."""
    if line is None:
        return "none", "none"
    text = game_text(line.strip())
    syntax = text.startswith(SYNTAX_ERROR)
    text = text.removeprefix(SYNTAX_ERROR)
    located = LOCATED.match(text)
    message = text[located.end():] if located else text
    form = "syntax_error" if syntax else next(
        (form for start, form in ERROR_FORMS if message.startswith(start)), UNLISTED)
    return form, location(located) if located else "none"


def location(located):
    """A listed file as `<owner>:<path>:<line>`, or UNLISTED for any other place."""
    kind, owner, path, plain, line = located.groups()
    if plain is not None:
        listed = f"game:{plain}" if plain in GAME_FILES else None
    elif kind == "lovely":
        listed = f"smods:{path}" if LOVELY_MODULES.get(owner) == path else None
    elif owner == "_":
        listed = f"smods:{path}" if path in SMODS_FILES else None
    elif owner == "balatrobot" and path in HORIZONS_FILES:
        listed = f"horizons:{path}"
    elif owner == "balatrobot" and path in BALATROBOT_FILES:
        listed = f"balatrobot:{path}"
    else:
        listed = None
    return f"{listed}:{line}" if listed and LINE_NUMBER.fullmatch(line) else UNLISTED


def level_counts(lines):
    """How many of the tail's lines were written at each level, SMODS's logger's level for
    its lines and Lovely's for the rest, and how many others: a record's later lines carry
    no level."""
    counts = dict.fromkeys((*COUNTED_LEVELS, "other"), 0)
    for line in filter(None, lines):
        record = SMODS_RECORD.match(line) or LOVELY_RECORD.match(line)
        counts[record.group(1).strip().lower() if record else "other"] += 1
    return {f"lines.{name}": total for name, total in counts.items()}


def marker_counts(lines):
    """How many of the tail's lines hold each marker."""
    return {f"marks.{name}": sum(marker in line for line in lines) for name, marker in MARKERS}


def ledger_bytes(game):
    """The request ledger's size as a number, or the previous copy's while the dispatcher
    has the ledger moved aside; none when the game wrote neither, and unavailable when the
    one found can't be read or isn't a regular file."""
    for name in (REQUEST_LEDGER, PREVIOUS_LEDGER):
        try:
            status = os.lstat(game / name)
        except FileNotFoundError:
            continue
        except OSError:
            return UNAVAILABLE
        return str(status.st_size) if stat.S_ISREG(status.st_mode) else UNAVAILABLE
    return "none"


def process_names(text):
    """`<name>:<count>` for each listed process name, then `other:<count>` for the rest;
    unavailable when the bridge kept no names."""
    if text is None:
        return UNAVAILABLE
    names = [name for name in text.split("\n") if name]
    counts = {name: names.count(name) for name in PROCESS_NAMES}
    counts["other"] = len(names) - sum(counts.values())
    return ",".join(f"{name}:{total}" for name, total in counts.items())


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

"""The closed summary of the game's own log that a failed episode or battery reports.

Each test leaves a Lovely log under the runtime, as the game does, fails the episode on the
fake machine, and reads what the status file says of the log. Nothing from the log may
leave the worker but values from the summary's own lists.
"""

import json
import os
from pathlib import Path

import pytest
from worker_support import Clock, FakeMachine, harness_leaves, layout_in, run

from balatro_horizons.cloud.ledger import WorkerStatus
from balatro_horizons.cloud.worker import worker

LOVELY_LOG = "Mods/lovely/log"
NEWEST = f"{LOVELY_LOG}/lovely-2026.12.05-11.30.00.log"
# The summary reads at most this much of the log's end.
TAIL_BYTES = 256 * 1024
# The log folder's scan examines at most this many entries.
SCAN_ENTRIES = 1024
CRASHED = "INFO - [G] 2026-12-05 11:31:07 :: ERROR :: StackTrace :: Oops! The game crashed"


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def reported(machine, layout, *files):
    """Fail the episode once the game leaves `files`, each a name under the runtime and its
    bytes or a function of the path and the run's token that makes it; the status file and
    the worker."""
    made = [(name, content if callable(content) else writes(content)) for name, content in files]
    harness_leaves(machine, layout, game=made)
    machine.episode_exit = 1
    code, status, runner = run(machine, layout)
    assert (code, status["stage"]) == (1, "episode")
    WorkerStatus.model_validate(status)
    return status, runner


def writes(data):
    return lambda path, token: path.write_bytes(data if isinstance(data, bytes) else data.encode())


def summary_of(machine, layout, text):
    status, _ = reported(machine, layout, (NEWEST, text))
    return status["observed"].get("game_log", "")


SECRET = "planted-secret-sentinel"
SENTINELS = (SECRET, "/planted/abs/path", "/planted/second/path", "~/planted-config",
             "https://telemetry.invalid", "[31m", "carriage", "\\r", "nul-byte", "\\u0000",
             "L" * 64, "src/elsewhere.lua", "unlisted-mod", "Stack Traceback", "Oops")


def planted(path, token):
    """A log that holds, below a line longer than the summary's tail, a secret that is not
    the token, the token itself, paths, a URL, control text, and a crash whose error was
    raised in a file off every list."""
    lines = [
        "L" * (TAIL_BYTES + 4096),
        "INFO - [\u2665] Lovely 0.9.0",
        f"INFO - [G] 2026-12-05 11:30:00 :: INFO  :: Config :: api_key={SECRET} {token}",
        "INFO - [G] loading /planted/abs/path/Mods and /planted/second/path/root",
        "WARN - [G] see ~/planted-config and https://telemetry.invalid/?id=7",
        "INFO - [G] \x1b[31mred\x1b[0m then a carriage\rreturn and a nul-byte\x00 here",
        CRASHED,
        '[SMODS unlisted-mod "src/elsewhere.lua"]:12: attempt to index local \'self\''
        " (a nil value)\r",
        "Stack Traceback",
        "===============",
        "(3) Lua upvalue 'update' at file 'main.lua:100'",
        "",
    ]
    path.write_bytes("\n".join(lines).encode())


def test_the_game_log_reports_only_closed_values(machine, layout):
    status, runner = reported(machine, layout,
                              (f"{LOVELY_LOG}/lovely-2026.12.05-10.00.00.log", "older\n"),
                              (NEWEST, planted),
                              (f"{LOVELY_LOG}/notes.log", "never read\n"))
    assert status["observed"].get("game_log") == (
        "log=read crash=yes error=index where=UNLISTED lines.fatal=0 lines.error=1 "
        "lines.warn=1 lines.info=4 lines.debug=0 lines.trace=0 lines.other=4 "
        "marks.bb_exec=0 marks.encode_failed=0 marks.no_memory=0 marks.ledger_write=0 "
        "output=none")
    serialized = json.dumps(status)
    assert runner.token not in serialized
    assert [sentinel for sentinel in SENTINELS if sentinel in serialized] == []
    # The game's log is summarized, never copied as a tail.
    assert "game_log" not in status["evidence"]


def crash(error):
    return f"INFO - [G] booted\n{CRASHED}\n{error}\r\nStack Traceback\n===============\n"


@pytest.mark.parametrize(("text", "values"), [
    (crash('[SMODS balatrobot "dispatch.lua"]:88: attempt to call a nil value (field \'x\')'),
     "crash=yes error=call where=horizons:dispatch.lua:88"),
    (crash('[SMODS balatrobot "src/lua/core/server.lua"]:214: bad argument #1 to \'insert\''),
     "crash=yes error=bad_argument where=balatrobot:src/lua/core/server.lua:214"),
    (crash('[SMODS _ "src/utils.lua"]:1201: attempt to compare number with nil'),
     "crash=yes error=compare where=smods:src/utils.lua:1201"),
    (crash('[lovely json "libs/json/json.lua"]:9: attempt to concatenate a nil value'),
     "crash=yes error=concatenate where=smods:libs/json/json.lua:9"),
    (crash("functions/state_events.lua:530: attempt to perform arithmetic on a nil value"),
     "crash=yes error=arithmetic where=game:functions/state_events.lua:530"),
    (crash("main.lua:40: stack overflow"), "crash=yes error=stack_overflow where=game:main.lua:40"),
    (crash("not enough memory"), "crash=yes error=not_enough_memory where=none"),
    (crash("error in error handling"), "crash=yes error=error_in_error_handling where=none"),
    (crash("card.lua:12: table index is nil"),
     "crash=yes error=table_index_nil where=game:card.lua:12"),
    (crash("Syntax error: game.lua:4: '=' expected near 'Game'"),
     "crash=yes error=syntax_error where=game:game.lua:4"),
    # A form or a place off the lists, and a line number past its bound.
    (crash("card.lua:12: something the game said"),
     "crash=yes error=UNLISTED where=game:card.lua:12"),
    (crash("/tmp/x.lua:12: attempt to index a nil value"), "crash=yes error=index where=UNLISTED"),
    (crash("card.lua:123456789: attempt to index a nil value"),
     "crash=yes error=index where=UNLISTED"),
    # The handler before its logger loads, which prints the marker bare.
    ("INFO - [G] Oops! The game crashed\nmain.lua:7: attempt to call a nil value\n",
     "crash=yes error=call where=game:main.lua:7"),
    # Without the marker, the last line of the game's output that starts like a Lua error.
    ("INFO - [G] main.lua:7: attempt to call a nil value\nINFO - [G] still running\n",
     "crash=no error=call where=game:main.lua:7"),
    ("INFO - [G] all is well\n", "crash=no error=none where=none"),
    # A marker at the very end of the tail, with its error not yet written.
    (f"{CRASHED}\n", "crash=yes error=none where=none"),
], ids=["horizons-call", "balatrobot-argument", "smods-compare", "lovely-concatenate",
        "game-arithmetic", "stack-overflow", "memory", "error-handling", "nil-index", "syntax",
        "unlisted-form", "unlisted-place", "long-line-number", "bare-marker", "no-marker",
        "no-error", "marker-last"])
def test_the_error_reads_as_a_listed_form_and_place(machine, layout, text, values):
    assert summary_of(machine, layout, text).split(" lines.")[0] == f"log=read {values}"


def test_the_lines_are_counted_by_lovelys_level(machine, layout):
    text = ("ERROR - [\u2665] a\nWARN - [\u2665] b\nINFO - [G] c\nDEBUG - [\u2665] d\n"
            "TRACE - [\u2665] e\n"
            "INFO - [G] two\nlines\n")
    assert " lines.fatal=0 lines.error=1 lines.warn=1 lines.info=2 lines.debug=1 " \
        "lines.trace=1 lines.other=1 " in summary_of(machine, layout, text)


SMODS_LINES = (
    "INFO - [G] 2026-12-05 11:30:00 :: ERROR :: BB.EXEC :: bh_action: planted-error-text\n"
    "INFO - [G] 2026-12-05 11:30:01 :: DEBUG :: BB.SERVER :: Failed to encode response: "
    "planted-reason\n"
    "INFO - [G] 2026-12-05 11:30:02 :: WARN  :: BH.LEDGER :: request ledger write failed: "
    "write\n"
    "INFO - [G] 2026-12-05 11:30:03 :: FATAL :: Loader :: planted-fatal\n"
    "INFO - [G] 2026-12-05 11:30:04 :: INFO  :: Config :: planted-info\n"
    "INFO - [G] 2026-12-05 11:30:05 :: TRACE :: Loader :: planted-trace\n"
    "ERROR - [\u2665] not enough memory\n"
    "INFO - [G] a plain print\n"
)


def test_smods_logger_lines_count_at_their_own_level_with_closed_markers(machine, layout):
    summary = summary_of(machine, layout, SMODS_LINES)
    assert " lines.fatal=1 lines.error=2 lines.warn=1 lines.info=2 lines.debug=1 " \
        "lines.trace=1 lines.other=0 " in summary
    assert " marks.bb_exec=1 marks.encode_failed=1 marks.no_memory=1 marks.ledger_write=1 " \
        in summary
    assert "planted" not in summary


@pytest.mark.parametrize(("entries", "summary"), [
    (SCAN_ENTRIES, "log=read crash=no"), (SCAN_ENTRIES + 1, "log=too_many")],
    ids=["at-the-cap", "past-the-cap"])
def test_the_log_folder_scan_stops_at_its_cap(machine, layout, entries, summary):
    def crowded(path, token):
        path.write_text("INFO - [G] all is well\n")
        for number in range(entries - 1):
            (path.parent / f"other-{number}").touch()

    assert summary_of(machine, layout, crowded).startswith(summary)
    diagnostics = worker.load_beside("diagnostics")
    assert diagnostics.LOG_SCAN_ENTRIES == SCAN_ENTRIES


def test_a_log_that_grows_while_it_is_read_costs_no_more_than_its_tail(machine, layout,
                                                                      monkeypatch):
    """The log grows by a megabyte between its size being read and its read."""
    fdopen, reads = os.fdopen, []

    class Growing:
        def __init__(self, stream):
            self.stream = stream
            reads.append(0)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *details):
            self.stream.close()

        def seek(self, *arguments):
            position = self.stream.seek(*arguments)
            with open(layout.game / NEWEST, "ab") as more:
                more.write(b"g" * 1_000_000)
            return position

        def read(self, *arguments):
            data = self.stream.read(*arguments)
            reads[-1] += len(data)
            return data

    def opening(descriptor, *arguments, **options):
        stream = fdopen(descriptor, *arguments, **options)
        log = layout.game / NEWEST
        if log.exists() and os.fstat(descriptor).st_ino == log.stat().st_ino:
            return Growing(stream)
        return stream

    monkeypatch.setattr(os, "fdopen", opening)
    summary = summary_of(machine, layout, "INFO - [G] a line\n" * 1000)
    # The summary and the capture each open the log once; neither reads past its tail.
    assert reads and all(read <= TAIL_BYTES for read in reads)
    assert summary.startswith("log=read crash=no error=none where=none")


@pytest.mark.parametrize("linked", ["folder", "file"])
def test_the_game_log_is_never_read_through_a_link(machine, layout, tmp_path, linked):
    # The run user owns the runtime, so a link there could point root at any file.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "lovely-2026.12.05-10.00.00.log").write_text(f"{CRASHED}\nmain.lua:1: x\n")
    newest = f"{LOVELY_LOG}/lovely-2026.12.05-10.00.00.log"

    def linking(path, token):
        if linked == "folder":
            path.parent.rmdir()
            path.parent.symlink_to(outside, target_is_directory=True)
        else:
            path.symlink_to(outside / path.name)

    status, _ = reported(machine, layout, (newest, linking))
    assert status["observed"].get("game_log") == "log=unavailable output=none"


def test_a_runtime_without_a_log_reads_none(machine, layout):
    status, _ = reported(machine, layout)
    assert status["observed"].get("game_log") == "log=none output=none"


def test_the_projects_own_files_are_the_patches_the_bundle_copies():
    # The bundle copies each of these into balatrobot's folder, where SMODS names them.
    patches = Path(worker.__file__).parents[4] / "native" / "patches"
    assert Path(worker.__file__).with_name("diagnostics.py").is_file()
    diagnostics = worker.load_beside("diagnostics")
    assert diagnostics.HORIZONS_FILES == {path.name for path in patches.glob("*.lua")}

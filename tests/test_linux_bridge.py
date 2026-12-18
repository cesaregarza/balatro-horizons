"""The Linux bridge, offline: a fake loopback server stands in for the game and a fake
command runner for systemd. Nothing here runs a command, a unit or the game."""

import ast
import hashlib
import http.client
import json
import os
import stat
import subprocess
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_native_speed import identity

from balatro_horizons.game import linux_bridge, transport
from balatro_horizons.game.contract import NativeFailure, NativeRejected
from balatro_horizons.game.environment import GAME_EXECUTABLE, Environment, instrument_hash

TOKEN = "runtime-token"
MACHINE = {
    "BH_LINUX_DISPLAY": ":99",
    "BH_LINUX_PROTON_RUNNER": "/srv/game/runners/proton",
    "BH_LINUX_RUN_HOME": "/srv/game/home",
    "BH_LINUX_WINE_PREFIX": "/srv/game/prefix",
}
MEBIBYTE = 1 << 20
# The game's memory cap the worker sets for a host larger than the floor needs.
LARGER_CAP = 14_000 * MEBIBYTE
MEMORY_VARIABLE = "BH_LINUX_GAME_MEMORY_MAX"
RUN_ACCOUNT = SimpleNamespace(pw_uid=1001, pw_gid=1002)


@pytest.fixture(autouse=True)
def no_commands(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("an offline test tried to run a command")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


class Server:
    """The game's API on a loopback port. `reply(request)` gives a dict to send as JSON,
    bytes to send as they are, an int for an empty reply with that status, "close" to
    close without a reply, or "hold" to wait until the test ends."""

    def __init__(self):
        self.requests, self.addresses = [], []
        self.game = None
        self.reply = self.answer
        self.release = threading.Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.requests.append(request)
                reply = server.reply(request)
                if reply == "hold":
                    server.release.wait(30)
                if reply in ("hold", "close"):
                    return
                if isinstance(reply, int):
                    self.send_response(reply)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        class Quiet(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

        self.httpd = Quiet(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, args=(0.05,), daemon=True).start()

    def answer(self, request):
        if request["method"] == "bh_inspect" and self.game is not None:
            return {"jsonrpc": "2.0", "id": request["id"], "result": self.game}
        return {"jsonrpc": "2.0", "id": request["id"], "result": {}}

    def connect(self, host, port, timeout):
        self.addresses.append((host, port, timeout))
        return http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=timeout)

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


class Machine:
    """The commands the bridge runs, faked. Starting a unit reads its environment file back
    as the game gets it, so the fake game answers as the instance the bridge launched."""

    def __init__(self, server, lock):
        self.server, self.lock = server, lock
        self.commands, self.options = [], []
        self.start_exit, self.active_exit = 0, 3
        self.variables = None
        # What `systemctl show` prints for a unit, its exit, and whether it times out.
        self.shown, self.show_exit, self.show_stalls = b"", 0, False

    def __call__(self, command, **options):
        self.commands.append(command)
        self.options.append(options)
        exit_code = 0
        if command[0] == "systemd-run":
            prefix = "--property=EnvironmentFile="
            self.variables = read_environment_file(
                next(part.removeprefix(prefix) for part in command if part.startswith(prefix))
            )
            self.server.game = game_state(
                self.variables["BH_INSTANCE_ID"], self.lock, self.variables["BH_CALIBRATION"] == "1"
            )
            exit_code = self.start_exit
        elif command[:2] == ["systemctl", "is-active"]:
            exit_code = self.active_exit
        elif command[:2] == ["systemctl", "show"]:
            if self.show_stalls:
                raise subprocess.TimeoutExpired(command, options["timeout"])
            return subprocess.CompletedProcess(command, self.show_exit, self.shown, b"")
        return subprocess.CompletedProcess(command, exit_code, b"", b"")


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def read_environment_file(path):
    lines = Path(path).read_text().splitlines()
    return {name: value[1:-1] for name, value in (line.split("=", 1) for line in lines)}


def game_state(instance_id, lock, calibration=False):
    state = identity(instance_id=instance_id, loaded_manifest=lock, calibration=calibration,
                     ready=True, busy=False)
    return {**state, "state": "MENU"}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def linux_runtime(root):
    runtime = root / "runtime"
    (runtime / "Mods" / "bot").mkdir(parents=True)
    (runtime / "Mods" / "bot" / "instrument.lua").write_text("-- instrument\n")
    (runtime / "checkpoints").mkdir()
    (runtime / GAME_EXECUTABLE).write_bytes(b"game")
    (runtime / "version.dll").write_bytes(b"injector")
    (runtime / "token.txt").write_text(TOKEN + "\n")
    lock = {
        "platform": "linux", "game_version": "test", "game_sha256": sha256(b"game"),
        "injector_sha256": sha256(b"injector"), "mods_sha256": instrument_hash(runtime / "Mods"),
    }
    path = root / "environment.lock.json"
    path.write_text(json.dumps(lock))
    return Environment(platform="linux", runtime=str(runtime), resolved_manifest=str(path)), lock


@pytest.fixture
def server():
    server = Server()
    yield server
    server.close()


@pytest.fixture
def bridge(tmp_path, server):
    environment, lock = linux_runtime(tmp_path)
    bridge = linux_bridge.LinuxBridge(environment)
    bridge.private = tmp_path / "private" / "linux-game"
    bridge.run = Machine(server, lock)
    bridge.connect = server.connect
    bridge.effective_user = lambda: 0
    bridge.account = {linux_bridge.RUN_USER: RUN_ACCOUNT}.__getitem__
    bridge.chowned = []
    bridge.chown = lambda descriptor, uid, gid: bridge.chowned.append(
        (os.fstat(descriptor).st_ino, uid, gid)
    )
    bridge.variables = MACHINE | {MEMORY_VARIABLE: str(6656 * MEBIBYTE)}
    bridge.clock = Clock()
    bridge.sleep = bridge.clock.sleep
    bridge.cgroup_root = tmp_path / "cgroup"
    bridge.proc_root = tmp_path / "proc"
    bridge.wall_clock = lambda: TAKEN_AT + 0.75
    return bridge


def test_request_carries_the_runtime_token_without_changing_the_callers_params(bridge, server):
    params = {"request_id": "move-1"}
    assert bridge.rpc("bh_request_status", params, "request-1") == {}
    assert server.requests == [{
        "jsonrpc": "2.0", "id": "request-1", "method": "bh_request_status",
        "params": {"request_id": "move-1", "_bh_token": TOKEN},
    }]
    assert params == {"request_id": "move-1"}
    assert server.addresses == [("127.0.0.1", 12346, bridge.env.http_timeout_seconds)]


def test_method_outside_the_allow_list_never_reaches_the_game(bridge, server):
    with pytest.raises(NativeFailure) as raised:
        bridge.rpc("eval", {"code": "os.exit()"})
    assert (raised.value.code, raised.value.name) == ("METHOD_FORBIDDEN", "HARNESS_FAULT")
    assert server.requests == []


REPLIES = [
    {"result": {"state": "MENU"}},
    {"error": {"message": "UNAFFORDABLE", "data": {"name": "NOT_ALLOWED"}}},
    {"error": {"message": "BUSY", "data": {"name": "INFRASTRUCTURE"}}},
    {"error": {"message": "BUSY", "data": {"name": "NOT_ALLOWED"}}},
    {"error": {"message": "raw secret"}},
    {"error": {"data": {"name": "INVALID_STATE", "message": "INVALID_BLIND"}}},
    {"error": {"message": "ANYTHING", "name": "NOT_ALLOWED"}},
    {},
    {"id": "another", "result": {}},
    {"id": None, "result": {}},
]


def outcome(call):
    try:
        return "result", call()
    except (NativeFailure, NativeRejected) as error:
        return type(error).__name__, error.code, error.name, error.raw_message


@pytest.mark.parametrize("reply", REPLIES)
def test_replies_are_classified_as_the_windows_bridge_classifies_them(bridge, server, reply):
    reply = {"jsonrpc": "2.0", "id": "request-1", **reply}
    windows = transport.WindowsBridge(Environment())
    windows._exchange = lambda line: deepcopy(reply)
    server.reply = lambda request: reply
    expected = outcome(lambda: windows.rpc("bh_inspect", {}, "request-1"))
    assert outcome(lambda: bridge.rpc("bh_inspect", {}, "request-1")) == expected


@pytest.mark.parametrize("reply", ["hold", "close", 500, b"not json"])
def test_a_lost_or_unreadable_reply_leaves_the_request_unknown(bridge, server, reply):
    bridge.env = bridge.env.model_copy(update={"http_timeout_seconds": 1})
    server.reply = lambda request: reply
    with pytest.raises(NativeFailure, match="^RPC_TRANSPORT_UNKNOWN$") as raised:
        bridge.rpc("bh_action", {"action": "play"}, "request-1")
    # With no name, the harness asks the game for the request's status.
    assert raised.value.name is None
    assert len(server.requests) == 1


def test_a_reply_that_is_not_an_object_is_invalid(bridge, server):
    server.reply = lambda request: b"[1, 2]"
    with pytest.raises(NativeFailure, match="^RPC_RESPONSE_INVALID$"):
        bridge.rpc("bh_inspect")


@pytest.mark.parametrize("size", [16_000_000, 16_000_001])
def test_replies_are_capped_at_16_mb(bridge, server, size):
    body = json.dumps({"jsonrpc": "2.0", "id": "request-1", "result": {}}).encode()
    server.reply = lambda request: body + b" " * (size - len(body))
    if size > 16_000_000:
        with pytest.raises(NativeFailure, match="^NATIVE_RESPONSE_TOO_LARGE$"):
            bridge.rpc("bh_inspect", {}, "request-1")
    else:
        assert bridge.rpc("bh_inspect", {}, "request-1") == {}


@pytest.mark.parametrize("token", ["missing", "empty", "link", "long"])
def test_a_token_that_cannot_be_read_safely_stops_the_request(bridge, server, tmp_path, token):
    path = bridge.root / "token.txt"
    path.unlink()
    if token == "empty":
        path.write_text(" \n")
    elif token == "link":
        (tmp_path / "private-key").write_text("not the token")
        path.symlink_to(tmp_path / "private-key")
    elif token == "long":
        path.write_text("t" * (linux_bridge.TOKEN_LIMIT + 1))
    with pytest.raises(NativeFailure, match="^LINUX_RUNTIME_TOKEN_UNAVAILABLE$"):
        bridge.rpc("bh_inspect")
    assert server.requests == []


@pytest.mark.parametrize("calibration", [False, True])
def test_launch_starts_the_workers_unit_with_the_token_only_in_a_private_file(bridge, calibration):
    bridge.calibration = calibration
    state = bridge.launch()
    instance = bridge.instance_id
    environment_file = bridge.private / f"{instance}.env"
    assert state["bh"]["instance_id"] == instance
    assert bridge.run.commands == [[
        "systemd-run", f"--unit=bh-game-{instance}", "--collect", "--property=User=player",
        f"--property=WorkingDirectory={bridge.root}", "--property=UMask=0077",
        "--property=CPUQuota=200%", f"--property=MemoryMax={6656 * MEBIBYTE}",
        f"--property=EnvironmentFile={environment_file}",
        "umu-run", f"{bridge.root}/{GAME_EXECUTABLE}",
    ]]
    assert not any(TOKEN in part for part in bridge.run.commands[0])
    assert bridge.run.options == [{
        "stdin": subprocess.DEVNULL, "capture_output": True, "check": False,
        "timeout": bridge.env.launch_timeout_seconds, "env": {"PATH": os.defpath},
    }]
    assert stat.S_IMODE(environment_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(bridge.private.stat().st_mode) == 0o700
    runtime = "Z:" + str(bridge.root).replace("/", "\\")
    assert read_environment_file(environment_file) == {
        **linux_bridge.MOD_SETTINGS, **linux_bridge.RUNTIME_SETTINGS,
        "BH_CALIBRATION": "1" if calibration else "0",
        "BH_INSTANCE_ID": instance, "BH_RUNTIME": runtime, "BH_TOKEN": TOKEN,
        "DISPLAY": ":99", "HOME": "/srv/game/home", "LOVELY_MOD_DIR": runtime + "\\Mods",
        "PROTONPATH": "/srv/game/runners/proton", "WINEPREFIX": "/srv/game/prefix",
    }


def test_launch_refuses_unless_the_harness_runs_as_root(bridge, server):
    bridge.effective_user = lambda: 1000
    with pytest.raises(NativeFailure, match="^LINUX_BRIDGE_REQUIRES_ROOT$"):
        bridge.launch()
    assert bridge.run.commands == [] and server.requests == []
    assert bridge.instance_id is None and not bridge.private.exists()


@pytest.mark.parametrize("variable", sorted(MACHINE))
@pytest.mark.parametrize("value", [None, ""])
def test_launch_refuses_a_missing_machine_variable(bridge, variable, value):
    if value is None:
        del bridge.variables[variable]
    else:
        bridge.variables[variable] = value
    with pytest.raises(NativeFailure, match="^LINUX_MACHINE_VARIABLE_MISSING$"):
        bridge.launch()
    assert bridge.run.commands == [] and bridge.instance_id is None


def memory_max(command):
    prefix = "--property=MemoryMax="
    return next(part.removeprefix(prefix) for part in command if part.startswith(prefix))


def test_the_games_memory_cap_is_the_one_the_worker_set(bridge):
    bridge.variables[MEMORY_VARIABLE] = str(LARGER_CAP)
    bridge.launch()
    assert memory_max(bridge.run.commands[0]) == str(LARGER_CAP)
    assert MEMORY_VARIABLE not in read_environment_file(
        bridge.private / f"{bridge.instance_id}.env")


def test_a_restored_game_runs_with_the_same_cap(bridge):
    bridge.variables[MEMORY_VARIABLE] = str(LARGER_CAP)
    bridge.launch()
    # A restore starts the game again through a bridge of its own in the same harness.
    restored = linux_bridge.LinuxBridge(bridge.env)
    for name in ("private", "run", "connect", "effective_user", "account", "chown",
                 "variables", "clock", "sleep", "cgroup_root", "proc_root", "wall_clock"):
        setattr(restored, name, getattr(bridge, name))
    restored.launch()
    first, second = (command for command in bridge.run.commands if command[0] == "systemd-run")
    assert memory_max(first) == memory_max(second) == str(LARGER_CAP)


@pytest.mark.parametrize(("value", "code"), [
    (None, "LINUX_GAME_MEMORY_MAX_INVALID"),
    ("", "LINUX_GAME_MEMORY_MAX_INVALID"),
    ("6656M", "LINUX_GAME_MEMORY_MAX_INVALID"),
    ("-1", "LINUX_GAME_MEMORY_MAX_INVALID"),
    ("1" + "0" * 30, "LINUX_GAME_MEMORY_MAX_INVALID"),
    (str(6656 * MEBIBYTE - 1), "LINUX_GAME_MEMORY_BELOW_FLOOR"),
])
def test_launch_refuses_a_cap_it_cannot_read_or_one_below_the_floor(bridge, value, code):
    if value is None:
        del bridge.variables[MEMORY_VARIABLE]
    else:
        bridge.variables[MEMORY_VARIABLE] = value
    with pytest.raises(NativeFailure, match=f"^{code}$"):
        bridge.launch()
    assert bridge.run.commands == [] and bridge.instance_id is None


@pytest.mark.parametrize("answer", ["another_instance", "another_lock", "no_answer"])
def test_launch_times_out_unless_the_launched_instance_answers(bridge, server, answer):
    bridge.env = bridge.env.model_copy(update={"launch_timeout_seconds": 2})
    launched = bridge.run

    def start(command, **options):
        result = launched(command, **options)
        if answer == "another_instance":
            server.game["bh"]["instance_id"] = "0" * 32
        elif answer == "another_lock":
            server.game["bh"]["loaded_manifest"] = {**bridge.lock, "mods_sha256": "changed"}
        else:
            server.reply = lambda request: "close"
        return result

    bridge.run = start
    with pytest.raises(NativeFailure, match="^NATIVE_STARTUP_HANDSHAKE_TIMEOUT$"):
        bridge.launch()
    assert len(server.requests) == 4
    # The owner stops what it launched, as it does after a Windows handshake timeout.
    assert bridge.instance_id is not None


class Stalled:
    """A connection the game accepts but never answers: the reply stalls until the
    connection's own timeout, on the fake clock."""

    def __init__(self, clock, timeout):
        self.clock, self.timeout = clock, timeout

    def request(self, *args, **kwargs):
        pass

    def getresponse(self):
        self.clock.now += self.timeout
        raise TimeoutError("timed out")

    def close(self):
        pass


class LateEnd:
    """A connection whose reply carries the game's state, but the read that ends the reply
    returns at `end` on the fake clock."""

    status = 200

    def __init__(self, clock, game, end):
        self.clock, self.game, self.end = clock, game, end
        self.body = b""

    def request(self, method, url, body, headers):
        reply = {"jsonrpc": "2.0", "id": json.loads(body)["id"], "result": self.game}
        self.body = json.dumps(reply).encode()

    def getresponse(self):
        return self

    def read1(self, size):
        if self.body:
            chunk, self.body = self.body, b""
            return chunk
        self.clock.now = self.end
        return b""

    def close(self):
        pass


def test_a_stalled_readiness_reply_ends_the_launch_by_its_deadline(bridge):
    assert bridge.env.http_timeout_seconds > bridge.env.launch_timeout_seconds
    deadline = bridge.clock.now + bridge.env.launch_timeout_seconds
    handed = []

    def connect(host, port, timeout):
        # The timeout each readiness call gets, and the startup budget left as it starts.
        handed.append((timeout, deadline - bridge.clock.now))
        return Stalled(bridge.clock, timeout)

    bridge.connect = connect
    with pytest.raises(NativeFailure, match="^NATIVE_STARTUP_HANDSHAKE_TIMEOUT$"):
        bridge.launch()
    assert handed and all(timeout <= left for timeout, left in handed)
    assert bridge.clock.now <= deadline


def test_a_valid_readiness_reply_after_the_deadline_is_refused(bridge, server):
    deadline = bridge.clock.now + bridge.env.launch_timeout_seconds
    bridge.connect = lambda host, port, timeout: LateEnd(bridge.clock, server.game, deadline + 1)
    failed = ("NativeFailure", "NATIVE_STARTUP_HANDSHAKE_TIMEOUT", None, None)
    assert outcome(bridge.launch) == failed


def test_ordinary_calls_after_a_launch_keep_the_full_http_timeout(bridge, server):
    full = bridge.env.http_timeout_seconds
    bridge.launch()
    handed = []

    def connect(host, port, timeout):
        handed.append(timeout)
        return Stalled(bridge.clock, timeout)

    bridge.connect = connect
    with pytest.raises(NativeFailure, match="^RPC_TRANSPORT_UNKNOWN$") as raised:
        bridge.rpc("bh_action", {"action": "play"}, "request-1")
    # With no name, the harness asks the game for the request's status.
    assert raised.value.name is None
    assert handed == [full]


def test_a_unit_that_does_not_start_is_named(bridge, server):
    bridge.run.start_exit = 1
    with pytest.raises(NativeFailure, match="^LINUX_GAME_START_FAILED$"):
        bridge.launch()
    assert server.requests == []


@pytest.mark.parametrize(
    "error,code",
    [(OSError(2, "missing"), "LINUX_BRIDGE_OS_ERROR_2"),
     (subprocess.TimeoutExpired("systemd-run", 45), "LINUX_BRIDGE_TIMEOUT")],
)
def test_a_command_that_cannot_finish_is_named(bridge, error, code):
    def fail(command, **options):
        raise error

    bridge.run = fail
    with pytest.raises(NativeFailure, match=f"^{code}$"):
        bridge.launch()


def test_environment_file_refuses_a_directory_others_can_enter(bridge):
    bridge.private.mkdir(parents=True, mode=0o700)
    bridge.private.chmod(0o750)
    with pytest.raises(NativeFailure, match="^LINUX_ENVIRONMENT_FILE_UNSAFE$"):
        bridge.launch()
    assert bridge.run.commands == []


def test_environment_file_refuses_a_value_it_cannot_quote(bridge):
    bridge.variables["BH_LINUX_RUN_HOME"] = "/srv/it's"
    with pytest.raises(NativeFailure, match="^LINUX_ENVIRONMENT_FILE_UNSAFE$"):
        bridge.launch()
    assert bridge.run.commands == []


def test_stop_stops_the_unit_and_removes_its_file_once_it_is_no_longer_active(bridge):
    bridge.launch()
    unit = f"bh-game-{bridge.instance_id}"
    environment_file = bridge.private / f"{bridge.instance_id}.env"
    assert bridge.stop() == {"stopped": True}
    assert bridge.run.commands[1:] == [
        show(unit), ["systemctl", "stop", unit], ["systemctl", "is-active", "--quiet", unit],
    ]
    assert not environment_file.exists() and bridge.instance_id is None


@pytest.mark.parametrize("active_exit", [0, 1])
def test_stop_is_unconfirmed_while_the_unit_runs_or_its_check_fails(bridge, active_exit):
    bridge.launch()
    environment_file = bridge.private / f"{bridge.instance_id}.env"
    bridge.run.active_exit = active_exit
    with pytest.raises(NativeFailure, match="^LINUX_GAME_STOP_UNCONFIRMED$"):
        bridge.stop()
    assert environment_file.exists() and bridge.instance_id is None


def test_stop_without_a_launch_stops_each_recorded_unit(bridge):
    bridge.private.mkdir(parents=True, mode=0o700)
    instances = ["a" * 32, "b" * 32]
    for name in [*instances, "notes"]:
        (bridge.private / f"{name}.env").write_text("")
    assert bridge.stop() == {"stopped": True}
    assert bridge.run.commands == [
        command for instance in instances for command in (
            show(f"bh-game-{instance}"),
            ["systemctl", "stop", f"bh-game-{instance}"],
            ["systemctl", "is-active", "--quiet", f"bh-game-{instance}"],
        )
    ]
    assert sorted(path.name for path in bridge.private.iterdir()) == [
        *(f"{instance}.stop.json" for instance in instances), "notes.env"]


# When the fake wall clock says each snapshot was taken, in whole seconds since the epoch.
TAKEN_AT = 1_764_928_800
FIRST = {"attempt": "1", "at": str(TAKEN_AT)}


def show(unit):
    return ["systemctl", "show", "--property=LoadState,ActiveState,SubState,Result,ExecMainCode,"
            "ExecMainStatus,MemoryPeak,MemoryCurrent,ControlGroup", f"{unit}.service"]


def snapshot(bridge, instance_id):
    path = bridge.private / f"{instance_id}.stop.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return json.loads(path.read_text())


def test_stop_first_keeps_what_systemd_knows_of_the_running_unit(bridge):
    bridge.launch()
    instance_id = bridge.instance_id
    group = f"/system.slice/bh-game-{instance_id}.service"
    bridge.run.shown = (
        "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n"
        "ExecMainCode=0\nExecMainStatus=0\nMemoryPeak=5134123008\n"
        f"MemoryCurrent=4831838208\nControlGroup={group}\nUnasked=kept out\n").encode()
    cgroup = bridge.cgroup_root / group.lstrip("/")
    cgroup.mkdir(parents=True)
    (cgroup / "memory.events").write_text("low 0\nhigh 0\nmax 2\noom 1\noom_kill 1\n")
    bridge.stop()
    assert snapshot(bridge, instance_id) == {
        **FIRST, "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
        "Result": "success", "ExecMainCode": "0", "ExecMainStatus": "0",
        "MemoryPeak": "5134123008", "MemoryCurrent": "4831838208",
        "oom": "1", "oom_kill": "1", "max": "2",
    }


def running_unit(bridge, *, events=True, pids=(), names=None):
    """A launched unit that systemd shows with its cgroup, holding `pids`, each named in the
    proc tree by `names` where it has a name there."""
    bridge.launch()
    group = f"/system.slice/bh-game-{bridge.instance_id}.service"
    bridge.run.shown = f"LoadState=loaded\nActiveState=active\nControlGroup={group}\n".encode()
    cgroup = bridge.cgroup_root / group.lstrip("/")
    cgroup.mkdir(parents=True)
    if events:
        (cgroup / "memory.events").write_text("oom 0\noom_kill 0\nmax 0\n")
    (cgroup / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))
    for pid, name in (names or {}).items():
        (bridge.proc_root / str(pid)).mkdir(parents=True)
        (bridge.proc_root / str(pid) / "comm").write_text(f"{name}\n")
    return bridge.instance_id


def test_the_probe_keeps_the_units_process_count_and_names(bridge):
    # The third process is gone by the time its name is read, so only the count has it.
    instance_id = running_unit(bridge, pids=(101, 102, 103),
                               names={101: "Balatro.exe", 102: "wineserver"})
    bridge.stop()
    kept = snapshot(bridge, instance_id)
    assert (kept.get("procs"), kept.get("comms"), kept.get("oom")) == (
        "3", "Balatro.exe\nwineserver", "0")


def test_the_probe_names_at_most_its_cap_of_processes(bridge):
    pids = range(200, 270)
    instance_id = running_unit(bridge, pids=pids, names={pid: "planted-name" for pid in pids})
    bridge.stop()
    kept = snapshot(bridge, instance_id)
    assert kept.get("procs") == "70"
    assert kept["comms"].split("\n") == ["planted-name"] * linux_bridge.PROCESSES_NAMED
    assert len(json.dumps(kept)) < linux_bridge.SNAPSHOT_READ_LIMIT


def test_a_failed_memory_read_still_keeps_the_processes(bridge):
    instance_id = running_unit(bridge, events=False, pids=(7,), names={7: "umu-run"})
    bridge.stop()
    kept = snapshot(bridge, instance_id)
    assert "oom" not in kept and (kept.get("procs"), kept.get("comms")) == ("1", "umu-run")


@pytest.mark.parametrize(("show_exit", "group"), [
    (1, "/system.slice/game.service"),  # systemctl cannot answer
    (0, ""),  # an unloaded unit has no cgroup
    (0, "/../../etc"),  # a path out of the cgroup tree is never read
    (0, "/system.slice/missing.service"),  # the cgroup is already gone
], ids=["show-fails", "no-cgroup", "outside-tree", "cgroup-gone"])
def test_a_snapshot_that_cannot_be_read_leaves_its_values_out_and_the_stop_goes_on(
        bridge, show_exit, group):
    bridge.launch()
    instance_id = bridge.instance_id
    bridge.run.shown = f"LoadState=not-found\nControlGroup={group}\n".encode()
    bridge.run.show_exit = show_exit
    (bridge.cgroup_root / "etc").mkdir(parents=True)
    (bridge.cgroup_root / "etc" / "memory.events").write_text("oom 9\n")
    assert bridge.stop() == {"stopped": True}
    assert snapshot(bridge, instance_id) == (
        FIRST if show_exit else {**FIRST, "LoadState": "not-found"})
    assert ["systemctl", "stop", f"bh-game-{instance_id}"] in bridge.run.commands


def test_a_probe_that_times_out_leaves_no_values_and_the_stop_goes_on_at_once(bridge):
    bridge.launch()
    instance_id, unit = bridge.instance_id, f"bh-game-{bridge.instance_id}"
    bridge.run.show_stalls = True
    started = len(bridge.run.commands)
    assert bridge.stop() == {"stopped": True}
    assert bridge.run.commands[started:] == [
        show(unit), ["systemctl", "stop", unit], ["systemctl", "is-active", "--quiet", unit]]
    # The probe gets its own five seconds; the stop and its check keep the launch timeout.
    timeouts = [options["timeout"] for options in bridge.run.options[started:]]
    assert timeouts == [5, *[bridge.env.launch_timeout_seconds] * 2]
    assert linux_bridge.STOP_PROBE_SECONDS == 5 < bridge.env.launch_timeout_seconds
    assert bridge.clock.now == 0.0
    # Only when it was taken: the worker reads each of systemd's values as unavailable.
    assert snapshot(bridge, instance_id) == FIRST


RUNNING = b"LoadState=loaded\nActiveState=active\nSubState=running\n"
GONE = b"LoadState=not-found\nActiveState=inactive\nSubState=dead\n"


@pytest.mark.parametrize(("first", "kept"), [
    # The first stop saw the unit, so the later one, which finds it gone, keeps that.
    ({"shown": RUNNING}, {**FIRST, "LoadState": "loaded", "ActiveState": "active",
                          "SubState": "running"}),
    # The first stop's probe timed out, so the later one's values replace it.
    ({"show_stalls": True}, {"attempt": "2", "at": str(TAKEN_AT + 60), "LoadState": "not-found",
                             "ActiveState": "inactive", "SubState": "dead"}),
], ids=["usable-stays", "unusable-replaced"])
def test_a_later_stop_keeps_the_first_usable_snapshot(bridge, first, kept):
    bridge.launch()
    instance_id = bridge.instance_id
    for name, value in first.items():
        setattr(bridge.run, name, value)
    # A stop that cannot confirm the unit stopped leaves it recorded for a later stop.
    bridge.run.active_exit = 0
    with pytest.raises(NativeFailure, match="^LINUX_GAME_STOP_UNCONFIRMED$"):
        bridge.stop()
    bridge.run.show_stalls, bridge.run.shown, bridge.run.active_exit = False, GONE, 3
    bridge.wall_clock = lambda: TAKEN_AT + 60
    started = len(bridge.run.commands)
    assert bridge.stop() == {"stopped": True}
    assert snapshot(bridge, instance_id) == kept
    unit = f"bh-game-{instance_id}"
    probed = [show(unit)] if kept["attempt"] == "2" else []
    assert bridge.run.commands[started:] == [
        *probed, ["systemctl", "stop", unit], ["systemctl", "is-active", "--quiet", unit]]


def test_a_snapshot_is_never_written_through_a_link(bridge, tmp_path):
    bridge.launch()
    instance_id = bridge.instance_id
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    (bridge.private / f"{instance_id}.stop.json").symlink_to(target)
    bridge.run.shown = RUNNING
    assert bridge.stop() == {"stopped": True}
    assert target.read_text() == "{}"


def test_linux_lock_pins_the_executable_injector_and_mods_without_a_bridge_script(bridge):
    assert not (bridge.root / "bridge.ps1").exists()
    assert bridge.verify_files() == bridge.lock
    (bridge.root / "Mods" / "bot" / "instrument.lua").write_text("-- changed\n")
    with pytest.raises(NativeFailure, match="^MOD_ENVIRONMENT_MISMATCH$"):
        bridge.verify_files()
    (bridge.root / "version.dll").write_bytes(b"changed")
    with pytest.raises(NativeFailure, match="^ENVIRONMENT_FILE_MISMATCH$"):
        bridge.verify_files()


def test_each_platform_refuses_the_other_platforms_lock(bridge):
    lock_path = Path(bridge.env.resolved_manifest)
    windows = bridge.env.model_copy(update={"platform": "windows"})
    with pytest.raises(NativeFailure, match="^ENVIRONMENT_PLATFORM_MISMATCH$"):
        transport.WindowsBridge(windows).verify_files()
    lock = json.loads(lock_path.read_text())
    del lock["platform"]
    lock_path.write_text(json.dumps(lock))
    with pytest.raises(NativeFailure, match="^ENVIRONMENT_PLATFORM_MISMATCH$"):
        bridge.verify_files()


def test_checkpoint_for_the_game_is_a_new_file_handed_to_the_run_user(bridge, tmp_path):
    path = bridge.root / "checkpoints" / "ab12.jkr"
    bridge.write_checkpoint(path, b"checkpoint")
    assert path.read_bytes() == b"checkpoint"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert bridge.chowned == [(path.stat().st_ino, 1001, 1002)]
    with pytest.raises(NativeFailure, match="^LINUX_CHECKPOINT_UNSAFE$"):
        bridge.write_checkpoint(path, b"again")
    link = bridge.root / "checkpoints" / "cd34.jkr"
    link.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(NativeFailure, match="^LINUX_CHECKPOINT_UNSAFE$"):
        bridge.write_checkpoint(link, b"checkpoint")
    assert not (tmp_path / "elsewhere").exists()
    bridge.account = {}.__getitem__
    with pytest.raises(NativeFailure, match="^LINUX_RUN_USER_MISSING$"):
        bridge.write_checkpoint(bridge.root / "checkpoints" / "ef56.jkr", b"checkpoint")


def test_checkpoint_the_game_saved_is_read_without_following_a_link(bridge, tmp_path):
    saved = bridge.root / "checkpoints" / "ab12.jkr"
    saved.write_bytes(b"saved")
    assert bridge.read_checkpoint(saved) == b"saved"
    (tmp_path / "private-key").write_text("secret")
    link = bridge.root / "checkpoints" / "cd34.jkr"
    link.symlink_to(tmp_path / "private-key")
    pipe = bridge.root / "checkpoints" / "ef56.jkr"
    os.mkfifo(pipe)
    for path in (link, pipe):
        with pytest.raises(NativeFailure, match="^LINUX_CHECKPOINT_UNSAFE$"):
            bridge.read_checkpoint(path)


WORKER = Path(linux_bridge.__file__).parents[1] / "cloud" / "worker"


def worker_constants():
    """The top-level constants of the worker and of its failure diagnostics, read from their
    sources, as neither is ever imported here."""
    values = {}

    def value(node):
        if isinstance(node, ast.Name):
            return values[node.id]
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "str":
            return str(value(node.args[0]))
        if isinstance(node, ast.Dict):
            return {value(key): value(item) for key, item in zip(node.keys, node.values, strict=True)}
        if isinstance(node, ast.Tuple):
            return tuple(value(item) for item in node.elts)
        return ast.literal_eval(node)

    nodes = [node for name in ("worker.py", "diagnostics.py")
             for node in ast.parse((WORKER / name).read_text()).body]
    for node in nodes:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = value(node.value)
            except (KeyError, ValueError):
                continue
    return values


def test_the_bridge_shares_the_cloud_workers_user_bundle_and_renderer_settings():
    # The worker installs the bundle and makes the user the bridge runs the game as, and
    # reads the renderer with the game's settings; only the bridge launches the game.
    worker = worker_constants()
    for name in ("RUN_USER", "STOPPED_EXITS", "MOD_DIRECTORY", "STOP_SNAPSHOT",
                 "UNIT_PROPERTIES", "MEMORY_EVENTS", "PROCESS_VALUES"):
        assert getattr(linux_bridge, name, None) == worker.get(name), name
    # The worker finds the bridge's snapshots where the bridge keeps its unit files.
    bridge = linux_bridge.LinuxBridge(Environment(platform="linux"))
    assert bridge.private.relative_to(linux_bridge.ROOT) == Path(worker["BRIDGE_PRIVATE"])
    del worker["RUNTIME_SETTINGS"]["DISPLAY"]
    assert linux_bridge.RUNTIME_SETTINGS == worker["RUNTIME_SETTINGS"]
    assert GAME_EXECUTABLE == worker["GAME_EXECUTABLE"]

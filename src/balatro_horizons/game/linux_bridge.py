"""The bridge to a game that runs under Proton on a Linux machine.

There the harness runs as root and starts the game in a transient system unit as an
unprivileged run user, so the game's mod code cannot read the files the harness keeps
private. Requests go to the game's loopback port over HTTP, with the runtime's token added
the way the Windows bridge script adds it. Each effect outside this process goes through an
attribute that tests replace: the command runner, the HTTP connection, the effective user
ID, the run user's account and file ownership.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import pwd
import re
import stat
import subprocess
import time
import uuid
from pathlib import Path

from balatro_horizons.game.contract import (
    RPC_METHODS,
    NativeFailure,
    NativeRejected,
    names_method,
)
from balatro_horizons.game.environment import (
    GAME_EXECUTABLE,
    ROOT,
    Environment,
    _manifest_path,
    instrument_hash,
    verify_files,
    verify_identity,
)
from balatro_horizons.game.transport import raise_rpc_error

# The run user is the one the cloud worker creates; the unit's CPU limit and the loopback
# address are the bridge's own, since only the bridge launches the game.
RUN_USER = "player"
GAME_LIMITS = ("CPUQuota=200%",)
# The unit's memory cap, in bytes, which the cloud worker sets from the host's total memory
# and gives in this variable. A cap below the floor, the one the game is certified with, is
# refused, so a larger host only ever gives the game more room.
GAME_MEMORY_VARIABLE = "BH_LINUX_GAME_MEMORY_MAX"
GAME_MEMORY_FLOOR = 6656 << 20
MEMORY_BYTES = re.compile(r"[1-9][0-9]{0,19}")
# The exits of `systemctl is-active` that report a unit stopped: 3 for one that is not
# active, and 4 for one it does not know, as a stopped transient unit is unloaded.
STOPPED_EXITS = (3, 4)
LOOPBACK = "127.0.0.1"
API_PORT = 12346
MOD_DIRECTORY = "Mods"
# The settings that change how the game behaves, which only the bridge sets. The native
# fingerprint covers this file, so a change here needs new evidence. The game listens on
# the port these settings give it, so the configured port applies on Windows only.
MOD_SETTINGS = {
    "BALATROBOT_ANIMATION_FPS": "60",
    "BALATROBOT_DEBUG": "0",
    "BALATROBOT_FAST": "0",
    "BALATROBOT_GAMESPEED": "16",
    "BALATROBOT_HEADLESS": "0",
    "BALATROBOT_HOST": LOOPBACK,
    "BALATROBOT_PORT": str(API_PORT),
    "BALATROBOT_RENDER_ON_API": "1",
}
# The worker's runtime settings, apart from the display, which is the machine's.
RUNTIME_SETTINGS = {
    "BH_CALIBRATION": "0",
    "BH_ISOLATED_RUNTIME": "1",
    "GALLIUM_DRIVER": "llvmpipe",
    "GAMEID": "umu-default",
    "LIBGL_ALWAYS_SOFTWARE": "1",
    "LP_NUM_THREADS": "2",
    "SDL_AUDIODRIVER": "dummy",
    "STORE": "none",
    "WINEDLLOVERRIDES": "version=n,b",
}
# For each game variable that depends on the machine, the harness variable that gives it.
MACHINE_VARIABLES = {
    "DISPLAY": "BH_LINUX_DISPLAY",
    "HOME": "BH_LINUX_RUN_HOME",
    "PROTONPATH": "BH_LINUX_PROTON_RUNNER",
    "WINEPREFIX": "BH_LINUX_WINE_PREFIX",
}
RESPONSE_LIMIT = 16_000_000
TOKEN_LIMIT = 4096
ENVIRONMENT_FILE_MODE = 0o600
# The commands get a fixed search path and nothing else from the harness's environment.
COMMAND_ENVIRONMENT = {"PATH": os.defpath}
INSTANCE = re.compile(r"[a-f0-9]{32}")
# What systemd knows about a game's unit just before the bridge stops it, kept beside the
# unit's environment file as `<instance><STOP_SNAPSHOT>`. The stop erases it: a transient
# unit unloads once it stops, taking its cgroup's memory counts with it. The worker reports
# these values after a failure and closes each one there. LoadState is kept because a unit
# that already ended on its own is unloaded and otherwise reads like a clean one.
STOP_SNAPSHOT = ".stop.json"
UNIT_PROPERTIES = ("LoadState", "ActiveState", "SubState", "Result", "ExecMainCode",
                   "ExecMainStatus", "MemoryPeak", "MemoryCurrent")
MEMORY_EVENTS = ("oom", "oom_kill", "max")
CGROUP_ROOT = Path("/sys/fs/cgroup")
# The unit's processes at the probe: how many its cgroup holds, and the names the kernel
# gives the first PROCESSES_NAMED of them, one per line. The worker counts the names on its
# list. The cap keeps the snapshot well inside the size both sides read.
PROCESS_VALUES = ("procs", "comms")
PROCESSES_NAMED = 64
PROC_ROOT = Path("/proc")
PID = re.compile(r"[1-9][0-9]{0,9}")
COMM_READ_LIMIT = 64
SNAPSHOT_READ_LIMIT = 4096
# The snapshot's own budget. systemd answers `systemctl show` from the state it holds in
# memory, well within a second on a healthy machine, so five seconds leaves room for a
# loaded one while a stalled systemd delays the stop behind it by that much at most, not by
# the launch timeout. The stop and its check keep the launch timeout.
STOP_PROBE_SECONDS = 5
SNAPSHOT_ATTEMPT = re.compile(r"[1-9][0-9]{0,5}")
# A Linux lock pins these files by the key holding each one's SHA256, and the mod tree as a
# whole. It has no bridge script, as the harness sends its own requests.
LOCKED_FILES = {GAME_EXECUTABLE: "game_sha256", "version.dll": "injector_sha256"}
LOCK_NAME = "environment.lock.json"
LOCK_SCHEMA_VERSION = 1
SHA256 = re.compile(r"[0-9a-f]{64}")


def wine_path(path) -> str:
    """A Linux path as the game sees it under Wine, written as the cloud worker writes it."""
    return "Z:" + str(path).replace("/", "\\")


def unit_name(instance_id: str) -> str:
    return f"bh-game-{instance_id}"


def read_regular(path, code: str, limit: int | None = None) -> bytes:
    """A regular file's bytes. A link in its place is refused, not followed, and a pipe in
    its place cannot block the open."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise NativeFailure(code) from None
        raise
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise NativeFailure(code)
        data = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise NativeFailure(code)
    return data


def usable(snapshot: dict) -> bool:
    """Whether a stop snapshot shows how systemd saw the unit: one holding its ActiveState."""
    return isinstance(snapshot.get("ActiveState"), str)


def previous_attempt(snapshot: dict | None) -> int:
    """The stop attempt an earlier snapshot names: 0 without one, and 1 when it names none
    that can be read, as some stop still took it."""
    if snapshot is None:
        return 0
    attempt = snapshot.get("attempt")
    return int(attempt) if isinstance(attempt, str) and SNAPSHOT_ATTEMPT.fullmatch(attempt) else 1


class LinuxBridge:
    """JSON-RPC over HTTP to a game in its own system unit, with an isolated launch identity."""

    def __init__(self, environment: Environment):
        self.env = environment
        self.root = Path(environment.runtime)
        self.calibration = False
        self.lock: dict | None = None
        self.instance_id: str | None = None
        # The game's environment files hold the token, so their directory is root's alone.
        self.private = ROOT / "private" / "linux-game"
        self.run = subprocess.run
        self.connect = http.client.HTTPConnection
        self.effective_user = os.geteuid
        self.account = pwd.getpwnam
        self.chown = os.fchown
        self.variables = os.environ
        self.clock = time.monotonic
        self.sleep = time.sleep
        # When a stop snapshot was taken, in whole seconds since the epoch.
        self.wall_clock = time.time
        self.cgroup_root = CGROUP_ROOT
        self.proc_root = PROC_ROOT

    def launch(self) -> dict:
        if self.effective_user() != 0:
            raise NativeFailure("LINUX_BRIDGE_REQUIRES_ROOT")
        machine = self._machine()
        memory_max = self._memory_max()
        self.lock = self.verify_files()
        token = self._token()
        self.instance_id = uuid.uuid4().hex
        settings = MOD_SETTINGS | RUNTIME_SETTINGS | machine | {
            "BH_CALIBRATION": "1" if self.calibration else "0",
            "BH_INSTANCE_ID": self.instance_id,
            "BH_RUNTIME": wine_path(self.root),
            "BH_TOKEN": token,
            "LOVELY_MOD_DIR": wine_path(self.root / MOD_DIRECTORY),
        }
        command = self._unit_command(self._write_environment(settings), memory_max)
        if self._command(command).returncode:
            raise NativeFailure("LINUX_GAME_START_FAILED")
        # Each readiness call gets only the startup budget left, so a stalled reply cannot
        # hold the launch past its deadline, and the pause between calls stops there too.
        deadline = self.clock() + self.env.launch_timeout_seconds
        while (left := deadline - self.clock()) > 0:
            try:
                state = self.rpc("bh_inspect", timeout=left)
                self.verify_identity(state)
            except (NativeFailure, NativeRejected):
                self.sleep(min(0.5, max(0.0, deadline - self.clock())))
            else:
                # A reply that verifies only once the deadline has passed is late, so it
                # is refused rather than accepted.
                if self.clock() < deadline:
                    return state
                break
        raise NativeFailure("NATIVE_STARTUP_HANDSHAKE_TIMEOUT")

    def _machine(self) -> dict[str, str]:
        values = {name: self.variables.get(source, "") for name, source in MACHINE_VARIABLES.items()}
        if not all(values.values()):
            raise NativeFailure("LINUX_MACHINE_VARIABLE_MISSING")
        return values

    def _memory_max(self) -> int:
        """The game's memory cap the worker set. A restore launches through a bridge of its
        own in the same harness, so it reads the same cap."""
        value = self.variables.get(GAME_MEMORY_VARIABLE, "")
        if not MEMORY_BYTES.fullmatch(value):
            raise NativeFailure("LINUX_GAME_MEMORY_MAX_INVALID")
        if int(value) < GAME_MEMORY_FLOOR:
            raise NativeFailure("LINUX_GAME_MEMORY_BELOW_FLOOR")
        return int(value)

    def _token(self) -> str:
        """The runtime's token, read as the Windows bridge script reads it."""
        try:
            token = read_regular(self.root / "token.txt", "LINUX_RUNTIME_TOKEN_UNAVAILABLE",
                                 TOKEN_LIMIT).decode("utf8").strip()
        except (OSError, ValueError):
            token = ""
        if not token:
            raise NativeFailure("LINUX_RUNTIME_TOKEN_UNAVAILABLE")
        return token

    def _write_environment(self, settings: dict[str, str]) -> Path:
        """The game's variables, in a file that systemd reads as root for the unit, so the
        token never appears in a command's arguments. Values are single-quoted, which systemd
        reads verbatim, so Wine paths keep their backslashes."""
        if any("'" in value or "\n" in value for value in settings.values()):
            raise NativeFailure("LINUX_ENVIRONMENT_FILE_UNSAFE")
        text = "".join(f"{name}='{value}'\n" for name, value in sorted(settings.items()))
        path = self._private_directory() / f"{self.instance_id}.env"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            descriptor = os.open(path, flags, ENVIRONMENT_FILE_MODE)
        except OSError:
            raise NativeFailure("LINUX_ENVIRONMENT_FILE_UNSAFE") from None
        with os.fdopen(descriptor, "w", encoding="utf8") as stream:
            os.fchmod(stream.fileno(), ENVIRONMENT_FILE_MODE)
            stream.write(text)
        return path

    def _private_directory(self) -> Path:
        try:
            self.private.mkdir(mode=0o700, parents=True, exist_ok=True)
            status = os.lstat(self.private)
        except OSError:
            raise NativeFailure("LINUX_ENVIRONMENT_FILE_UNSAFE") from None
        if not stat.S_ISDIR(status.st_mode) or status.st_mode & 0o077:
            raise NativeFailure("LINUX_ENVIRONMENT_FILE_UNSAFE")
        return self.private

    def _unit_command(self, environment_file: Path, memory_max: int) -> list[str]:
        """The cloud worker's unit for the game, without its output files and deadline."""
        return [
            "systemd-run",
            f"--unit={unit_name(self.instance_id)}",
            "--collect",
            f"--property=User={RUN_USER}",
            f"--property=WorkingDirectory={self.root}",
            "--property=UMask=0077",
            *(f"--property={limit}" for limit in GAME_LIMITS),
            f"--property=MemoryMax={memory_max}",
            f"--property=EnvironmentFile={environment_file}",
            "umu-run",
            str(self.root / GAME_EXECUTABLE),
        ]

    def _command(self, command: list[str], timeout: float | None = None
                 ) -> subprocess.CompletedProcess:
        """A command within `timeout` seconds, or within the launch timeout without one."""
        try:
            return self.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.env.launch_timeout_seconds if timeout is None else timeout,
                check=False,
                env=COMMAND_ENVIRONMENT,
            )
        except OSError as error:
            raise NativeFailure(f"LINUX_BRIDGE_OS_ERROR_{error.errno or 0}") from None
        except subprocess.TimeoutExpired:
            raise NativeFailure("LINUX_BRIDGE_TIMEOUT") from None

    @names_method
    def rpc(self, method: str, params: dict | None = None, request_id: str | None = None, *,
            timeout: float | None = None):
        if method not in RPC_METHODS:
            raise NativeFailure("METHOD_FORBIDDEN", name="HARNESS_FAULT")
        request = {
            "jsonrpc": "2.0",
            "id": request_id or uuid.uuid4().hex,
            "method": method,
            "params": params or {},
        }
        body = {**request, "params": {**request["params"], "_bh_token": self._token()}}
        response = self._post(json.dumps(body).encode("utf8"), timeout=timeout)
        if not isinstance(response, dict):
            raise NativeFailure("RPC_RESPONSE_INVALID")
        if response.get("id") != request["id"]:
            raise NativeFailure("RPC_RESPONSE_ID_MISMATCH")
        if "error" in response:
            raise_rpc_error(response["error"])
        if "result" not in response:
            raise NativeFailure("RPC_RESPONSE_INVALID")
        return response["result"]

    def _post(self, body: bytes, *, timeout: float | None = None):
        """One request and its decoded reply, within the HTTP timeout or the caller's own
        timeout when it gives one. A failure once the request may have gone out leaves its
        outcome unknown, so the harness's request-status recovery decides it."""
        timeout = self.env.http_timeout_seconds if timeout is None else timeout
        deadline = self.clock() + timeout
        connection = self.connect(LOOPBACK, API_PORT, timeout=timeout)
        try:
            connection.request("POST", "/", body=body, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise NativeFailure("RPC_TRANSPORT_UNKNOWN")
            data = bytearray()
            while chunk := response.read1(65536):
                data.extend(chunk)
                if len(data) > RESPONSE_LIMIT:
                    raise NativeFailure("NATIVE_RESPONSE_TOO_LARGE")
                if self.clock() > deadline:
                    raise NativeFailure("RPC_TRANSPORT_UNKNOWN")
            return json.loads(data.decode("utf8").lstrip("﻿"))
        except (OSError, http.client.HTTPException, ValueError):
            raise NativeFailure("RPC_TRANSPORT_UNKNOWN") from None
        finally:
            connection.close()

    def _close_rpc(self):
        """Each request has its own connection, so there is nothing to close."""

    def verify_files(self) -> dict:
        self.lock = verify_files(self.env, platform="linux")
        return self.lock

    def write_lock(self, bundle_sha256: str) -> dict:
        """The runtime's lock, from its files: the game executable, the injector and the mod
        tree, and the SHA256 of the bundle they came in. The private lock must not exist
        yet. The runtime's copy, which the game loads, replaces any the bundle carried."""
        if self.effective_user() != 0:
            raise NativeFailure("LINUX_BRIDGE_REQUIRES_ROOT")
        if not SHA256.fullmatch(bundle_sha256):
            raise NativeFailure("LINUX_LOCK_BUNDLE_INVALID")
        try:
            account = self.account(RUN_USER)
        except KeyError:
            raise NativeFailure("LINUX_RUN_USER_MISSING") from None
        lock = {"schema_version": LOCK_SCHEMA_VERSION, "platform": "linux",
                "identity": "BalatroHorizons"}
        for name, key in LOCKED_FILES.items():
            try:
                data = read_regular(self.root / name, "LINUX_LOCK_RUNTIME_INCOMPLETE")
            except OSError:
                raise NativeFailure("LINUX_LOCK_RUNTIME_INCOMPLETE") from None
            lock[key] = hashlib.sha256(data).hexdigest()
        if not (self.root / MOD_DIRECTORY).is_dir():
            raise NativeFailure("LINUX_LOCK_RUNTIME_INCOMPLETE")
        lock["mods_sha256"] = instrument_hash(self.root / MOD_DIRECTORY)
        lock["bundle_sha256"] = bundle_sha256
        text = json.dumps(lock, indent=2) + "\n"
        self._write_private_lock(text)
        self._write_runtime_lock(text, account)
        return {"locked": True}

    def _write_private_lock(self, text: str) -> None:
        path = _manifest_path(self.env, None)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:
            raise NativeFailure("LINUX_LOCK_EXISTS") from None
        with os.fdopen(descriptor, "w", encoding="utf8") as stream:
            stream.write(text)

    def _write_runtime_lock(self, text: str, account) -> None:
        """Written beside the copy as a new file, handed to the run user, then renamed over
        the copy, so the game never reads half of it and a link in its place is replaced."""
        partial = self.root / f".{LOCK_NAME}.{uuid.uuid4().hex}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(partial, flags, 0o600), "w", encoding="utf8") as stream:
            self.chown(stream.fileno(), account.pw_uid, account.pw_gid)
            stream.write(text)
        os.replace(partial, self.root / LOCK_NAME)

    def verify_identity(self, state: dict) -> None:
        verify_identity(
            state,
            instance_id=self.instance_id,
            lock=self.lock,
            calibration=self.calibration,
        )

    def read_checkpoint(self, path: Path) -> bytes:
        """A checkpoint the game saved. The run user can write in its directory, so a link
        in the file's place is refused rather than followed as root."""
        return read_regular(path, "LINUX_CHECKPOINT_UNSAFE")

    def write_checkpoint(self, path: Path, data: bytes) -> None:
        """A checkpoint for the game to load: a new file, handed to the run user."""
        try:
            account = self.account(RUN_USER)
        except KeyError:
            raise NativeFailure("LINUX_RUN_USER_MISSING") from None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:
            raise NativeFailure("LINUX_CHECKPOINT_UNSAFE") from None
        with os.fdopen(descriptor, "wb") as stream:
            self.chown(stream.fileno(), account.pw_uid, account.pw_gid)
            stream.write(data)

    def stop(self) -> dict:
        """Stops this launch's unit or, with none, each unit whose environment file remains,
        so a later process can stop a game it did not launch. A unit's file goes only once
        the unit is confirmed stopped."""
        try:
            for instance_id in [self.instance_id] if self.instance_id else self._recorded():
                unit = unit_name(instance_id)
                self._keep_stop_snapshot(instance_id, unit)
                # Its exit is not read: stopping a unit that is already gone fails, and the
                # check after it decides. A check that fails never reads as stopped.
                self._command(["systemctl", "stop", unit])
                active = self._command(["systemctl", "is-active", "--quiet", unit]).returncode
                if active not in STOPPED_EXITS:
                    raise NativeFailure("LINUX_GAME_STOP_UNCONFIRMED")
                (self.private / f"{instance_id}.env").unlink(missing_ok=True)
            return {"stopped": True}
        finally:
            self.instance_id = None

    def _keep_stop_snapshot(self, instance_id: str, unit: str) -> None:
        """Keeps the unit's state and memory counts as systemd and its cgroup give them,
        unchecked, with the stop attempt that took them and when: the worker closes each
        value when it reports them. The first usable snapshot of an instance stays, as a
        later stop finds the unit already gone. No failure here may keep the stop from going
        ahead, and a stalled systemd holds it back by STOP_PROBE_SECONDS at most."""
        path = self.private / f"{instance_id}{STOP_SNAPSHOT}"
        kept = self._kept_snapshot(path)
        if kept is not None and usable(kept):
            return
        snapshot = {"attempt": str(previous_attempt(kept) + 1),
                    "at": str(int(self.wall_clock())), **self._unit_values(unit)}
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            descriptor = os.open(path, flags, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(snapshot))
        except OSError:
            pass

    def _kept_snapshot(self, path: Path) -> dict | None:
        """The snapshot an earlier stop kept: None without one, and empty when it cannot be
        read, which counts as unusable."""
        try:
            kept = json.loads(read_regular(path, "LINUX_STOP_SNAPSHOT_UNSAFE",
                                           SNAPSHOT_READ_LIMIT))
        except FileNotFoundError:
            return None
        except (NativeFailure, OSError, ValueError):
            return {}
        return kept if isinstance(kept, dict) else {}

    def _unit_values(self, unit: str) -> dict[str, str]:
        """The unit's properties, its cgroup's memory events and its processes, without
        those a read that failed or timed out could not give. Each cgroup read stands
        alone, so one that fails leaves the other's values in."""
        values: dict[str, str] = {}
        try:
            shown = self._command(["systemctl", "show",
                                   f"--property={','.join(UNIT_PROPERTIES)},ControlGroup",
                                   f"{unit}.service"], timeout=STOP_PROBE_SECONDS)
            if shown.returncode == 0:
                values = dict(line.split("=", 1) for line in shown.stdout.decode().splitlines()
                              if "=" in line)
        except (NativeFailure, OSError, ValueError):
            pass
        group = self._cgroup(values.pop("ControlGroup", ""))
        for read in (self._memory_events, self._processes):
            try:
                values |= read(group) if group else {}
            except (NativeFailure, OSError, ValueError):
                pass
        return {name: values[name] for name in (*UNIT_PROPERTIES, *MEMORY_EVENTS,
                                                *PROCESS_VALUES) if name in values}

    def _cgroup(self, group: str) -> Path | None:
        """The unit's cgroup folder. The path is systemd's own, but it is still kept inside
        the cgroup tree, as root reads it."""
        if not group.startswith("/") or ".." in Path(group).parts:
            return None
        return self.cgroup_root / group.lstrip("/")

    def _memory_events(self, cgroup: Path) -> dict[str, str]:
        """The cgroup's oom, oom_kill and max counts."""
        text = read_regular(cgroup / "memory.events", "LINUX_CGROUP_UNREADABLE",
                            SNAPSHOT_READ_LIMIT).decode()
        counts = dict(line.split(" ", 1) for line in text.splitlines() if " " in line)
        return {name: counts[name] for name in MEMORY_EVENTS if name in counts}

    def _processes(self, cgroup: Path) -> dict[str, str]:
        """How many processes the cgroup holds, and the kernel's names for the first
        PROCESSES_NAMED of them. A process that is gone, or whose name cannot be read, is
        left out of the names but not the count."""
        pids = read_regular(cgroup / "cgroup.procs", "LINUX_CGROUP_UNREADABLE",
                            SNAPSHOT_READ_LIMIT).decode().split()
        names = []
        for pid in pids[:PROCESSES_NAMED]:
            if not PID.fullmatch(pid):
                continue
            try:
                comm = read_regular(self.proc_root / pid / "comm", "LINUX_PROC_UNREADABLE",
                                    COMM_READ_LIMIT)
            except (NativeFailure, OSError):
                continue
            names.append(comm.decode(errors="replace").strip())
        return {"procs": str(len(pids)), "comms": "\n".join(names)}

    def _recorded(self) -> list[str]:
        if not self.private.is_dir():
            return []
        return sorted(
            path.stem for path in self.private.glob("*.env") if INSTANCE.fullmatch(path.stem)
        )

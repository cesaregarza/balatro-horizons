"""SSH to a run's Droplet through the system OpenSSH client, with one fixed set of options.

Every connection checks the host key strictly against the run's pin and offers only the
controller's registered key. OpenSSH sends a command, or its stdin, only after both the
host key and the login have verified, so a mismatch sends nothing.
"""

import subprocess
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

CONNECT_SECONDS = 10
ALIVE_SECONDS = 10
ALIVE_COUNT = 3
# OpenSSH exits 255 for its own errors. The remote commands sent here never do.
SSH_ERROR = 255
MISMATCH_SIGNS = (
    "Host key verification failed",
    "REMOTE HOST IDENTIFICATION HAS CHANGED",
    "no matching host key type found",
)

Outcome = Literal["ok", "unreachable", "host_key_mismatch", "failed", "timed_out"]
# Both come before the pinned key is served, so both wait for the boot timeout.
RETRIED = ("unreachable", "host_key_mismatch")


class Transport(Protocol):
    """Runs one OpenSSH client program; tests substitute a fake. `stdout`, when given, is
    the file the program's output goes to. `start` leaves a program running, such as a
    model run's tunnel."""

    def run(self, argv: list[str], *, stdin: bytes | Path | None = None,
            stdout: Path | None = None, timeout: float) -> subprocess.CompletedProcess: ...

    def start(self, argv: list[str]) -> subprocess.Popen: ...


class OpenSsh:
    def run(self, argv, *, stdin=None, stdout=None, timeout):
        """Run with a timeout. stdin streams from a file, and stdout to one when a path is
        given, so neither a large push nor a large copy is ever in memory."""
        with ExitStack() as files:
            if isinstance(stdin, Path):
                streams = {"stdin": files.enter_context(stdin.open("rb"))}
            else:
                streams = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
            streams["stdout"] = (subprocess.PIPE if stdout is None
                                 else files.enter_context(stdout.open("wb")))
            return subprocess.run(argv, stderr=subprocess.PIPE, timeout=timeout, check=False,
                                  **streams)

    def start(self, argv):
        """Start the program with no stream attached, and leave it running."""
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)


@dataclass(frozen=True)
class Reply:
    outcome: Outcome
    stdout: bytes = b""

    @property
    def ok(self):
        return self.outcome == "ok"


def ssh_options(key_path, known_hosts):
    """No config file, the pinned host key only, the access key only, and bounded waits."""
    return [
        "-F", "none",
        "-i", str(key_path),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", f'UserKnownHostsFile="{known_hosts}"',
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "HostKeyAlgorithms=ssh-ed25519",
        "-o", "UpdateHostKeys=no",
        "-o", "CheckHostIP=no",
        "-o", f"ConnectTimeout={CONNECT_SECONDS}",
        "-o", f"ServerAliveInterval={ALIVE_SECONDS}",
        "-o", f"ServerAliveCountMax={ALIVE_COUNT}",
    ]


def ssh(transport, key_path, known_hosts, address, command, *, stdin=None, stdout=None,
        timeout):
    """Run one remote command as root; the address follows `--`, so it is never an option.
    Output streamed to `stdout` is in that file, not in the reply."""
    argv = ["ssh", *ssh_options(key_path, known_hosts), "--", f"root@{address}", command]
    streams = {"stdin": stdin} if stdout is None else {"stdin": stdin, "stdout": stdout}
    try:
        completed = transport.run(argv, **streams, timeout=timeout)
    except subprocess.TimeoutExpired:
        return Reply("timed_out")
    return Reply(classify(completed), completed.stdout or b"")


def tunnel_argv(key_path, known_hosts, address, remote_socket, local_socket):
    """A model run's tunnel: no command, the worker's socket on the Droplet forwarded to
    the proxy's on the controller, and an exit if the forward fails."""
    return ["ssh", *ssh_options(key_path, known_hosts), "-N",
            "-o", "ExitOnForwardFailure=yes", "-R", f"{remote_socket}:{local_socket}",
            "--", f"root@{address}"]


def classify(completed):
    if completed.returncode == 0:
        return "ok"
    if completed.returncode != SSH_ERROR:
        return "failed"
    stderr = completed.stderr.decode(errors="replace")
    return "host_key_mismatch" if any(sign in stderr for sign in MISMATCH_SIGNS) else "unreachable"

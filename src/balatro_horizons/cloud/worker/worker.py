"""The worker: install the game and the harness on this Droplet, then run one harness
episode or certify the runtime, and report.

The controller copies this file, the stages both jobs share, the job's own stages and the
pins here, with the bundle, the harness and a play job's certificate, then starts it as
root with systemd-run. It uses only the standard library and imports nothing from the
controller's package. It writes its status file, which the controller reads over SSH, as
each stage starts, on each heartbeat while the battery or the episode runs, and at the
end. A failure writes `failed` with the stage and a short reason, then the worker exits.
The runtime's token is made here and never leaves the Droplet.
"""

import argparse
import errno
import hashlib
import importlib.util
import json
import os
import re
import secrets
import selectors
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

RUN_USER = "player"
APT_SECONDS = 900
COMMAND_SECONDS = 120
DISPLAY_SECONDS = 15
TAIL_CHARS = 2000
EVIDENCE_FILES = ("display.out", "display.err")
BUNDLE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# A long harness command rewrites the status at least this often while it runs.
BEAT_SECONDS = 30
BUILD_ID = re.compile(r"\b\d+\.\d+\.\d{8}\.\d+\b")
# Each job's own stages, in the file of this name beside the worker.
KIND_FILES = {"play": "episode", "certify": "certify", "check": "check"}
# A play job's episode: the heuristic on the smoke config unless the job names others. Any
# other agent is a model, which needs both caps.
HEURISTIC = "heuristic"
SMOKE_CONFIG = "configs/smoke.yaml"
AGENT = re.compile(r"[A-Za-z0-9_-]{1,80}")
# A deck or stake name, in the catalog's shape; the play job checks the catalog itself.
CHOICE_NAME = re.compile(r"[A-Z_]{1,32}")
# A seeded play job's study policies, as the harness's `bh run --soul-check` takes them; the
# worker imports nothing of the harness, so a test pins these to its own.
SOUL_POLICIES = ("no-soul-v1",)
# The controller's run ID, in the ledger's shape: the one thing a policy's attestation names
# of the run.
RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A path inside the harness: no part is empty, starts with a dot, or leaves it.
CONFIG_PATH = re.compile(r"(?:[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}/){0,8}"
                         r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")

# The launch recipe, as the pilot ran it. The variable names are the game's and the mod's own.
GAME_EXECUTABLE = "Balatro.exe"
MOD_DIRECTORY = "Mods"
DISPLAY = ":99"
XVFB = ("Xvfb", DISPLAY, "-screen", "0", "1280x720x24", "-nolisten", "tcp")
RUNTIME_SETTINGS = {
    "BH_CALIBRATION": "0",
    "BH_ISOLATED_RUNTIME": "1",
    "DISPLAY": DISPLAY,
    "GALLIUM_DRIVER": "llvmpipe",
    "GAMEID": "umu-default",
    "LIBGL_ALWAYS_SOFTWARE": "1",
    "LP_NUM_THREADS": "2",
    "SDL_AUDIODRIVER": "dummy",
    "STORE": "none",
    "WINEDLLOVERRIDES": "version=n,b",
}
STARTUP_SECONDS = 180
GLXINFO_SECONDS = 20
CLOUD_INIT_SECONDS = 30
# The stages whose games the Linux bridge launches, each in its own unit.
BRIDGE_STAGES = ("battery", "episode")
# A seeded play job's mark that its game crossed the boundary, beside the worker, written by
# `bh run` before the game's first action.
BOUNDARY_NAME = "boundary"
# The exits of `systemctl is-active` that report a unit stopped: 3 for one that is not
# active, and 4 for one it does not know, as a stopped transient unit is unloaded.
STOPPED_EXITS = (3, 4)
# A diagnostic that cannot be read.
UNAVAILABLE = "unavailable"


class StageFailed(Exception):
    """Ends the current stage; the message is the reason the status file reports."""


class Layout:
    """Where things live on the Droplet; tests point it at a temporary directory.

    The worker's own files are root-only. Everything the game uses is under the run's home.
    """

    def __init__(self, worker=Path("/var/lib/bh-worker"), home=Path("/srv/player"),
                 display_socket=Path("/tmp/.X11-unix/X99"), cgroup_root=Path("/sys/fs/cgroup"),
                 owner=0):
        self.worker = worker
        self.home = home
        self.display_socket = display_socket
        self.cgroup_root = cgroup_root
        # The user the worker runs as, which owns its files and a model run's socket.
        self.owner = owner
        self.status = worker / "status.json"
        self.log = worker / "worker.log"
        self.downloads = worker / "downloads"
        self.staged_runner = worker / "staging/runner"
        self.staged_bundle = worker / "staging/bundle"
        self.runners = home / "runners"
        self.game = home / "game"
        self.prefix = home / "prefix"
        self.evidence = home / "evidence"


class Machine:
    """This Droplet: commands, downloads and the display socket."""

    def run(self, argv, *, timeout=COMMAND_SECONDS, check=True, env=None):
        """A command named by its program's file name, as a failure reports it."""
        name = os.path.basename(argv[0])
        log("run " + name)
        try:
            completed = subprocess.run(argv, capture_output=True, timeout=timeout, check=False,
                                       env=None if env is None else os.environ | env)
        except subprocess.TimeoutExpired:
            raise StageFailed(f"{name} timed out") from None
        except OSError:
            raise StageFailed(f"{name} could not start") from None
        if completed.returncode != 0:
            log(f"{name} exit {completed.returncode}: "
                + completed.stderr.decode(errors="replace")[-500:])
        if check and completed.returncode != 0:
            raise StageFailed(f"{name} exit {completed.returncode}")
        return completed

    def read_output(self, argv, *, timeout, limit):
        """A read-only command's output, at most `limit` bytes of it, and whether it was cut
        there, the command then being stopped; None when it cannot start, exits non-zero, or
        is still running after `timeout` seconds."""
        log("run " + os.path.basename(argv[0]))
        deadline = time.monotonic() + timeout
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
        except OSError:
            return None
        try:
            data = read_until(process.stdout, deadline, limit)
            if data is None or len(data) >= limit:
                return None if data is None else (data, True)
            process.wait(timeout=max(deadline - time.monotonic(), 0))
            return (data, False) if process.returncode == 0 else None
        except subprocess.TimeoutExpired:
            return None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()

    def watch(self, argv, *, env, cwd, beat, every=BEAT_SECONDS):
        """A long command with exactly `env` and its output dropped, calling `beat` each time
        `every` seconds pass while it runs; its exit status. Any error stops it."""
        name = os.path.basename(argv[0])
        log("run " + name)
        try:
            process = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise StageFailed(f"{name} could not start") from None
        try:
            while True:
                try:
                    return process.wait(timeout=every)
                except subprocess.TimeoutExpired:
                    beat()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def download(self, url, path, limit):
        """Stop as soon as the file outgrows its pinned size."""
        copied = 0
        try:
            with urllib.request.urlopen(url, timeout=60) as response, path.open("wb") as out:
                while chunk := response.read(1 << 20):
                    copied += len(chunk)
                    if copied > limit:
                        raise StageFailed(f"{path.name} larger than pinned")
                    out.write(chunk)
        except OSError:
            raise StageFailed(f"{path.name} download failed") from None

    def unit_active(self, unit):
        """Whether the unit runs. A check that fails raises, so it never reads as stopped."""
        code = self.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode
        if code not in (0, *STOPPED_EXITS):
            raise StageFailed(f"systemctl exit {code}")
        return code == 0

    def display_answers(self, path):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(2)
            try:
                probe.connect(str(path))
            except OSError:
                return False
        return True

    def sleep(self, seconds):
        time.sleep(seconds)


class Worker:
    def __init__(self, machine, layout, clock=lambda: datetime.now(UTC)):
        self.machine = machine
        self.layout = layout
        self.clock = clock
        self.token = secrets.token_hex(32)
        self.job = self.pins = self.setup = self.kind_stages = self.diagnostics = None
        self.status = {"stage": "packages", "state": "running", "reason": None,
                       "started_at": {}, "observed": {}}

    def stages(self):
        setup = self.setup
        return (("packages", self.install_packages), ("dependencies", self.install_dependencies),
                ("bundle", self.unpack_bundle), ("harness", setup.unpack_harness),
                ("user", self.create_user), ("display", self.start_display),
                ("lock", setup.lock), *self.kind_stages.stages())

    def run(self, job, pins):
        """Every stage in order, then the final report; the exit status is 0 only once the
        episode, or the battery, has finished. The failure diagnostics, the shared stages and
        the job's own load first, so a missing one costs no install."""
        self.job, self.pins = job, pins
        base = sys.modules[__name__]
        try:
            self.diagnostics = load_beside("diagnostics").FailureDiagnostics(self, base)
            self.setup = load_beside("harness_setup").HarnessSetup(self, base)
            self.kind_stages = load_beside(KIND_FILES[job.kind]).KindStages(self, base,
                                                                           self.setup)
        except StageFailed as failure:
            return self.abort("packages", str(failure))
        for stage, action in self.stages():
            self.begin(stage)
            try:
                action()
            except StageFailed as failure:
                return self.finish("failed", str(failure))
            except Exception as error:
                return self.finish("failed", f"unexpected {type(error).__name__}")
        return self.finish("finished")

    def abort(self, stage, reason):
        self.begin(stage)
        return self.finish("failed", reason)

    def begin(self, stage):
        log("stage " + stage)
        self.status["stage"] = stage
        self.status["started_at"][stage] = self.clock().isoformat()
        self.write_status()

    def finish(self, state, reason=None):
        """The final report. A failure adds its evidence. Once the job's last stage began,
        its archive is packed first, so the controller finds it once the status is final.
        What a finished job cannot pack fails its last stage instead; a failed stage keeps
        its own reason."""
        self.status.update(state=state, reason=reason and self.closed(reason)[:200],
                           finished_at=self.clock().isoformat())
        self.status["observed"].update(self.observe())
        if state == "failed":
            self.describe_failure()
        problem = self.bring_home()
        if problem and state == "finished":
            state = "failed"
            self.status.update(state=state, reason=self.closed(problem))
            self.describe_failure()
        if self.seeded and self.kind_stages is not None:
            # Once its archive is packed, on success and on failure alike.
            self.status["observed"]["check_cleanup"] = self.kind_stages.cleanup()
        self.write_status()
        return 0 if state == "finished" else 1

    def bring_home(self):
        """What the controller copies: the job's archive, the battery's evidence or the
        episode's store, packed once that stage began. None once packed or when there is
        none."""
        if self.kind_stages is None:
            return None
        last, _ = self.kind_stages.stages()[-1]
        if last not in self.status["started_at"]:
            return None
        problem = self.kind_stages.pack()
        return problem and f"evidence not packed: {problem}"

    def closed(self, reason):
        """The reason, or for a job whose stages close their reasons, the closed one."""
        close = getattr(self.kind_stages, "closed_reason", None)
        return reason if close is None else close(reason)

    def describe_failure(self):
        """The log tails, and for a failure in the battery or the episode, how the Linux
        bridge's game units stand, how large the game's request ledger grew and a closed
        summary of the game's own log. Each is collected on its own and none can raise, so
        a diagnostic that fails reads unavailable and never changes the failure, the
        packing or the final status. A check job reports no tails, which could hold a seed,
        and reads its diagnostics itself, before its stage deletes the files they read. A
        seeded play job reports no tails either; its cleanup follows its packing."""
        log("failed: " + self.status["reason"])
        if self.job and self.job.kind == "check":
            return
        if self.status["stage"] in BRIDGE_STAGES:
            self.status["observed"] |= self.diagnostics.observed()
        if not self.seeded:
            self.status["evidence"] = self.evidence()

    @property
    def seeded(self):
        return bool(self.job and getattr(self.job, "seeded", False))

    def write_status(self):
        """Every status a seeded job writes once its game crossed the boundary carries the
        mark, and one whose mark can't be checked carries it too, so none can drop it."""
        if self.seeded:
            try:
                os.lstat(self.layout.worker / BOUNDARY_NAME)
                self.status["boundary"] = "crossed"
            except FileNotFoundError:
                pass
            except OSError:
                self.status["boundary"] = "crossed"
        write_private(self.layout.status, json.dumps(self.status, sort_keys=True))

    def install_packages(self):
        # cloud-init may still be finishing, and first-boot timers can hold the dpkg lock.
        self.machine.run(["cloud-init", "status", "--wait"], timeout=APT_SECONDS, check=False)
        # Its final status is the only record of whether the user data's command failed.
        self.status["observed"]["cloud_init"] = self.capture(
            ["cloud-init", "status", "--long"], CLOUD_INIT_SECONDS)
        self.machine.run(["dpkg", "--add-architecture", "i386"])
        self.apt("update")
        self.apt("install", "-y", *self.pins["apt_packages"])

    def apt(self, *arguments):
        self.machine.run(["apt-get", "-o", "DPkg::Lock::Timeout=600", *arguments],
                         timeout=APT_SECONDS, env={"DEBIAN_FRONTEND": "noninteractive"})

    def install_dependencies(self):
        """Every pinned file, uv among them, is downloaded and checked before any is
        installed or unpacked."""
        self.layout.downloads.mkdir(parents=True, exist_ok=True)
        files = []
        for pin in self.pins["downloads"] + [self.pins["uv"] | {"use": "uv"}]:
            path = self.layout.downloads / pin["name"]
            self.machine.download(pin["url"], path, pin["bytes"])
            verify(path, pin["bytes"], pin["sha256"])
            files.append((pin["use"], path))
        self.apt("install", "-y", *(str(path) for use, path in files if use == "package"))
        runner = next(path for use, path in files if use == "runner")
        # The runner's own top directory is dropped, so its path never depends on it.
        self.unpack(runner, self.layout.staged_runner, "--strip-components=1")
        if not (self.layout.staged_runner / "proton").is_file():
            raise StageFailed("runner has no proton script")
        self.setup.install_uv(next(path for use, path in files if use == "uv"))

    def unpack_bundle(self):
        bundle = self.layout.worker / self.job.bundle_name
        verify(bundle, self.job.bundle_bytes, self.job.bundle_sha256)
        self.unpack(bundle, self.layout.staged_bundle)
        self.staged_game()

    def unpack(self, archive, destination, *options):
        destination.mkdir(parents=True)
        self.machine.run(["tar", "--extract", f"--file={archive}", f"--directory={destination}",
                          "--no-same-owner", *options], timeout=APT_SECONDS)

    def staged_game(self):
        """The bundle's top level is the game directory: the executable and the mod directory."""
        game = self.layout.staged_bundle
        if not (game / GAME_EXECUTABLE).is_file():
            raise StageFailed("bundle has no game executable")
        if not (game / MOD_DIRECTORY).is_dir():
            raise StageFailed("bundle has no mod directory")
        return game

    def create_user(self):
        if self.machine.run(["id", "-u", RUN_USER], check=False).returncode != 0:
            self.machine.run(["useradd", "--home-dir", str(self.layout.home), "--create-home",
                              "--shell", "/bin/bash", "--user-group", RUN_USER])
        self.layout.runners.mkdir(parents=True, exist_ok=True)
        os.rename(self.layout.staged_runner, self.layout.runners / runner_name(self.pins))
        os.rename(self.staged_game(), self.layout.game)
        self.layout.evidence.mkdir(mode=0o700)
        for name in EVIDENCE_FILES:
            (self.layout.evidence / name).touch(mode=0o600)
        self.machine.run(["chown", "-R", f"{RUN_USER}:{RUN_USER}", str(self.layout.home)])

    def start_display(self):
        """Xvfb in its own unit, then a bounded check that display :99 answers."""
        self.start_unit("bh-display", XVFB, "display", self.layout.home)
        give_up = self.clock() + timedelta(seconds=DISPLAY_SECONDS)
        while not self.machine.display_answers(self.layout.display_socket):
            if not self.machine.unit_active("bh-display"):
                raise StageFailed("display exited")
            if self.clock() >= give_up:
                raise StageFailed("display did not answer")
            self.machine.sleep(0.5)
        settings = [f"{name}={value}" for name, value in RUNTIME_SETTINGS.items()]
        glxinfo = ["runuser", "-u", RUN_USER, "--", "env", "-i", "PATH=/usr/bin:/bin",
                   *settings, "glxinfo", "-B"]
        self.status["observed"]["renderer"] = self.capture(glxinfo, GLXINFO_SECONDS)

    def start_unit(self, unit, command, output, directory):
        """A transient unit as the run's user that ends by the run's deadline at the latest."""
        evidence = self.layout.evidence
        self.machine.run([
            "systemd-run", f"--unit={unit}", "--collect", f"--property=User={RUN_USER}",
            f"--property=WorkingDirectory={directory}",
            f"--property=RuntimeMaxSec={self.seconds_left()}", "--property=UMask=0077",
            f"--property=StandardOutput=file:{evidence / (output + '.out')}",
            f"--property=StandardError=file:{evidence / (output + '.err')}", *command,
        ])

    def seconds_left(self):
        """Whole seconds left to the run's own deadline; past it, nothing starts."""
        left = int((self.job.deadline - self.clock()).total_seconds())
        if left <= 0:
            raise StageFailed("deadline passed")
        return left

    def capture(self, command, timeout):
        """A diagnostic command's exit status and capped output; its failure is never fatal."""
        try:
            completed = self.machine.run(command, timeout=timeout, check=False)
        except StageFailed as failure:
            return f"unavailable: {failure}"
        output = completed.stdout.decode(errors="replace")
        return f"exit {completed.returncode}: {output}"[:TAIL_CHARS]

    def observe(self):
        """What this run actually got: steamrt4 and the apt packages are not pinned."""
        observed = {"kernel": os.uname().release}
        for name, read in (("packages_sha256", self.package_digest), ("steamrt4", self.steamrt4)):
            try:
                observed[name] = read()
            except (OSError, StageFailed):
                observed[name] = "unavailable"
        return observed

    def package_digest(self):
        """A digest of every installed package and version, sorted."""
        command = ["dpkg-query", "-W", "-f", "${binary:Package}=${Version}\\n"]
        completed = self.machine.run(command)
        listing = completed.stdout.decode(errors="replace").split("\n")
        return hashlib.sha256("\n".join(sorted(filter(None, listing))).encode()).hexdigest()

    def steamrt4(self):
        """The runtime builds umu fetched, read from its version files, whose format is unpinned."""
        umu = self.layout.home / ".local/share/umu"
        found = []
        for path in sorted(umu.glob("VERSIONS.txt")) + sorted(umu.glob("*/VERSIONS.txt")):
            builds = sorted(set(BUILD_ID.findall(path.read_text(errors="replace"))))
            found.append(f"{path.parent.name}: {' '.join(builds) or 'no build id'}")
        return "; ".join(found)[:TAIL_CHARS] or "not found"

    def evidence(self):
        """Capped log tails, with the token taken out: the worker's and the display's."""
        files = {"stage_log": self.layout.log,
                 "display_stderr": self.layout.evidence / "display.err"}
        tails = {name: guarded(f"evidence.{name}", self.file_tail, path)
                 for name, path in files.items()}
        return {name: text for name, text in tails.items() if text is not None}

    def file_tail(self, path):
        """A file's redacted tail, or None when there is no such file."""
        return self.redact(tail(path)) if path.is_file() else None

    def redact(self, text):
        # The tail is cut after redacting, so a token split at its start cannot survive.
        return text.replace(self.token, "[token]")[-TAIL_CHARS:]


def verify(path, size, sha256):
    """Size first, then the SHA256 read in chunks."""
    if path.stat().st_size != size:
        raise StageFailed(f"{path.name} size mismatch")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    if digest.hexdigest() != sha256:
        raise StageFailed(f"{path.name} sha256 mismatch")


def error_code(error):
    """An OSError is named by its errno, such as ENOSPC; anything else, by its type."""
    code = isinstance(error, OSError) and errno.errorcode.get(error.errno)
    return code or type(error).__name__


def regular(path):
    """Whether `path` is a regular file itself, not a link to one."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def runner_name(pins):
    runner = next(pin for pin in pins["downloads"] if pin["use"] == "runner")
    return runner["name"].removesuffix(".tar.gz")


def write_private(path, text):
    """Owner-only, written beside the target and renamed, so a reader never sees half."""
    partial = path.with_name(path.name + ".part")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(text)
    os.replace(partial, path)


def tail(path):
    with path.open("rb") as stream:
        return stream_tail(stream)


def stream_tail(stream):
    return read_tail(stream, TAIL_CHARS * 2)[0].decode(errors="replace")


def read_tail(stream, limit):
    """The last `limit` bytes at most, as the file's size gave them when this began, and
    whether they start past the file's start. The read never asks for more than it sought
    back over, so a file that grows meanwhile costs no more."""
    size = os.fstat(stream.fileno()).st_size
    start = max(size - limit, 0)
    stream.seek(start)
    return stream.read(size - start), start > 0


def read_until(stream, deadline, limit):
    """A pipe's bytes until it closes or `limit` bytes have come, or None when the monotonic
    `deadline` passes first."""
    data = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while len(data) < limit:
            left = deadline - time.monotonic()
            if left <= 0 or not selector.select(left):
                return None
            chunk = os.read(stream.fileno(), min(64 * 1024, limit - len(data)))
            if not chunk:
                break
            data += chunk
    return bytes(data)


def guarded(field, collect, *arguments, fallback=UNAVAILABLE):
    """What `collect` gives, or `fallback` when it fails in any way. The log names the field
    alone: an error's text could hold a path or the game's own output."""
    try:
        return collect(*arguments)
    except Exception:
        log(f"{field} unavailable")
        return fallback


def log(message):
    print(f"{datetime.now(UTC).isoformat()} {message}", flush=True)


def load_beside(name):
    """The shared stages, or a job's own, beside this file. One that cannot load is a named
    failure."""
    # `python3 -I` keeps this directory off the import path, so each loads by its path.
    path = Path(__file__).with_name(f"{name}.py")
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        raise StageFailed(f"{name} unreadable") from None
    return module


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        """A bad argument is reported in the status file, never by a bare exit."""
        raise StageFailed("bad arguments")


def parse_job(argv):
    """The job, the harness archive's descriptor, and for a play or check job only, the
    certificate's and the config, with a play job's agent, a model's two caps and its deck
    and stake."""
    parser = Arguments(prog="worker", add_help=False)
    parser.add_argument("--kind", choices=tuple(KIND_FILES), default="play")
    parser.add_argument("--harness-bytes", type=int, required=True)
    parser.add_argument("--harness-sha256", required=True)
    parser.add_argument("--certificate-bytes", type=int)
    parser.add_argument("--certificate-sha256")
    parser.add_argument("--config", default=SMOKE_CONFIG)
    parser.add_argument("--agent", default=HEURISTIC)
    parser.add_argument("--max-episode-cost-usd", type=float)
    parser.add_argument("--max-batch-cost-usd", type=float)
    parser.add_argument("--bundle-name", required=True)
    parser.add_argument("--bundle-bytes", type=int, required=True)
    parser.add_argument("--bundle-sha256", required=True)
    parser.add_argument("--deadline", type=datetime.fromisoformat, required=True)
    parser.add_argument("--seeded", action="store_true")
    parser.add_argument("--deck")
    parser.add_argument("--stake")
    parser.add_argument("--soul-check")
    parser.add_argument("--run-id")
    job = parser.parse_args(argv)
    certified = job.kind in ("play", "check")
    model = job.agent != HEURISTIC
    caps = (job.max_episode_cost_usd, job.max_batch_cost_usd)
    if (not BUNDLE_NAME.fullmatch(job.bundle_name) or job.deadline.tzinfo is None
            or certified != (job.certificate_bytes is not None)
            or certified != (job.certificate_sha256 is not None)
            or not CONFIG_PATH.fullmatch(job.config) or not AGENT.fullmatch(job.agent)
            or not certified and (job.config, model) != (SMOKE_CONFIG, False)
            or job.kind == "check" and model
            or job.seeded and job.kind != "play"
            # A pair only on a play job, with both names.
            or (job.deck is None) != (job.stake is None)
            or job.deck is not None and job.kind != "play"
            or any(name is not None and not CHOICE_NAME.fullmatch(name)
                   for name in (job.deck, job.stake))
            # A policy only on a seeded play job, known, and always with a run ID to attest.
            or (job.soul_check is None) != (job.run_id is None)
            or job.soul_check is not None and not (
                job.seeded and job.soul_check in SOUL_POLICIES and RUN_ID.fullmatch(job.run_id))
            or any(model != (cap is not None) for cap in caps)
            or model and not all(0 < cap < float("inf") for cap in caps)):
        raise StageFailed("bad arguments")
    return job


def main(argv=None, *, machine=None, layout=None):
    worker = Worker(machine or Machine(), layout or Layout())
    try:
        job = parse_job(sys.argv[1:] if argv is None else argv)
        pins = tomllib.loads(Path(__file__).with_name("pins.toml").read_text())
    except (StageFailed, OSError, ValueError) as error:
        reason = str(error) if isinstance(error, StageFailed) else "pins unreadable"
        return worker.abort("packages", reason)
    return worker.run(job, pins)


if __name__ == "__main__":
    sys.exit(main())

"""The worker: set this Droplet up once, then for each game rebuild everything the game's
user can write and run one harness episode, certify the runtime, or check a seed, and
report.

The controller copies this file, the reset, the stages both jobs share, the job's own
stages and the pins here, with the bundle, the harness and a play job's certificate, then
starts it as root with systemd-run. `setup` installs the packages and checks the downloads,
which alone persist across games; `game` resets the machine, then installs and runs one
game, bound to its game ID, assignment and worker ID. Each writes its own status file,
which the controller reads over SSH, as each stage starts, on each heartbeat while the
battery or the episode runs, and at the end. A failure writes `failed` with the stage and
a short reason, then the worker exits. The runtime's token is made here and never leaves
the Droplet. It uses only the standard library and imports nothing from the controller's
package.
"""

import argparse
import errno
import hashlib
import http.client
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
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

RUN_USER = "player"
# The game user's UID and GID: a number no image's default account takes, since cloud-init
# may give one 1000, and nothing certified records the number. The reset finds what an
# earlier game left by it.
RUN_USER_NUMBER = 2000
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
# The game's memory cap, which the worker gives the Linux bridge in this variable: the
# host's total memory less the job's reserve, never below the cap the game is certified
# with. The bridge keeps its own copy of each; a test pins them equal.
GAME_MEMORY_VARIABLE = "BH_LINUX_GAME_MEMORY_MAX"
GAME_MEMORY_FLOOR = 6656 << 20
MEMORY_TOTAL = re.compile(r"^MemTotal:[ \t]+([0-9]{1,20}) kB$", re.MULTILINE)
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
# The image's units that change packages on their own schedule: apt's daily download and
# upgrade, their timers, and unattended-upgrades. A change mid-game restarts the game's
# units, so setup masks them all before its own apt and proves each masked and stopped.
UPGRADE_UNITS = ("apt-daily.timer", "apt-daily-upgrade.timer", "apt-daily.service",
                 "apt-daily-upgrade.service", "unattended-upgrades.service")
# The services that run an upgrade, which setup lets end before its own apt.
UPGRADE_RUNS = ("apt-daily.service", "apt-daily-upgrade.service")
UPGRADE_POLL_SECONDS = 5
# A seeded game job's mark that a job for its game began, written once, beside the worker.
START_MARK = "started"
# The invocations, and the stage each reports a failure in before any stage began.
FIRST_STAGES = {"setup": "packages", "game": "reset"}
# A game's own units, each named with its game ID, and the Linux bridge's game units.
DISPLAY_UNIT = "bh-display-"
DEADLINE_UNIT = "bh-deadline-"
GAME_UNITS = "bh-game-*.service"


class StageFailed(Exception):
    """Ends the current stage; the message is the reason the status file reports."""


class Layout:
    """Where things live on the Droplet; tests point it at a temporary directory.

    The worker's own files are root-only: what setup installs, the harness, and one
    directory per game for everything that game reads or reports. Everything the game uses
    is under the run's home. The harness, the home and the game's runtime keep their paths,
    which the certificate's runtime contract and the native lock name; the reset rebuilds
    them in place.
    """

    def __init__(self, worker=Path("/var/lib/bh-worker"), home=Path("/srv/player"),
                 display_socket=Path("/tmp/.X11-unix/X99"), cgroup_root=Path("/sys/fs/cgroup"),
                 owner=0, display_lock=Path("/tmp/.X99-lock")):
        self.worker = worker
        self.home = home
        self.display_socket = display_socket
        self.display_lock = display_lock
        self.cgroup_root = cgroup_root
        # The user the worker runs as, which owns its files and a model run's socket.
        self.owner = owner
        self.run_uid = self.run_gid = RUN_USER_NUMBER
        # What the reset reads: the mounts it sweeps by owner, the SysV IPC objects and the
        # kernel's per-user key counts.
        self.mounts = Path("/proc/self/mountinfo")
        self.sysvipc = Path("/proc/sysvipc")
        self.key_users = Path("/proc/key-users")
        # What a play game's capture reads of the host as its episode begins.
        self.meminfo = Path("/proc/meminfo")
        self.proc_root = Path("/proc")
        self.shared_memory = Path("/dev/shm")
        self.temporary = Path("/tmp")
        self.games = worker / "games"
        # Setup's status and log; a game's own replace them once it is bound.
        self.setup_status = self.status = worker / "setup.json"
        self.log = worker / "setup.log"
        self.game_dir = None
        self.downloads = worker / "downloads"
        self.staging = worker / "staging"
        self.staged_bundle = self.staging / "bundle"
        self.harness = worker / "harness"
        self.runners = home / "runners"
        self.game = home / "game"
        self.prefix = home / "prefix"
        self.evidence = home / "evidence"

    def bind(self, game_id):
        """The game's own root-only directory, status and log."""
        self.game_dir = self.games / game_id
        self.status = self.game_dir / "status.json"
        self.log = self.game_dir / "worker.log"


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
        # The game's memory cap the worker asks the bridge for, in bytes, once the lock
        # stage set it.
        self.game_memory_max = None
        self.reset = None
        # Whether this job holds its seeded game, decided once by its first claim.
        self.claimed = None
        self.status = {"stage": "packages", "state": "running", "reason": None,
                       "started_at": {}, "observed": {}}

    def stages(self):
        if self.job.mode == "setup":
            return (("packages", self.install_packages),
                    ("dependencies", self.install_dependencies))
        setup = self.setup
        return (("reset", self.reset_game), ("bundle", self.unpack_bundle),
                ("harness", setup.unpack_harness), ("user", self.create_user),
                ("display", self.start_display), ("lock", setup.lock),
                *self.kind_stages.stages())

    def reset_game(self):
        expected = getattr(self.job, "reset_sha256", None)
        if expected is None:
            return self.reset.run()
        proof = (self.layout.game_dir / "reset.json").read_bytes()
        if hashlib.sha256(proof).hexdigest() != expected:
            raise StageFailed("reset record changed")
        record = json.loads(proof)
        if (record["result"] != "clean" or any(record.get(k) != v
                                               for k, v in identity(self.job).items())
                or not all(self.reset.proofs().values())):
            raise StageFailed("reset unproved")

    def run(self, job, pins):
        """Every stage in order, then the final report; the exit status is 0 only once
        setup, or the game's episode, battery or check, has finished. The failure
        diagnostics, the shared stages, the reset and the job's own load first, so a missing
        one costs no install."""
        self.job, self.pins = job, pins
        if self.duplicate(job):
            return 1
        self.status |= identity(job)
        if job.mode == "game":
            # Setup alone waited for cloud-init; each game reports what it recorded.
            self.status["observed"]["cloud_init"] = guarded(
                "cloud_init", lambda: json.loads(
                    self.layout.setup_status.read_text())["observed"]["cloud_init"])
        base = sys.modules[__name__]
        try:
            self.diagnostics = load_beside("diagnostics").FailureDiagnostics(self, base)
            self.setup = load_beside("harness_setup").HarnessSetup(self, base)
            if job.mode == "game":
                self.reset = load_beside("reset").Reset(self, base)
                self.kind_stages = load_beside(KIND_FILES[job.kind]).KindStages(self, base,
                                                                               self.setup)
        except StageFailed as failure:
            return self.abort(FIRST_STAGES[job.mode], str(failure))
        for stage, action in self.stages():
            self.begin(stage)
            try:
                action()
            except StageFailed as failure:
                return self.finish("failed", str(failure))
            except Exception as error:
                return self.finish("failed", f"unexpected {type(error).__name__}")
        return self.finish("finished")

    def duplicate(self, job):
        """Whether this is a seeded game job for a game another job already began, as when
        a restarted unit runs the same command again over a game still playing or already
        finished. Such a job writes nothing and exits, so the game's report stays its first
        job's, and one whose first job died is found by the controller's heartbeat as any
        lost game is. The claim is made once, before anything that can fail."""
        if job.mode != "game" or not job.seeded:
            return False
        if self.claimed is None:
            self.claimed = self.claim_game()
            if not self.claimed:
                log("refused: game already started")
        return not self.claimed

    def claim_game(self):
        """The start mark written once, and only if new, with no boundary there yet. A mark
        that can't be written means another job holds the game."""
        if os.path.lexists(self.layout.game_dir / BOUNDARY_NAME):
            return False
        try:
            os.close(os.open(self.layout.game_dir / START_MARK,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except OSError:
            return False
        return True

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
                os.lstat(self.layout.game_dir / BOUNDARY_NAME)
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
        self.hold_upgrades()
        self.machine.run(["dpkg", "--add-architecture", "i386"])
        self.apt("update")
        self.apt("install", "-y", *self.pins["apt_packages"])

    def hold_upgrades(self):
        """Mask every unit that changes packages on its own, so none starts again; let an
        upgrade already running end; then stop them all and read each back as masked and
        stopped. One that can't be proved so fails setup, and the worker takes no game."""
        self.machine.run(["systemctl", "mask", *UPGRADE_UNITS])
        give_up = self.clock() + timedelta(seconds=APT_SECONDS)
        while any(self.machine.unit_active(unit) for unit in UPGRADE_RUNS):
            if self.clock() >= give_up:
                raise StageFailed("package upgrades still running")
            self.machine.sleep(UPGRADE_POLL_SECONDS)
        self.machine.run(["systemctl", "stop", *UPGRADE_UNITS])
        for unit in UPGRADE_UNITS:
            # systemd prints a masked unit's state and exits 1 for it.
            state = self.machine.run(["systemctl", "is-enabled", unit], check=False).stdout
            if state.strip() != b"masked" or self.machine.unit_active(unit):
                raise StageFailed("package upgrades not held")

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
        """A new run user and home, as the reset left none, with the runner unpacked from
        its download, checked again, and the game moved from the bundle's staging."""
        layout = self.layout
        self.machine.run(["groupadd", "--gid", str(layout.run_gid), RUN_USER])
        self.machine.run(["useradd", "--uid", str(layout.run_uid), "--gid", str(layout.run_gid),
                          "--home-dir", str(layout.home), "--create-home", "--shell",
                          "/bin/bash", RUN_USER])
        pin = runner_pin(self.pins)
        download = self.layout.downloads / pin["name"]
        verify(download, pin["bytes"], pin["sha256"])
        runner = self.layout.runners / runner_name(self.pins)
        # The runner's own top directory is dropped, so its path never depends on it.
        self.unpack(download, runner, "--strip-components=1")
        if not (runner / "proton").is_file():
            raise StageFailed("runner has no proton script")
        os.rename(self.staged_game(), self.layout.game)
        self.layout.evidence.mkdir(mode=0o700)
        for name in EVIDENCE_FILES:
            (self.layout.evidence / name).touch(mode=0o600)
        self.machine.run(["chown", "-R", f"{RUN_USER}:{RUN_USER}", str(self.layout.home)])

    def start_display(self):
        """Xvfb in the game's own unit, and the stop of the game's units at its deadline,
        then a bounded check that display :99 answers."""
        unit = f"{DISPLAY_UNIT}{self.job.game_id}"
        self.start_unit(unit, XVFB, "display", self.layout.home)
        self.stop_games_at_deadline()
        give_up = self.clock() + timedelta(seconds=DISPLAY_SECONDS)
        while not self.machine.display_answers(self.layout.display_socket):
            if not self.machine.unit_active(unit):
                raise StageFailed("display exited")
            if self.clock() >= give_up:
                raise StageFailed("display did not answer")
            self.machine.sleep(0.5)
        settings = [f"{name}={value}" for name, value in RUNTIME_SETTINGS.items()]
        # runuser opens a PAM session that leaves two UID keyrings behind.
        # Give the probe its own short-lived keyring, like the display it checks.
        glxinfo = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                   f"--unit={unit}-probe", f"--property=User={RUN_USER}",
                   "--property=KeyringMode=private", "--property=UMask=0077",
                   f"--property=RuntimeMaxSec={min(GLXINFO_SECONDS, self.seconds_left())}",
                   "env", "-i", "PATH=/usr/bin:/bin", *settings, "glxinfo", "-B"]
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

    def stop_games_at_deadline(self):
        """The Linux bridge starts each game in a unit of its own with no deadline, and it
        stays as it is, inside the certified runtime; so a timer stops every game unit at
        this game's deadline."""
        self.machine.run([
            "systemd-run", f"--unit={DEADLINE_UNIT}{self.job.game_id}", "--collect",
            f"--on-active={self.seconds_left()}", "--timer-property=AccuracySec=1s",
            "systemctl", "stop", GAME_UNITS,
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


def fetch_archive(root, stream):
    """Read one short-lived ticket over SSH. No redirects, logs or persistent URL."""
    try:
        ticket = json.loads(stream.read(8192))
        name, size, sha = ticket["name"], ticket["bytes"], ticket["sha256"]
        url = urllib.parse.urlsplit(ticket["url"])
        if (not BUNDLE_NAME.fullmatch(name) or type(size) is not int or size <= 0
                or not re.fullmatch(r"[a-f0-9]{64}", sha) or url.scheme != "https"
                or not re.fullmatch(r"[a-z0-9-]{3,63}\.nyc3\.digitaloceanspaces\.com", url.netloc)
                or url.path != f"/worker/v1/{sha}" or not url.query or url.fragment):
            return 1
        with closing(http.client.HTTPSConnection(url.netloc, timeout=15)) as connection:
            connection.request("GET", f"{url.path}?{url.query}")
            with connection.getresponse() as response, tempfile.TemporaryDirectory(dir=root) as tmp:
                if response.status != 200 or response.length != size:
                    return 1
                partial = Path(tmp) / name
                with partial.open("xb") as out:
                    while chunk := response.read(1 << 20):
                        out.write(chunk)
                partial.chmod(0o600)
                verify(partial, size, sha)
                partial.replace(root / name)
        return 0
    except Exception:
        # Errors from HTTPS may contain the signed query. Only signal a cache miss.
        return 1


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


def runner_pin(pins):
    return next(pin for pin in pins["downloads"] if pin["use"] == "runner")


def runner_name(pins):
    return runner_pin(pins)["name"].removesuffix(".tar.gz")


def identity(job):
    """What binds a status to its invocation: setup's worker, or a game's game, assignment
    and worker."""
    if job.mode == "setup":
        return {"worker_id": job.worker_id}
    return {"game_id": job.game_id, "assignment": job.assignment, "worker_id": job.worker_id}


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


def parse_setup(argv):
    """Setup's one argument: the worker it sets up."""
    parser = Arguments(prog="worker setup", add_help=False)
    parser.add_argument("--worker-id", required=True)
    job = parser.parse_args(argv)
    if not RUN_ID.fullmatch(job.worker_id):
        raise StageFailed("bad arguments")
    job.mode, job.kind, job.seeded = "setup", None, False
    return job


def parse_job(argv):
    """A game: its game ID, assignment and worker ID, the job, the harness archive's
    descriptor, and for a play or check job only, the certificate's and the config, with a
    play job's agent, a model's two caps and its deck and stake."""
    parser = Arguments(prog="worker game", add_help=False)
    parser.add_argument("--game-id", required=True)
    parser.add_argument("--assignment", type=int, required=True)
    parser.add_argument("--reset-sha256")
    parser.add_argument("--reasoning-effort")
    parser.add_argument("--model-provider", choices=("openai", "anthropic"))
    parser.add_argument("--worker-id", required=True)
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
    # Both or neither: a controller from before the cap followed the host sends neither.
    parser.add_argument("--game-memory-reserve-mib", type=int)
    parser.add_argument("--host-memory-floor-mib", type=int)
    job = parser.parse_args(argv)
    certified = job.kind in ("play", "check")
    model = job.agent != HEURISTIC
    caps = (job.max_episode_cost_usd, job.max_batch_cost_usd)
    if (not RUN_ID.fullmatch(job.game_id) or not RUN_ID.fullmatch(job.worker_id)
            or job.assignment < 1
            or not BUNDLE_NAME.fullmatch(job.bundle_name) or job.deadline.tzinfo is None
            or certified != (job.certificate_bytes is not None)
            or certified != (job.certificate_sha256 is not None)
            or not CONFIG_PATH.fullmatch(job.config) or not AGENT.fullmatch(job.agent)
            or not certified and (job.config, model) != (SMOKE_CONFIG, False)
            or job.kind == "check" and model
            or not model and (job.model_provider or job.reasoning_effort)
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
            or (job.game_memory_reserve_mib is None) != (job.host_memory_floor_mib is None)
            or job.game_memory_reserve_mib is not None and min(
                job.game_memory_reserve_mib, job.host_memory_floor_mib) < 1
            or any(model != (cap is not None) for cap in caps)
            or model and not all(0 < cap < float("inf") for cap in caps)):
        raise StageFailed("bad arguments")
    job.mode = "game"
    return job


def game_memory(meminfo, reserve_mib, host_floor_mib):
    """The host's total memory and the game's cap, in bytes, from the host's meminfo: the
    total less the reserve, never below the certified floor. A host that would be left less
    than its floor above the cap takes no game."""
    found = MEMORY_TOTAL.search(meminfo)
    if found is None:
        raise StageFailed("host memory unreadable")
    total = int(found.group(1)) * 1024
    cap = max(GAME_MEMORY_FLOOR, total - (reserve_mib << 20))
    if total - cap < host_floor_mib << 20:
        raise StageFailed("host memory too small for the game")
    return total, cap


def reset_for_next(worker, arguments, module=None):
    """Invoked by root before the controller sends any new game input."""
    game, number, machine, previous = arguments
    if not all(RUN_ID.fullmatch(x) for x in (game, machine, previous)) or int(number) < 1:
        raise StageFailed("bad arguments")
    layout = worker.layout
    last = json.loads((layout.games / previous / "status.json").read_text())
    if (last["worker_id"], last["game_id"], last["state"]) != (machine, previous, "finished"):
        raise StageFailed("previous game not finished")
    worker.job = argparse.Namespace(mode="reset", game_id=game, worker_id=machine,
                                    assignment=int(number))
    layout.bind(game)
    layout.game_dir.mkdir(mode=0o700)
    worker.status |= identity(worker.job)
    worker.begin("reset")
    reset = (module or load_beside("reset")).Reset(worker, sys.modules[__name__])
    reset.run()
    proof = (layout.game_dir / "reset.json").read_bytes()
    print(hashlib.sha256(proof).hexdigest())
    return 0


def main(argv=None, *, machine=None, layout=None):
    """`setup --worker-id ID`, or `game` and the game's arguments. A game's status and log
    are its own once its arguments parse; until then a failure is reported in setup's."""
    argv = sys.argv[1:] if argv is None else argv
    layout = layout or Layout()
    if argv == ["fetch"]:
        return fetch_archive(layout.worker, sys.stdin.buffer)
    worker = Worker(machine or Machine(), layout)
    stage = "packages"
    try:
        mode, *rest = argv or [None]
        if mode == "reset":
            # A reset has no game job or archive. Report a bounded refusal to the
            # waiting controller before it retires this machine.
            module = load_beside("reset")
            try:
                return reset_for_next(worker, rest, module)
            except Exception as error:
                print(module.refusal(error), flush=True)
                return 1
        if mode not in FIRST_STAGES:
            raise StageFailed("bad arguments")
        job = parse_setup(rest) if mode == "setup" else parse_job(rest)
        stage = FIRST_STAGES[mode]
        if mode == "game":
            layout.bind(job.game_id)
            layout.game_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Claimed before anything that can fail writes this game's status.
            if worker.duplicate(job):
                return 1
        pins = tomllib.loads(Path(__file__).with_name("pins.toml").read_text())
    except (StageFailed, OSError, ValueError) as error:
        reason = str(error) if isinstance(error, StageFailed) else "pins unreadable"
        return worker.abort(stage, reason)
    return worker.run(job, pins)


if __name__ == "__main__":
    sys.exit(main())

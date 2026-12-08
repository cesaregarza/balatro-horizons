"""The worker's fake machine, for the worker tests: no root, apt, network, display, game or
harness command.

The fake machine records every command, simulates what the commands would leave on disk
and serves the pinned downloads from memory. It runs no harness command: each battery
command leaves the files a real one would, and the episode leaves a store holding one
episode, as a test scripts them. A harness command's games are the Linux bridge's, so it
also leaves the runtime umu fetches for them.
"""

import fnmatch
import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from balatro_horizons.cloud.worker import worker

START = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
RUNNER = b"stand-in runner archive"
PACKAGE = b"stand-in package"
BUNDLE = b"stand-in game bundle"
UV = b"stand-in uv archive"
HARNESS = b"stand-in harness archive"
# The checkout this runs from, and the catalog of decks and stakes inside a harness.
SOURCE = Path(__file__).resolve().parents[1]
CATALOG = "src/balatro_horizons/run_options.json"
CERTIFICATE = b'{"certificate_id": "stand-in", "status": "passed"}\n'
BUILD = "4.0.20260101.100000"
CERTIFICATE_ID = "c3" * 16
EPISODE_ID = "e9" * 16


def pin(name, data, use=None):
    found = {"name": name, "url": f"https://downloads.invalid/{name}", "bytes": len(data),
             "sha256": hashlib.sha256(data).hexdigest()}
    return found if use is None else found | {"use": use}


PINS = {
    "apt_packages": ["xvfb", "python3"],
    "downloads": [pin("GE-Proton11-14-x86_64.tar.gz", RUNNER, "runner"),
                  pin("python3-umu.deb", PACKAGE, "package"),
                  pin("umu.deb", PACKAGE, "package")],
    "uv": pin("uv.tar.gz", UV) | {"version": "0.8.17"},
}
# What each battery command leaves under the harness, as the real ones would; the private
# files the archive must leave out among them.
BATTERY_FILES = {
    "collect": {"reports/verification/native-release.json": "{}",
                "data/episodes/e1/events.jsonl": "{}\n",
                "private/linux-game/0123.env": "BH_TOKEN='stand-in'\n"},
    "certify": {"reports/verification/checkpoint-certificates.json": "{}"},
    "publish": {f"private/capability-record-{CERTIFICATE_ID}.json": "{}",
                "reports/verification/native-evidence.json": "{}",
                "private/capability-certificate.json": "{}",
                "private/capability-history.json": "[]"},
}


def episode_files(episode=EPISODE_ID):
    """What one episode leaves in its store, as a real one names its files: the episode's
    folders and exposure log, the locks the pack leaves out, and the store's own files."""
    return {f"public_runs/{episode}/events.jsonl": "{}\n",
            f"public_runs/{episode}/manifest.json": "{}\n",
            f"public_runs/{episode}/summary.json": "{}\n",
            f"public_runs/{episode}/.writer.lock": "",
            f"private_runs/{episode}/checkpoint-0.json": "{}\n",
            f"private_runs/{episode}/manifest.json": "{}\n",
            f"review/{episode}-exposure.jsonl": "{}\n",
            f"review/{episode}-exposure.lock": "",
            "index.sqlite3": "stand-in index",
            "worker.lock": ""}


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


class FakeMachine:
    """Records commands and simulates their effects; each command sees the current stage."""

    def __init__(self, layout, clock):
        self.layout = layout
        self.clock = clock
        self.commands = []
        self.stages = []
        self.files = {p["url"]: data for p, data in zip(PINS["downloads"],
                                                        (RUNNER, PACKAGE, PACKAGE), strict=True)}
        self.files[PINS["uv"]["url"]] = UV
        self.user_exists = False
        self.display_up = True
        self.units = {}
        self.broken = None
        # The journal's records by unit name. A journalctl that names a unit, or a pattern,
        # reads only the records of the units it names.
        self.journals = {}
        # The ControlGroup property of each unit, by name.
        self.control_groups = {}
        # Each game unit's own output in the journal, newest first, by unit name, as bytes; a
        # unit not named has none. A read of a unit in slow_output runs past its timeout.
        self.game_output = {}
        self.slow_output = set()
        # The commands that time out, and those that exit non-zero, by name, with no output.
        self.unreadable = set()
        self.exits = {}
        self.timeouts = []
        # Each harness command watched, as (argv, env, cwd); the exits of the battery's
        # commands that fail, by name, and of the episode; the heartbeats each calls; and
        # the count each heartbeat left in the status file.
        self.watched = []
        self.battery_exits = {}
        self.episode_exit = 0
        self.beats = 2
        self.counts_at_beat = []
        # What the episode leaves in its store, by name under the store.
        self.store_files = episode_files()

    def run(self, argv, *, timeout=worker.COMMAND_SECONDS, check=True, env=None):
        self.commands.append(list(argv))
        self.timeouts.append(timeout)
        self.stages.append((Path(argv[0]).name, self.stage()))
        if argv[0] == self.broken:
            raise RuntimeError("the machine broke")
        if argv[0] in self.unreadable:
            raise worker.StageFailed(f"{argv[0]} timed out")
        name = Path(argv[0]).name
        code = self.exits.get(name, 0)
        if argv[0] == "id":
            code = 0 if self.user_exists else 1
        elif argv[0] == "tar":
            self.extract(argv)
        elif argv[0] == "systemd-run":
            self.start(argv)
        elif argv[1:3] == ["native", "lock"]:
            self.write_under(Path(argv[0]).parents[2],
                             {"private/environment.lock.json": json.dumps({"lock": argv[-1]})})
        if check and code:
            raise worker.StageFailed(f"{name} exit {code}")
        return subprocess.CompletedProcess(argv, code, b"" if code else self.output(argv), b"")

    def read_output(self, argv, *, timeout, limit):
        """A journal read of one game unit's output: cut at `limit`, or None when slow."""
        self.commands.append(list(argv))
        self.timeouts.append(timeout)
        self.stages.append((Path(argv[0]).name, self.stage()))
        if argv[0] == self.broken:
            raise RuntimeError("the machine broke")
        unit = next(a.removeprefix("_SYSTEMD_UNIT=") for a in argv
                    if a.startswith("_SYSTEMD_UNIT="))
        if unit in self.slow_output:
            return None
        data = self.game_output.get(unit, b"")
        return (data[:limit], True) if len(data) >= limit else (data, False)

    def stage(self):
        return json.loads(self.layout.status.read_text())["stage"]

    def watch(self, argv, *, env, cwd, beat, every=worker.BEAT_SECONDS):
        """A harness command: its heartbeats, then the files it leaves, then its exit."""
        self.commands.append(list(argv))
        self.timeouts.append(None)
        self.stages.append((Path(argv[0]).name, self.stage()))
        self.watched.append((list(argv), env, cwd))
        for _ in range(self.beats):
            beat()
            self.counts_at_beat.append(json.loads(self.layout.status.read_text())["beats"])
        self.write_under(self.layout.home / ".local/share/umu/steamrt4",
                         {"VERSIONS.txt": f"depot\t{BUILD}\n"})
        if "run" in argv:
            self.write_under(Path(argv[argv.index("--data-dir") + 1]), self.store_files)
            return self.episode_exit
        self.write_under(Path(cwd), BATTERY_FILES[argv[-1]])
        return self.battery_exits.get(argv[-1], 0)

    def write_under(self, root, files):
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)

    def output(self, argv):
        if argv[:3] == ["cloud-init", "status", "--long"]:
            return b"status: done\nerrors: []\n"
        if argv[-2:] == ["glxinfo", "-B"]:
            return b"OpenGL renderer string: llvmpipe (LLVM 17.0.6, 256 bits)\n"
        if argv[0] == "dpkg-query":
            return b"xvfb=2:21.1.12\npython3=3.12.3\n"
        if argv[0] == "journalctl":
            named = [a.removeprefix("--unit=") for a in argv if a.startswith("--unit=")]
            records = [r for pattern in (named or ["*"]) for unit, found in self.journals.items()
                       if fnmatch.fnmatchcase(unit, pattern) for r in found]
            lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
            return "".join(line + "\n" for line in lines).encode()
        if argv[:2] == ["systemctl", "show"]:
            return f"{self.control_groups.get(argv[-1], '')}\n".encode()
        return b""

    def extract(self, argv):
        destination = Path(next(a for a in argv if a.startswith("--directory=")).split("=", 1)[1])
        if "--strip-components=1" in argv:
            # The runner's archive, or uv's.
            (destination / ("uv" if destination.name == "uv" else "proton")).write_text("stand-in")
            return
        if destination.name == "harness":
            (destination / "pyproject.toml").write_text("stand-in")
            # The catalog the harness's `bh run` reads, which a play job checks its pair in.
            catalog = destination / CATALOG
            catalog.parent.mkdir(parents=True, exist_ok=True)
            catalog.write_bytes((SOURCE / CATALOG).read_bytes())
            return
        (destination / worker.GAME_EXECUTABLE).write_text("stand-in")
        (destination / worker.MOD_DIRECTORY).mkdir()

    def start(self, argv):
        unit = next(a for a in argv if a.startswith("--unit=")).split("=", 1)[1]
        self.units[unit] = True

    def download(self, url, path, limit):
        if url not in self.files:
            raise worker.StageFailed(f"{path.name} download failed")
        path.write_bytes(self.files[url])

    def unit_active(self, unit):
        if "systemctl" in self.unreadable:
            raise worker.StageFailed("systemctl timed out")
        return self.units.get(unit, False)

    def display_answers(self, path):
        return self.display_up

    def sleep(self, seconds):
        self.clock.now += timedelta(seconds=seconds)

    def started(self, unit):
        return next(c for c in self.commands if c[0] == "systemd-run" and f"--unit={unit}" in c)


def harness_leaves(machine, layout, harness=(), game=()):
    """The harness command also leaves `harness` files under the harness, as the Linux
    bridge's stop does, and `game` files under the runtime, as the game does. Each is a
    name and a text, or a name and a function of the run's token that makes the file."""
    watch = machine.watch

    def leaving(argv, **arguments):
        token = (layout.game / "token.txt").read_text()
        for root, files in ((layout.worker / "harness", harness), (layout.game, game)):
            for name, made in files:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                made(root / name, token) if callable(made) else (root / name).write_text(made)
        return watch(argv, **arguments)

    machine.watch = leaving


def layout_in(directory):
    layout = worker.Layout(worker=directory / "worker", home=directory / "player",
                           display_socket=directory / "X99")
    # The cgroup tree a game's unit is read from.
    layout.cgroup_root = directory / "cgroup"
    layout.worker.mkdir(parents=True)
    (layout.worker / "bundle.tar").write_bytes(BUNDLE)
    (layout.worker / "harness.tar.gz").write_bytes(HARNESS)
    (layout.worker / "certificate.json").write_bytes(CERTIFICATE)
    return layout


def described(name, data):
    return [f"--{name}-bytes", str(len(data)), f"--{name}-sha256", hashlib.sha256(data).hexdigest()]


def job_arguments(deadline=START + timedelta(hours=2), kind="play", episode=()):
    """The arguments the controller passes: the harness archive's descriptor for either job,
    and a play job's certificate's, then `episode`, a play job's config, agent and caps."""
    return ["--kind", kind, *described("harness", HARNESS),
            *(described("certificate", CERTIFICATE) if kind in ("play", "check") else []),
            *episode, "--bundle-name", "bundle.tar", *described("bundle", BUNDLE),
            "--deadline", deadline.isoformat()]


def job(**arguments):
    """The job, parsed the way the worker parses it."""
    return worker.parse_job(job_arguments(**arguments))


def run(machine, layout, **arguments):
    """Run every stage and return the exit status, the status file and the worker."""
    runner = worker.Worker(machine, layout, machine.clock)
    code = runner.run(job(**arguments), PINS)
    return code, json.loads(layout.status.read_text()), runner

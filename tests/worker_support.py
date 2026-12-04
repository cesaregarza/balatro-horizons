"""The worker's fake machine, for the worker tests: no root, apt, network, display or game.

The fake machine records every command, simulates what the commands would leave on disk,
serves the pinned downloads from memory, and answers the game's API in process, as a
test scripts it or as the fake local API plays one short game. For a certify job it runs
no battery: each battery command leaves the files a real one would, as a test scripts it.
"""

import fnmatch
import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from local_api_support import FakeLocalApi

from balatro_horizons.cloud.worker import worker

START = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
RUNNER = b"stand-in runner archive"
PACKAGE = b"stand-in package"
BUNDLE = b"stand-in game bundle"
UV = b"stand-in uv archive"
HARNESS = b"stand-in harness archive"
BUILD = "4.0.20260101.100000"
CERTIFICATE_ID = "c3" * 16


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
        self.posts = []
        # A scripted answer to every request, in place of the local API.
        self.reply = None
        self.local_api = None
        # The committed-move count the status file held as each request was sent.
        self.counts_at_post = []
        self.broken = None
        # The journal's records, each a dict or a raw line: the game unit's, and other units'
        # by name. A journalctl that names a unit reads only that unit's records.
        self.journal = []
        self.journals = {}
        # The ControlGroup property of the game's unit, and of other units by name.
        self.control_group = "/system.slice/bh-game.service"
        self.control_groups = {"bh-display.service": "/system.slice/bh-display.service"}
        # The commands that time out, and those that exit non-zero, by name, with no output.
        self.unreadable = set()
        self.exits = {}
        self.timeouts = []
        # Each battery command watched, as (argv, env, cwd); the exits of those that fail,
        # by name; the heartbeats each calls; and the count each heartbeat left in the
        # status file.
        self.watched = []
        self.battery_exits = {}
        self.beats = 2
        self.counts_at_beat = []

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

    def stage(self):
        return json.loads(self.layout.status.read_text())["stage"]

    def watch(self, argv, *, env, cwd, beat, every=worker.BEAT_SECONDS):
        """A battery command: its heartbeats, then the files it leaves, then its exit."""
        self.commands.append(list(argv))
        self.stages.append((Path(argv[0]).name, self.stage()))
        self.watched.append((list(argv), env, cwd))
        for _ in range(self.beats):
            beat()
            self.counts_at_beat.append(json.loads(self.layout.status.read_text())["beats"])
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
            journals = {"bh-game.service": self.journal} | self.journals
            named = [a.removeprefix("--unit=") for a in argv if a.startswith("--unit=")]
            # A unit may be named by a pattern, as journalctl allows.
            records = [r for pattern in (named or ["*"]) for unit, found in journals.items()
                       if fnmatch.fnmatchcase(unit, pattern) for r in found]
            lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
            return "".join(line + "\n" for line in lines).encode()
        if argv[:2] == ["systemctl", "show"]:
            groups = {"bh-game.service": self.control_group} | self.control_groups
            return f"{groups.get(argv[-1], '')}\n".encode()
        return b""

    def extract(self, argv):
        destination = Path(next(a for a in argv if a.startswith("--directory=")).split("=", 1)[1])
        if "--strip-components=1" in argv:
            # The runner's archive, or uv's.
            (destination / ("uv" if destination.name == "uv" else "proton")).write_text("stand-in")
            return
        if destination.name == "harness":
            (destination / "pyproject.toml").write_text("stand-in")
            return
        (destination / worker.GAME_EXECUTABLE).write_text("stand-in")
        (destination / worker.MOD_DIRECTORY).mkdir()

    def start(self, argv):
        unit = next(a for a in argv if a.startswith("--unit=")).split("=", 1)[1]
        self.units[unit] = True
        if unit != "bh-game":
            return
        # The game fetches its runtime on first launch, and leaves its token in its stderr.
        umu = self.layout.home / ".local/share/umu/steamrt4"
        umu.mkdir(parents=True)
        (umu / "VERSIONS.txt").write_text(f"depot\t{BUILD}\n")
        environment = {name: value.strip("'") for name, value in (
            line.split("=", 1) for line in self.layout.env_file.read_text().split("\n") if line)}
        token = environment["BH_TOKEN"]
        (self.layout.evidence / "game.err").write_text("x" * 5000 + f"\ntoken={token}\n")
        self.local_api = FakeLocalApi(token, environment["BH_INSTANCE_ID"], end_after=5)

    def download(self, url, path, limit):
        if url not in self.files:
            raise worker.StageFailed(f"{path.name} download failed")
        path.write_bytes(self.files[url])

    def unit_active(self, unit):
        if "systemctl" in self.unreadable:
            raise worker.StageFailed("systemctl timed out")
        if unit == "bh-game" and self.local_api is not None and not self.local_api.running():
            return False
        return self.units.get(unit, False)

    def display_answers(self, path):
        return self.display_up

    def post(self, url, body, timeout):
        self.posts.append((url, body, timeout))
        self.counts_at_post.append(json.loads(self.layout.status.read_text()).get("actions"))
        if self.reply is not None:
            return self.reply(body)
        return self.local_api(url, body, timeout)

    def sleep(self, seconds):
        self.clock.now += timedelta(seconds=seconds)

    def started(self, unit):
        return next(c for c in self.commands if c[0] == "systemd-run" and f"--unit={unit}" in c)


def fault_at(machine, fault, call=("bh_action", 1)):
    """Script a fault on the game's local API for one call, once the game has started."""
    start = machine.start

    def starting(argv):
        start(argv)
        if machine.local_api is not None:
            machine.local_api.faults = {call: fault}

    machine.start = starting


def layout_in(directory):
    layout = worker.Layout(worker=directory / "worker", home=directory / "player",
                           display_socket=directory / "X99")
    # The cgroup tree the game's unit is read from.
    layout.cgroup_root = directory / "cgroup"
    layout.worker.mkdir(parents=True)
    (layout.worker / "bundle.tar").write_bytes(BUNDLE)
    (layout.worker / "harness.tar.gz").write_bytes(HARNESS)
    return layout


def job(deadline=START + timedelta(hours=2), kind="play"):
    """The arguments the controller passes, parsed the way the worker parses them. A
    certify job's carry the harness archive's descriptor."""
    harness = [] if kind == "play" else [
        "--harness-bytes", str(len(HARNESS)),
        "--harness-sha256", hashlib.sha256(HARNESS).hexdigest()]
    return worker.parse_job([
        "--kind", kind, *harness,
        "--bundle-name", "bundle.tar", "--bundle-bytes", str(len(BUNDLE)),
        "--bundle-sha256", hashlib.sha256(BUNDLE).hexdigest(), "--deadline", deadline.isoformat(),
    ])


def run(machine, layout, **arguments):
    """Run every stage and return the exit status, the status file and the worker."""
    runner = worker.Worker(machine, layout, machine.clock)
    code = runner.run(job(**arguments), PINS)
    return code, json.loads(layout.status.read_text()), runner

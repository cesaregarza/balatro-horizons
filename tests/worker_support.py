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
import os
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
# One game per worker: the game and the worker are both named for the run.
GAME_ID = "run-1"
WORKER_ID = GAME_ID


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
        # The accounts and groups `getent` finds, by name, as their fields; the game user's
        # exist from groupadd and useradd to userdel and groupdel. The layout pins the game
        # user to the test's own IDs, so the reset's sweep finds what the test leaves in the
        # mounts its table lists, which are the test's own directories; the fake refuses a
        # layout that reads the real tables or roots.
        default = worker.Layout()
        if any(getattr(layout, name, None) == getattr(default, name, False) for name in
               ("mounts", "sysvipc", "key_users", "display_lock")):
            raise AssertionError("the fake machine needs the test's own tables and roots")
        self.passwd, self.group = {}, {}
        self.set_up = False
        # Whether the game user has a process; a stubborn one survives every kill.
        self.processes = False
        self.stubborn = False
        # What `systemctl list-units` lists after the reset's stop: no unit unless one sticks,
        # and each failed unit, which a stop leaves listed until `systemctl reset-failed`.
        self.listed_units = ""
        self.failed_units = set()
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
        # The installed packages `dpkg-query` lists, as its output.
        self.packages = b"xvfb=2:21.1.12\npython3=3.12.3\n"
        # The units `systemctl mask` masked, and those a mask leaves as they were.
        self.masked = set()
        self.unmaskable = set()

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
        if argv[0] == "getent":
            code = self.exits.get(name, 0 if self.entry(argv[1], argv[2]) else 2)
        elif argv[0] == "groupadd" and not code:
            self.group[argv[-1]] = [argv[-1], "x", argv[argv.index("--gid") + 1], ""]
        elif argv[0] == "useradd" and not code:
            self.passwd[argv[-1]] = [argv[-1], "x", argv[argv.index("--uid") + 1],
                                     argv[argv.index("--gid") + 1], "", "", ""]
        elif argv[0] == "userdel" and not code:
            self.passwd.pop(argv[-1], None)
            self.group.pop(argv[-1], None)
        elif argv[0] == "groupdel":
            code = 0 if self.group.pop(argv[-1], None) else 6
        elif argv[0] == "ipcrm" and not code:
            self.remove_ipc(argv[1], argv[2])
        elif argv[0] == "pgrep":
            code = self.exits.get(name, 0 if self.processes else 1)
        elif argv[0] == "pkill":
            self.processes = self.processes and self.stubborn
        elif argv[:2] == ["systemctl", "mask"] and not code:
            self.masked |= set(argv[2:]) - self.unmaskable
        elif argv[:2] == ["systemctl", "is-enabled"]:
            # systemd prints a masked unit's state and exits 1 for it.
            masked = argv[-1] in self.masked
            return subprocess.CompletedProcess(argv, 1 if masked else 0,
                                               b"masked\n" if masked else b"enabled\n", b"")
        elif argv[:2] == ["systemctl", "reset-failed"]:
            self.failed_units = {unit for unit in self.failed_units
                                 if not any(fnmatch.fnmatchcase(unit, p) for p in argv[2:])}
        elif argv[:2] == ["systemctl", "stop"]:
            for unit in self.units:
                if any(fnmatch.fnmatchcase(unit, p.removesuffix(".service")) for p in argv[2:]):
                    self.units[unit] = False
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
        if argv[0] == "getent":
            return (":".join(self.entry(argv[1], argv[2])) + "\n").encode()
        if argv[:2] == ["systemctl", "list-units"]:
            return (self.listed_units + "".join(f"{unit} loaded failed failed\n"
                                                for unit in sorted(self.failed_units))).encode()
        if argv[0] == "dpkg-query":
            return self.packages
        if argv[0] == "journalctl":
            named = [a.removeprefix("--unit=") for a in argv if a.startswith("--unit=")]
            records = [r for pattern in (named or ["*"]) for unit, found in self.journals.items()
                       if fnmatch.fnmatchcase(unit, pattern) for r in found]
            lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
            return "".join(line + "\n" for line in lines).encode()
        if argv[:2] == ["systemctl", "show"]:
            return f"{self.control_groups.get(argv[-1], '')}\n".encode()
        return b""

    @property
    def user_exists(self):
        return worker.RUN_USER in self.passwd

    @user_exists.setter
    def user_exists(self, exists):
        """The game user and its group, at the layout's pinned IDs, or neither."""
        self.passwd.pop(worker.RUN_USER, None)
        self.group.pop(worker.RUN_USER, None)
        if exists:
            self.add_account(worker.RUN_USER, self.layout.run_uid, self.layout.run_gid)

    def add_account(self, name, uid, gid, group=True):
        self.passwd[name] = [name, "x", str(uid), str(gid), "", "", ""]
        if group:
            self.group[name] = [name, "x", str(gid), ""]

    def entry(self, database, key):
        """What `getent` finds by name or by number, the first in its database; or None. Both
        databases' entries give the number third."""
        return next((fields for fields in getattr(self, database).values()
                     if key in (fields[0], fields[2])), None)

    def remove_ipc(self, option, key):
        """`ipcrm` deletes the object's row from its kind's table."""
        kind = {"--shmem-id": "shm", "--semaphore-id": "sem", "--queue-id": "msg"}[option]
        table = self.layout.sysvipc / kind
        header, *rows = table.read_text().split("\n")
        kept = [row for row in rows if row.strip() and row.split()[1] != key]
        table.write_text("\n".join([header, *kept]) + "\n")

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


def during_episode(machine, change):
    """Apply `change` to the machine once the harness command starts, after the reset: a
    game unit the Linux bridge starts, or a systemd that stops answering, comes then."""
    watch = machine.watch

    def changed(argv, **arguments):
        change()
        return watch(argv, **arguments)

    machine.watch = changed


# Each SysV IPC table's header, as Linux 6.8's /proc/sysvipc gives it.
IPC_HEADERS = {
    "shm": "       key      shmid perms                  size  cpid  lpid nattch   uid   gid"
           "  cuid  cgid      atime      dtime      ctime                   rss"
           "                  swap",
    "sem": "       key      semid perms      nsems   uid   gid  cuid  cgid      otime      ctime",
    "msg": "       key      msqid perms      cbytes       qnum lspid lrpid   uid   gid  cuid"
           "  cgid      stime      rtime      ctime",
}


def plant_ipc(layout, kind, key, owner=None, creator=None):
    """A SysV IPC object in its kind's table, owned by `owner` and made by `creator`, each
    a UID and GID pair; the game user's for either not given. Its other fields are zero."""
    owner = owner or (layout.run_uid, layout.run_gid)
    creator = creator or (layout.run_uid, layout.run_gid)
    names = IPC_HEADERS[kind].split()
    values = {"uid": owner[0], "gid": owner[1], "cuid": creator[0], "cgid": creator[1],
              names[1]: key}
    with (layout.sysvipc / kind).open("a") as table:
        table.write(" ".join(str(values.get(name, 0)) for name in names) + "\n")


def mounted(layout):
    """The roots the layout's mount table lists for the reset to sweep, each a directory of
    the test's own, by its filesystem type; the pseudo filesystem's is one it leaves out."""
    under = layout.worker.parent
    return {under / "tmp": "tmpfs", under / "var-tmp": "ext4", under / "shm": "tmpfs",
            under / "run": "tmpfs", under / "mqueue": "mqueue", under / "data": "ext4",
            under / "kernel-view": "proc"}


def write_table(layout, entries):
    """The layout's mount table, in mountinfo's shape, listing each root by its type."""
    layout.mounts.write_text("".join(
        f"{n} 1 0:{n} / {root} rw,relatime shared:{n} - {kind} {kind} rw\n"
        for n, (root, kind) in enumerate(entries.items(), start=30)))


def layout_in(directory, game_id=GAME_ID):
    """The worker's layout under `directory`, bound to `game_id` with what the controller
    pushes in place. The game user is pinned to the test's own IDs. Its mount table, SysV
    IPC tables and key counts are the test's own files, the mounts it lists the test's own
    directories, and the display's socket and lock are among them."""
    tmp = directory / "tmp"
    layout = worker.Layout(worker=directory / "worker", home=directory / "player",
                           display_socket=tmp / ".X11-unix" / "X99",
                           display_lock=tmp / ".X99-lock")
    layout.run_uid, layout.run_gid = os.getuid(), os.getgid()
    tables = directory / "tables"
    layout.mounts, layout.sysvipc = tables / "mountinfo", tables / "sysvipc"
    layout.key_users = tables / "key-users"
    layout.sysvipc.mkdir(parents=True)
    for kind, header in IPC_HEADERS.items():
        (layout.sysvipc / kind).write_text(header + "\n")
    layout.key_users.write_text("    0:    10 9/9 3/1000000 36/25000000\n")
    roots = mounted(layout)
    write_table(layout, roots)
    # The cgroup tree a game's unit is read from.
    layout.cgroup_root = directory / "cgroup"
    # The host the capture reads as an episode begins: its memory counts, a process table of
    # the test's own and the shared-memory and temporary filesystems among the mounts.
    layout.meminfo = tables / "meminfo"
    layout.meminfo.write_text("MemTotal: 8000000 kB\nMemAvailable: 6000000 kB\n"
                              "SwapTotal: 1000 kB\nSwapFree: 400 kB\n")
    layout.proc_root = directory / "proc"
    layout.proc_root.mkdir()
    layout.shared_memory, layout.temporary = roots_named(roots, "shm", "tmp")
    layout.worker.mkdir(parents=True)
    for root in roots:
        root.mkdir()
    (layout.worker / "bundle.tar").write_bytes(BUNDLE)
    (layout.worker / "harness.tar.gz").write_bytes(HARNESS)
    return bind(layout, game_id)


def roots_named(roots, *names):
    return [next(root for root in roots if root.name == name) for name in names]


def bind(layout, game_id):
    """Bind the layout to the game and push its certificate, as the controller does."""
    layout.bind(game_id)
    layout.game_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (layout.game_dir / "certificate.json").write_bytes(CERTIFICATE)
    return layout


def described(name, data):
    return [f"--{name}-bytes", str(len(data)), f"--{name}-sha256", hashlib.sha256(data).hexdigest()]


# The game memory settings the controller passes by default: a 2 GiB reserve for the
# host, and at least 256 MiB left to it above the game's cap.
MEMORY_ARGUMENTS = ("--game-memory-reserve-mib", "2048", "--host-memory-floor-mib", "256")


def job_arguments(deadline=START + timedelta(hours=2), kind="play", episode=(),
                  game_id=GAME_ID, assignment=1, worker_id=None, memory=True):
    """The arguments the controller passes: the game's identity, its worker named for the
    game unless given, the harness archive's descriptor for either job, and a play job's
    certificate's, then `episode`, a play job's config, agent and caps, and unless
    `memory` is false, the game memory settings, which an earlier controller omits."""
    return ["--game-id", game_id, "--assignment", str(assignment),
            "--worker-id", worker_id or game_id,
            "--kind", kind, *described("harness", HARNESS),
            *(described("certificate", CERTIFICATE) if kind in ("play", "check") else []),
            *episode, *(MEMORY_ARGUMENTS if memory else ()),
            "--bundle-name", "bundle.tar", *described("bundle", BUNDLE),
            "--deadline", deadline.isoformat()]


def job(**arguments):
    """The job, parsed the way the worker parses it."""
    return worker.parse_job(job_arguments(**arguments))


def set_up(machine, layout, worker_id=None):
    """Run setup, as the machine's first invocation, in setup's status and log; its exit
    status. The worker is named for the game the layout is bound to unless given, and the
    layout stays bound to it."""
    bound = layout.status, layout.log
    layout.status, layout.log = layout.setup_status, layout.worker / "setup.log"
    try:
        return worker.Worker(machine, layout, machine.clock).run(
            worker.parse_setup(["--worker-id", worker_id or layout.game_dir.name]), PINS)
    finally:
        layout.status, layout.log = bound


def run(machine, layout, setup=True, **arguments):
    """Run setup unless the machine already ran it, then every stage of the game the layout
    is bound to; the game's exit status, its status file and the worker."""
    if setup and not machine.set_up:
        if set_up(machine, layout):
            raise AssertionError("the fake machine's setup failed")
        machine.set_up = True
    arguments.setdefault("game_id", layout.game_dir.name)
    runner = worker.Worker(machine, layout, machine.clock)
    code = runner.run(job(**arguments), PINS)
    return code, json.loads(layout.status.read_text()), runner

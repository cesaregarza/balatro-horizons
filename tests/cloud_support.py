"""Shared offline fixtures for the cloud runner: a fake clock, a fake SSH transport, a fake
git and a wired controller. Every key, address, fingerprint, commit and ID here is made up."""

import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import uuid
from concurrent.futures import wait
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from balatro_horizons.cli.cloud import status_report
from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.digitalocean import parse_time
from balatro_horizons.cloud.durable import durable_bytes, durable_json
from balatro_horizons.cloud.fake import (
    DeleteNotRecorded,
    FakeChannel,
    FakeProvider,
    SimulatedCrash,
)
from balatro_horizons.cloud.harness import Checkout
from balatro_horizons.cloud.install import (
    CERTIFICATE_NAME,
    HARNESS_NAME,
    SEED_NAME,
    TOKEN_NAME,
    WORKER_DIR,
    WORKER_FILES,
)
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.reconcile import reconcile
from balatro_horizons.cloud.results import EVIDENCE_NAME, RECEIPT_NAME
from balatro_horizons.cloud.settings import CloudSettings, run_tag
from balatro_horizons.config import ROOT
from balatro_horizons.evidence.provenance import native_implementation_fingerprint
from balatro_horizons.storage.journal import Store, digest

# The runtime audits a certificate binds, named here rather than imported from the store.
AUDITS = tuple(f"reports/verification/runtime-audit-{stake}.json" for stake in ("WHITE", "GOLD"))
FOREIGN_OWNER = "bh-owner:someone-else"
FINGERPRINT = "00:11:22:33:44:55:66:77:88:99:aa:bb:cc:dd:ee:ff"
# A made-up firewall ID, in the UUID form the provider uses.
FIREWALL_ID = str(uuid.UUID(int=1))
OPERATOR_SOURCE = "203.0.113.7/32"
BUNDLE_NAME = "game-bundle.tar"
BUNDLE_BYTES = b"made-up bundle contents\n"
BUNDLE_SHA256 = hashlib.sha256(BUNDLE_BYTES).hexdigest()
PINNED_KEY = "ssh-ed25519 AAAAtestpinnedhostkey"
# What OpenSSH prints when it exits 255 before any command runs.
REFUSED = {
    "unreachable": b"ssh: connect to host 192.0.2.2 port 22: Connection refused\r\n",
    "host_key_mismatch": b"Host key verification failed.\r\n",
}
# The operator's files live apart from every ledger, so they never create a ledger's
# parents. The directory outlives each Cloud and goes when the test process ends.
OPERATOR_FILES = tempfile.TemporaryDirectory(prefix="bh-operator-")
# A test of the play job alone, which a certify run never reaches.
play_only = pytest.mark.parametrize("job_kind", ["play"])
# The real seconds a held call waits for its release before it goes on regardless.
HOLD_SECONDS = 5
# Whose status or archive it is. One game per worker: the game and the worker are both
# named for the run, and its one assignment is the first. The tests state this contract
# themselves rather than read it from the controller.
IDENTITY_KEYS = {"game_id", "assignment", "worker_id"}


def game_identity(run_id):
    return {"game_id": run_id, "assignment": 1, "worker_id": run_id}


def packed(files):
    """A gzipped tar of `files`, by name, as git or the worker packs one."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return stream.getvalue()


def described(data):
    """An archive's descriptor, as a status or a run keeps it."""
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# A certify launch packs the checkout's HEAD: here a made-up commit whose tree holds these,
# and the episode configs a play launch loads, as this checkout has them.
COMMIT = "5eed" * 10
PREFIX = "src/balatro_horizons/"
CONFIGS = ("configs/smoke.yaml", "configs/gpt6-luna-smoke.yaml", "configs/claude.yaml")
HEAD_FILES = {
    "pyproject.toml": b"[project]\nname = 'stand-in'\n",
    PREFIX + "contracts.py": b"CONTRACT = 'stand-in'\n",
    PREFIX + "game/linux_bridge.py": b"BRIDGE = 'stand-in'\n",
    PREFIX + "harness/loop.py": b"LOOP = 'stand-in'\n",
    **{name: (ROOT / name).read_bytes() for name in CONFIGS},
}
HEAD_ARCHIVE = packed(HEAD_FILES)
NATIVE_FINGERPRINT = native_implementation_fingerprint(HEAD_FILES)
# A passed battery's lock and certificate, which hold every check the store makes and every
# check a play launch makes for its episode's deck and stake.
CERTIFICATE_ID = "c3" * 16
LOCK = {"schema_version": 1, "platform": "linux", "identity": "BalatroHorizons",
        "game_sha256": "1" * 64, "injector_sha256": "2" * 64, "mods_sha256": "3" * 64,
        "bundle_sha256": BUNDLE_SHA256}
PROFILE_HASH = "a" * 64


def evidence_files(certificate=(), lock=(), record=(), audit=()):
    """A battery's evidence as the worker packs it, its certificate and lock changed by
    `certificate` and `lock`. The certificate's environment hash is the digest of the lock
    as changed, unless `certificate` names one. The record holds the certificate's bytes,
    as publish writes both from one object, unless `record` changes its fields. Each
    stake's runtime audit holds both fresh processes' launch hashes, the certificate's
    profile hash, against the lock as changed, then is changed by `audit`; the certificate
    binds the audits' bytes."""
    locked = LOCK | dict(lock)
    profile = dict(certificate).get("profile_hash") or PROFILE_HASH
    audited = json.dumps({"fresh_processes": 2, "launch_profile_hashes": [profile] * 2,
                          "environment_hash": digest(locked)} | dict(audit), indent=2).encode()
    issued = {"status": "passed", "platform": "linux", "certificate_id": CERTIFICATE_ID,
              "environment_hash": digest(locked),
              "native_implementation_hash": NATIVE_FINGERPRINT, "profile_hash": PROFILE_HASH,
              "runtime_audits": {name: hashlib.sha256(audited).hexdigest() for name in AUDITS},
              } | dict(certificate)
    return {"private/environment.lock.json": json.dumps(locked, indent=2).encode(),
            "private/capability-certificate.json": json.dumps(issued, indent=2).encode(),
            f"private/capability-record-{issued['certificate_id']}.json":
                json.dumps(issued | dict(record), indent=2).encode(),
            "reports/verification/native-evidence.json": b"{}\n",
            **dict.fromkeys(AUDITS, audited)}


EVIDENCE_ARCHIVE = packed(evidence_files())
# The generation a certify run stored and selected before a play run's launch reads it.
GENERATION = "r0.stored00"


def certificate_files(certificate=(), lock=(), record=()):
    """A stored generation's files by name, as the store keeps a passed battery's, changed
    as `evidence_files` changes them."""
    return {Path(name).name: data for name, data in evidence_files(certificate, lock, record).items()
            if name.startswith("private/") or name in AUDITS}


def seed_certificate(root, files=None, generation=GENERATION):
    """Store `files` as a generation for the bundle and select it, as a certify run's store
    does, with the same durable writes."""
    folder = Path(root) / "certified" / BUNDLE_SHA256
    for name, data in (certificate_files() if files is None else files).items():
        durable_bytes(folder / "generations" / generation / name, data, private=True)
    durable_json(folder / "selected.json", {"generation": generation}, private=True)


# A play run's episode, as its store's own code writes one.
EPISODE_ID = "e9" * 16


def snapshot(root):
    """Everything under `root` by path: each file's bytes, each link's target and each
    folder's mode."""
    found = {}
    for directory, folders, files in os.walk(root):
        for name in folders + files:
            path = Path(directory) / name
            found[str(path.relative_to(root))] = (
                ("link", os.readlink(path)) if path.is_symlink()
                else ("file", path.read_bytes()) if path.is_file()
                else ("folder", stat.S_IMODE(path.stat().st_mode)))
    return found


def store_members(root, episode=EPISODE_ID):
    """What the worker packs from a store, by name: the files of the episode's folders but
    its lock, then its exposure log."""
    root, members = Path(root), {}
    for folder in ("public_runs", "private_runs"):
        for path in sorted((root / folder / episode).iterdir()):
            if path.name != ".writer.lock":
                members[f"{folder}/{episode}/{path.name}"] = path.read_bytes()
    exposure = root / "review" / f"{episode}-exposure.jsonl"
    if exposure.exists():
        members[f"review/{episode}-exposure.jsonl"] = exposure.read_bytes()
    return members


def episode_members(outcome="WIN", reason="VERIFIED_ENGINE_TERMINAL", finished=True,
                    episode=EPISODE_ID):
    """One episode's files, written through the store's own code: an observation, then a
    terminal event with `outcome` and `reason` unless the episode never `finished`."""
    with tempfile.TemporaryDirectory() as directory:
        store = Store(directory)
        store.create({"evidence_kind": "SYNTHETIC_TEST"}, {"seed": "stand-in"}, eid=episode)
        store.append(episode, "observation", {"observation_id": 1})
        if finished:
            store.finish(episode, {"episode_id": episode, "outcome": outcome,
                                   "reason": reason})
        review = Path(directory) / "review"
        review.mkdir()
        (review / f"{episode}-exposure.jsonl").write_text('{"observation_id": 1}\n')
        return store_members(directory, episode)


EPISODE_ARCHIVE = packed(episode_members())


class FakeGit:
    """Stands in for git in a certify launch: a clean checkout at COMMIT whose HEAD packs
    to `archive`, HEAD_ARCHIVE unless a test packs another. `changes` is what
    `git status --porcelain` prints, and each command in `failing` exits 128."""

    def __init__(self):
        self.changes = b""
        self.failing = set()
        self.commands = []
        self.archive = HEAD_ARCHIVE

    def __call__(self, argv, *, stdout, stderr, timeout, check):
        command = argv[3]
        self.commands.append(argv[3:])
        if command in self.failing:
            return finished(argv, 128)
        if command == "archive":
            stdout.write(self.archive)
            return finished(argv, 0, stdout=None)
        return finished(argv, 0, stdout={"status": self.changes,
                                         "rev-parse": f"{COMMIT}\n".encode()}[command])


class KindController(Controller):
    """A controller whose launches take the test's kind unless they name one, and which
    dies as a process does at a SimulatedCrash. Each sleep of its loop first waits out the
    step in flight of each of the `settled` runs. A test's sleep moves the clock without
    waiting, so while no new step starts, each pass of the loop moves it a poll at once;
    without the wait, a slow step would see far more time go by than it took."""

    def __init__(self, *arguments, kind, settled=(), **wiring):
        super().__init__(*arguments, **wiring)
        self.kind, self.settled, self.pause = kind, settled, self.sleep
        self.sleep = self.settle_then_pause

    def settle_then_pause(self, seconds):
        # A settled run's step must not be one the test holds until the loop goes on: that
        # hold goes on after HOLD_SECONDS, listed, so the test fails rather than hangs.
        wait([self.steps[run_id] for run_id in self.settled if run_id in self.steps])
        self.pause(seconds)

    def launch(self, run_id, kind=None, choice=None):
        return super().launch(run_id, kind or self.kind, choice)

    def abandon(self):
        # A dead process tears nothing down: the restart finds every run as it was left.
        if not isinstance(sys.exception(), SimulatedCrash):
            super().abandon()


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
        # Runs' steps, each on a thread of its own, advance it as the controller's sleep does.
        self.lock = threading.Lock()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        with self.lock:
            self.now += timedelta(seconds=seconds)


def cloud_settings(**overrides):
    values = {
        "controller_id": "test-ctl", "infrastructure_budget_usd": 1.0, "max_run_hours": 2,
        "hourly_price_usd": 0.1, "boot_timeout_seconds": 300, "heartbeat_grace_seconds": 120,
        "cleanup_verify_seconds": 60, "retry_base_seconds": 1, "retry_max_seconds": 8,
        "poll_seconds": 10,
    }
    return CloudSettings(**values | overrides)


def worker_status(state="running", stage="episode", reason=None, actions=None, beats=None,
                  evidence=None):
    """A status file as the worker writes it. The heartbeat count, and the committed-move
    count only an earlier worker wrote, are written only when a test gives them, as is the
    descriptor of `evidence`, the archive the worker packed."""
    status = {"stage": stage, "state": state, "reason": reason,
              "started_at": {stage: "2026-11-24T12:04:00+00:00"},
              "observed": {"kernel": "6.8.0-test"}}
    if actions is not None:
        status["actions"] = actions
    if beats is not None:
        status["beats"] = beats
    if evidence is not None:
        status["evidence_archive"] = described(evidence)
    return status


class FakeTransport:
    """Stands in for OpenSSH and ssh-keygen: scripted answers, no connection, no real key."""

    def __init__(self):
        self.calls = []
        # Answers for the next SSH calls, given before any command could run.
        self.refusals = []
        # A step that fails ("failed"), times out ("timed_out") or finds the host unreachable
        # ("unreachable") on every call.
        self.failures = {}
        # Status files the worker reports in turn, as dicts or raw bytes; the last repeats.
        # A dict gives each run, by its ID, a list of its own.
        self.statuses = [worker_status()]
        # A run's SSH call, by run ID and step, held until its event is set; one that waits
        # HOLD_SECONDS instead goes on, listed here, so the test fails rather than hangs.
        self.holds = {}
        self.held_out = []
        # Called with each SSH call's run ID and step before it answers.
        self.on_call = None
        # What a read of the run's archive streams, and the files it went to.
        self.evidence = EPISODE_ARCHIVE
        self.streamed = []
        # What a read of a check run's receipt prints; unset, the worker wrote none.
        self.receipt = None
        # On the clock, a call that times out runs to its timeout. Any other call takes its
        # step's seconds here, even past its timeout.
        self.durations = {}
        self.clock = None
        self.keygen_failure = False
        self.key_directories = []
        # Each tunnel started, in order; a tunnel also shows among the calls.
        self.tunnels = []

    def start(self, argv):
        """A model run's tunnel: no connection, a process that runs until it is stopped."""
        self.calls.append(("tunnel", list(argv), None, None))
        tunnel = FakeTunnel(list(argv))
        self.tunnels.append(tunnel)
        return tunnel

    def run(self, argv, *, stdin=None, stdout=None, timeout):
        if argv[0] == "ssh-keygen":
            return self.keygen(argv)
        step, run_id = step_of(argv[-1], stdin), run_of(argv)
        self.calls.append((step, list(argv), stdin, timeout))
        if self.on_call is not None:
            self.on_call(run_id, step)
        held = self.holds.pop((run_id, step), None)
        if held is not None and not held.wait(HOLD_SECONDS):
            self.held_out.append((run_id, step))
        timed_out = not self.refusals and self.failures.get(step) == "timed_out"
        if self.clock is not None:
            self.clock.advance(timeout if timed_out else self.durations.get(step, 0))
        if self.refusals:
            return finished(argv, 255, stderr=REFUSED[self.refusals.pop(0)])
        if timed_out:
            raise subprocess.TimeoutExpired(argv, timeout)
        if self.failures.get(step) == "failed":
            return finished(argv, 1, stderr=b"command failed\n")
        if self.failures.get(step) in REFUSED:
            return finished(argv, 255, stderr=REFUSED[self.failures[step]])
        if step == "evidence":
            # Like head -c, it writes no more than the command's cap.
            self.streamed.append(stdout)
            stdout.write_bytes(self.evidence[:int(shlex.split(argv[-1])[2])])
            return finished(argv, 0)
        if step == "receipt":
            return finished(argv, 0, stdout=(self.receipt or b"")[:int(shlex.split(
                argv[-1])[2])])
        if step != "status":
            return finished(argv, 0)
        statuses = self.statuses[run_id] if isinstance(self.statuses, dict) else self.statuses
        status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        return finished(argv, 0, stdout=status if isinstance(status, bytes)
                        else json.dumps(bound_to(status, run_id)).encode())

    def keygen(self, argv):
        path = Path(argv[argv.index("-f") + 1])
        self.key_directories.append(path.parent)
        if self.keygen_failure:
            return finished(argv, 1)
        path.write_text("stand-in private half\n")
        path.with_name(path.name + ".pub").write_text(PINNED_KEY + " \n")
        return finished(argv, 0)

    def steps(self):
        return [call[0] for call in self.calls]

    def runs_steps(self):
        """Each SSH call's run ID and step, in order; a tunnel names no run."""
        return [(run_of(call[1]), call[0]) for call in self.calls if call[0] != "tunnel"]


def worker_invocations(command):
    """The controller's start command's outer words, and the worker's two invocations in
    it, setup's and the game's, each as the argv after the worker's path."""
    outer = shlex.split(command)
    assert "-c" in outer, "the start runs no setup-then-game script"
    script = shlex.split(outer[outer.index("-c") + 1])
    found = []
    for at, word in enumerate(script):
        if word == f"{WORKER_DIR}/worker.py":
            assert script[at - 2:at] == ["/usr/bin/python3", "-I"]
            found.append(script[at + 1:script.index(">>", at)])
    setup, game = found
    return outer, setup, game


def game_arguments(command):
    """The game's own arguments in the start command, as the worker's parse_job takes them."""
    _, _, game = worker_invocations(command)
    assert game[0] == "game"
    return game[1:]


def bound_to(status, run_id):
    """A status as the run's own worker writes it: its game's identity, and its archive's,
    unless the test gave either an identity of its own."""
    if run_id is None or IDENTITY_KEYS & status.keys():
        return status
    identity = game_identity(run_id)
    archive = status.get("evidence_archive")
    if isinstance(archive, dict) and not IDENTITY_KEYS & archive.keys():
        status = {**status, "evidence_archive": {**archive, **identity}}
    return {**status, **identity}


def run_of(argv):
    """The run an SSH call is for, named by the file that pins its host key, if any."""
    option = next((arg for arg in argv if arg.startswith("UserKnownHostsFile=")), None)
    return None if option is None else Path(option.split("=", 1)[1].strip('"')).name


def launch_lines(out):
    """A launch's result lines, one a run, without the status report printed after them."""
    return [json.loads(line) for line in out.split("\n") if line.startswith('{"')]


class FakeTunnel:
    """Stands in for the tunnel's ssh process. It runs until stopped; a test that sets
    `returncode` has it exit on its own."""

    def __init__(self, argv):
        self.argv = argv
        self.returncode = None
        self.signals = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.signals.append("terminate")
        self.returncode = -15

    def kill(self):
        self.signals.append("kill")
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def step_of(command, stdin):
    if command.endswith("worker.py fetch"):
        return "fetch"
    if isinstance(stdin, Path):
        if CERTIFICATE_NAME in command:
            return "push_certificate"
        return "push_harness" if HARNESS_NAME in command else "push_bundle"
    if isinstance(stdin, bytes):
        return next((step for name, step in ((TOKEN_NAME, "push_token"),
                                             (SEED_NAME, "push_seed")) if name in command),
                    "push_worker")
    if command == "true":
        return "probe"
    if "systemd-run" in command:
        return "start"
    if "status.json" in command:
        return "status"
    if EVIDENCE_NAME in command:
        return "evidence"
    if RECEIPT_NAME in command:
        return "receipt"
    raise AssertionError("unexpected remote command")


def finished(argv, code, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(argv, code, stdout, stderr)


def admitting_firewall(owner_tag):
    """A firewall as the API returns it, restricted the way the preflight requires."""
    return {"id": FIREWALL_ID, "name": "workers", "tags": [owner_tag],
            "inbound_rules": [{"protocol": "tcp", "ports": "22",
                               "sources": {"addresses": [OPERATOR_SOURCE]}}],
            "outbound_rules": [{"protocol": "tcp", "ports": "all",
                                "destinations": {"addresses": ["0.0.0.0/0", "::/0"]}}]}


def offered_size(settings, **overrides):
    """The configured size as the API lists it, offered in the region at the configured price."""
    return {"slug": settings.size, "available": True, "price_hourly": settings.hourly_price_usd,
            "price_monthly": 42.0, "regions": ["sfo3", settings.region]} | overrides


def admit_preflight(provider, settings):
    """Give the fake provider the key, firewall and size the preflight checks for."""
    provider.ssh_keys = {FINGERPRINT}
    provider.firewalls = {FIREWALL_ID: admitting_firewall(settings.owner_tag)}
    provider.sizes = [offered_size(settings, slug="s-1vcpu-1gb"), offered_size(settings)]


@dataclass
class Cloud:
    root: object
    settings: CloudSettings = field(default_factory=cloud_settings)
    provider: FakeProvider = field(default_factory=FakeProvider)
    channel: FakeChannel = field(default_factory=FakeChannel)
    clock: FakeClock = field(default_factory=FakeClock)
    transport: FakeTransport = field(default_factory=FakeTransport)
    # The kind of job each launch takes unless it names one.
    kind: str = "play"

    def __post_init__(self):
        self.ledger = Ledger(self.root)
        self.git = FakeGit()
        if self.kind == "certify":
            # A certify worker reports its battery as a play worker reports its episode.
            self.transport.statuses = [worker_status(stage="battery")]
            self.transport.evidence = EVIDENCE_ARCHIVE
        self.seeded = False
        # The fake provider stamps creation times and its action log from this clock.
        self.provider.clock = self.clock
        self.transport.clock = self.clock
        # Every DELETE the fake provider sees must already be recorded in this ledger.
        self.provider.ledger_root = self.ledger.root
        admit_preflight(self.provider, self.settings)
        operator = Path(tempfile.mkdtemp(dir=OPERATOR_FILES.name))
        self.key_path = operator / "access_key"
        self.key_path.write_text("stand-in for the access key; never used\n")
        self.bundle_path = operator / BUNDLE_NAME
        self.bundle_path.write_bytes(BUNDLE_BYTES)
        self.unrelated = [
            self.provider.seed(),
            self.provider.seed("web", "production"),
            self.provider.seed(FOREIGN_OWNER, run_tag("r1")),
            self.provider.seed(FOREIGN_OWNER),
            self.provider.seed(run_tag("r1")),
        ]

    @property
    def finished_reason(self):
        """How a run is torn down once the fake channel reports its worker finished. That
        report has no archive, so a certify run has no certificate to store, and a play run
        no store to import."""
        return "certificate_not_stored" if self.kind == "certify" else "store_not_imported"

    def access_file(self):
        """The access settings as operations writes them."""
        return {"ssh_key_path": str(self.key_path), "ssh_key_fingerprint": FINGERPRINT,
                "firewall_id": FIREWALL_ID,
                "bundle": {"path": str(self.bundle_path), "name": BUNDLE_NAME,
                           "bytes": len(BUNDLE_BYTES), "sha256": BUNDLE_SHA256}}

    def wiring(self):
        if self.kind == "play" and not self.seeded:
            # A play launch reads the certificate a certify run stored before it.
            seed_certificate(self.root)
            self.seeded = True
        return {"channel": self.channel, "clock": self.clock, "sleep": self.clock.advance,
                "access": AccessSettings.model_validate(self.access_file()),
                "transport": self.transport,
                "checkout": Checkout(self.root / "checkout", run=self.git)}

    def controller(self, **overrides):
        return KindController(self.ledger, self.provider, self.settings, kind=self.kind,
                              **self.wiring() | overrides)

    def restarted(self, **overrides):
        """A fresh controller over a fresh ledger object on the same directory."""
        return KindController(Ledger(self.root), self.provider, self.settings, kind=self.kind,
                              **self.wiring() | overrides)

    def install_steps(self):
        """The install's SSH calls for this kind, the start last: the worker's files, the
        bundle and the harness, and a play run's certificate after them."""
        certificate = ["push_certificate"] if self.kind == "play" else []
        # The worker's own files, and its job's stages.
        workers = ["push_worker"] * (len(WORKER_FILES) + 1)
        return ["probe", *workers, "push_bundle", "push_harness", *certificate, "start"]

    def creates(self):
        return [call for call in self.provider.calls if call[0] == "create"]

    def reconcile(self):
        return reconcile(self.ledger, self.provider, self.settings, clock=self.clock,
                         sleep=self.clock.advance, wait_seconds=0)

    def active_alerts(self):
        """The alerts status shows, read from a fresh ledger on the same directory."""
        return status_report(Ledger(self.root), self.settings, self.clock())["alerts"]

    def alert_codes(self):
        return [alert["code"] for alert in self.active_alerts()]

    def owned_ids(self, run_id):
        tags = {self.settings.owner_tag, run_tag(run_id)}
        return [d.id for d in self.provider.inventory.values() if tags <= set(d.tags)]

    def launched(self, run_id="r1", controller=None, choice=None):
        """Launch one run, with `choice` if given, and tick until its worker reports its job
        started and the run is running. A step still going after its tick's wait, as one
        may be under a short poll, ends before the run is read."""
        controller = controller or self.controller()
        assert controller.launch(run_id, choice=choice)["outcome"] == "launched"
        for _ in range(5):
            controller.tick()
            wait(list(controller.steps.values()))
            controller.collect()
            if self.ledger.get(run_id).state != "provisioning":
                break
        assert self.ledger.get(run_id).state == "running"
        return controller

    def assert_unrelated_survive(self):
        for droplet in self.unrelated:
            assert self.provider.inventory.get(droplet.id) == droplet
        assert not {d.id for d in self.unrelated} & set(self.provider.deleted())

    def game(self, run_id="r1"):
        """The game on the worker `run_id`, as the ledger holds it now."""
        return self.ledger.game_of(self.ledger.get(run_id))

    def assert_torn_down(self, run_id, reason):
        """The worker is torn down, verified and settled, and its game, if it has one, ended
        with `reason`. The worker's own reason is the same, except after an import, which
        moves only its game's result on from `import_pending`."""
        record = self.ledger.get(run_id)
        game = self.ledger.game_of(record)
        result = record.teardown_reason if game is None else game.result
        assert (record.state, result) == ("torn_down", reason)
        assert game is None or game.ended
        assert record.teardown_reason in (reason, "import_pending")
        assert record.verified_at is not None and record.settled_usd is not None
        assert self.owned_ids(run_id) == []
        self.assert_unrelated_survive()
        return record


class OneAtATime:
    """The fake provider behind a lock, so runs' steps on threads of their own reach it one
    call at a time, as requests reach the real API. A call held by its method and first
    argument waits for its event first, outside the lock. Each DELETE must find its attempt
    recorded, stamped no later than the call: another run's step may move the shared clock
    between that record and the call, so the exact stamp can't be required."""

    def __init__(self, provider, ledger_root, clock):
        provider.ledger_root = None
        self.provider, self.ledger_root, self.clock = provider, Path(ledger_root), clock
        self.lock = threading.Lock()
        self.holds = {}
        self.held_out = []

    def __getattr__(self, name):
        attribute = getattr(self.provider, name)
        if not callable(attribute):
            return attribute

        def call(*arguments, **keywords):
            held = self.holds.pop((name, *arguments[:1]), None)
            if held is not None and not held.wait(HOLD_SECONDS):
                self.held_out.append((name, *arguments[:1]))
            with self.lock:
                if name == "delete_droplet":
                    self.require_recorded(arguments[0])
                return attribute(*arguments, **keywords)

        return call

    def require_recorded(self, droplet_id):
        stamps = [parse_time(resource["delete_requested_at"])
                  for path in (self.ledger_root / "runs").glob("*.json")
                  for resource in json.loads(path.read_text())["resources"]
                  if resource["id"] == droplet_id and resource.get("delete_requested_at")]
        if not any(stamp <= self.clock() for stamp in stamps):
            raise DeleteNotRecorded(droplet_id)


class DigitalOceanStub:
    """Answers the Droplet, action and preflight endpoints in memory, as an httpx handler."""

    def __init__(self, settings=None):
        settings = settings or cloud_settings()
        self.droplets = {}
        self.actions = []
        self.requests = []
        # A status here answers every create with that error and makes nothing.
        self.create_status = None
        # IDs kept out of the tag and name listings, as a lagging index would.
        self.unlisted = set()
        # IDs kept out of the tag listings only, while the name filter still sees them.
        self.tag_hidden = set()
        # IDs that answer 404 by ID, though the Droplet still exists.
        self.id_hidden = set()
        # A status here answers a DELETE with it; the Droplet is removed regardless, and
        # unless the status is 404 the action log shows its destroy.
        self.delete_status = None
        # A status here answers every read of a live Droplet by ID, as an outage would,
        # with these headers.
        self.read_status = None
        self.read_headers = {}
        # A function of the log, newest first, that returns the pages `/actions` serves, in
        # order, so a test can serve the log in any order. Unset, the log is one page.
        self.action_pages = None
        # Stamps the destroy actions DELETEs leave in the action log, and the log.
        self.clock = FakeClock()
        # Each request and each wait of a client that sleeps through `wait`, in order, as
        # ("request", when, request) or ("wait", when, seconds).
        self.log = []
        self.keys = {FINGERPRINT}
        self.firewalls = {FIREWALL_ID: admitting_firewall(settings.owner_tag)}
        self.sizes = [offered_size(settings)]

    def wait(self, seconds):
        """A client's sleep before a retry, spent on the clock."""
        self.log.append(("wait", self.clock(), seconds))
        self.clock.advance(seconds)

    def __call__(self, request):
        self.requests.append(request)
        self.log.append(("request", self.clock(), request))
        path = request.url.path.removeprefix("/v2")
        if path == "/droplets" and request.method == "POST":
            return self.create(json.loads(request.content))
        if path == "/actions":
            # Newest first, as the live log is.
            log = sorted(self.actions, key=lambda action: action["started_at"], reverse=True)
            if self.action_pages is None:
                return page_of("actions", log)
            return numbered_page(self.action_pages(log), int(request.url.params["page"]))
        if path == "/sizes":
            return page_of("sizes", self.sizes)
        if path.startswith(("/account/keys/", "/firewalls/")):
            return self.preflight_read(path)
        if path == "/droplets":
            params = request.url.params
            listed = [d for d in self.droplets.values() if d["id"] not in self.unlisted]
            if "name" in params:
                found = [d for d in listed if d["name"].lower() == params["name"].lower()]
            else:
                found = [d for d in listed if params["tag_name"] in d["tags"]
                         and d["id"] not in self.tag_hidden]
            return page_of("droplets", found)
        droplet_id = int(path.rsplit("/", 1)[1])
        if droplet_id not in self.droplets or droplet_id in self.id_hidden:
            return httpx.Response(404, json={"id": "not_found", "message": "gone"})
        if request.method == "DELETE":
            return self.delete(droplet_id)
        if self.read_status is not None:
            return httpx.Response(self.read_status, headers=self.read_headers)
        return httpx.Response(200, json={"droplet": self.droplets[droplet_id]})

    def preflight_read(self, path):
        kind, name = path.rsplit("/", 1)
        if kind == "/account/keys" and name in self.keys:
            return httpx.Response(200, json={"ssh_key": {"id": 512, "fingerprint": name}})
        if kind == "/firewalls" and name in self.firewalls:
            return httpx.Response(200, json={"firewall": self.firewalls[name]})
        return httpx.Response(404, json={"id": "not_found", "message": "missing"})

    def create(self, body):
        if self.create_status is not None:
            return httpx.Response(self.create_status, json={"id": "server_error"})
        droplet_id = 5000 + len(self.requests)
        networks = {"v4": [{"ip_address": "192.0.2.200", "type": "private"},
                           {"ip_address": "198.51.100.7", "type": "public"}], "v6": []}
        self.droplets[droplet_id] = {"id": droplet_id, "name": body["name"], "status": "active",
                                     "tags": body["tags"], "created_at": "2026-11-24T12:00:00Z",
                                     "networks": networks}
        self.actions.append({"id": droplet_id + 1, "type": "create", "resource_type": "droplet",
                             "resource_id": droplet_id, "status": "completed",
                             "started_at": "2026-11-24T12:00:00Z"})
        return httpx.Response(202, json={"droplet": self.droplets[droplet_id]})

    def delete(self, droplet_id):
        del self.droplets[droplet_id]
        if self.delete_status != 404:
            self.actions.append({"id": 90000 + len(self.actions), "type": "destroy",
                                 "resource_type": "droplet", "resource_id": droplet_id,
                                 "status": "completed",
                                 "started_at": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")})
        return httpx.Response(self.delete_status or 204)


def page_of(key, items):
    return httpx.Response(200, json={key: items, "links": {}, "meta": {"total": len(items)}})


def numbered_page(pages, number):
    """Page `number` of an action log served in `pages`, linking the next while one follows."""
    following = {"pages": {"next": f"https://api.digitalocean.com/v2/actions?page={number + 1}"}}
    return httpx.Response(200, json={"actions": pages[number - 1],
                                     "links": following if number < len(pages) else {},
                                     "meta": {"total": sum(len(page) for page in pages)}})


def page_across_the_cutoff():
    """Other Droplets' actions, neatly sorted newest first, from just before the fake clock
    starts to an hour before it. The page crosses the cutoff of a run created as the clock
    starts, so a read that trusts the order stops after it."""
    start = FakeClock().now
    return [{"id": 80000 + n, "type": "power_on", "resource_type": "droplet",
             "resource_id": 6000 + n, "status": "completed",
             "started_at": (start - before).strftime("%Y-%m-%dT%H:%M:%SZ")}
            for n, before in enumerate((timedelta(minutes=1), timedelta(minutes=2),
                                        timedelta(hours=1)))]


# What a leaf of a network shape may say.
SHAPE_LEAVES = {"string", "number", "boolean", "null", "object", "array"}
PLAIN_FIELD_NAME = r"[A-Za-z_][A-Za-z0-9_]*"


def parses_as_address(text):
    try:
        ipaddress.ip_interface(text)
    except ValueError:
        return False
    return True


def keys_and_leaves(value):
    """Each key and each leaf of a JSON value, as ("key", text) or ("leaf", value)."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield "key", key
            yield from keys_and_leaves(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from keys_and_leaves(inner)
    else:
        yield "leaf", value


def addresses_in(value):
    """The strings of a JSON value, keys included, that parse as an address."""
    return [text for _, text in keys_and_leaves(value)
            if isinstance(text, str) and parses_as_address(text)]


def assert_shape_holds_no_address(shape, addresses):
    """Every key is a plain field name or "?", every leaf names a type, none of them parses
    as an address, and none of `addresses` appears anywhere in the shape."""
    for kind, text in keys_and_leaves(shape):
        assert isinstance(text, str)
        if kind == "key":
            assert text == "?" or re.fullmatch(PLAIN_FIELD_NAME, text)
        else:
            assert text in SHAPE_LEAVES
        assert not parses_as_address(text)
    assert not [address for address in addresses if address in json.dumps(shape)]

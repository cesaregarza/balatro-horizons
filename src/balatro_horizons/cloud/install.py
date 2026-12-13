"""Install and start the worker on an active Droplet, then read its status file.

The order is fixed: wait for SSH with the pinned host key, push the worker, the stages
both jobs share, the job's own stages and the pins, push the bundle, the harness archive,
a play run's certificate and a model run's token, open a model run's link to its proxy,
then start the worker detached, so no tick waits on the install. Each later tick reads
the worker's status file. The boot timeout covers all of it, from the create until the
worker reports that the episode, or the battery, has started. Each step starts only while
time is left before the earlier of the boot and run deadlines, read from the clock as it
starts, and may take no more than that time.
"""

import json
import math
import shlex
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from pydantic import ValidationError

from .certificates import CERTIFICATE, generation_file
from .durable import durable_json
from .harness import harness_path
from .hostkey import known_hosts_path
from .ledger import IDENTITY, CheckStatus, WorkerStatus
from .provider import worker_failure
from .seed_checks import SeedRefUnavailable, bound_seed
from .seeded import mark_start_sent
from .seeded import run_seed as seeded_bound_seed
from .seeded import run_start as seeded_start
from .ssh import RETRIED, Reply, ssh

# On the Droplet, root-only and outside any login home. The worker uses the same paths:
# what setup installs and the shared archives here, and each game's own files in its
# directory under GAMES_DIR, named by its game ID.
WORKER_DIR = "/var/lib/bh-worker"
GAMES_DIR = f"{WORKER_DIR}/games"
WORKER_SOURCE = Path(__file__).parent / "worker"
# The worker, its reset, its failure diagnostics, the stages both jobs share and the pins;
# the worker loads the rest and each job's own stages from their files, by their paths.
WORKER_FILES = ("worker.py", "reset.py", "diagnostics.py", "harness_setup.py", "pins.toml")
KIND_FILES = {"play": "episode.py", "certify": "certify.py", "check": "check.py"}
# A check job installs its certificate with the play job's own stage, loaded beside it.
KIND_NEEDS = {"check": ("play",)}
# Where the harness archive lands beside the worker, and a play run's certificate in the
# game's directory.
HARNESS_NAME = "harness.tar.gz"
CERTIFICATE_NAME = "certificate.json"
# A model run's token, and the socket its tunnel forwards to the proxy, in the game's
# directory.
TOKEN_NAME = "model-token"
SOCKET_NAME = "model.sock"
# A check run's one seed, in the game's directory.
SEED_NAME = "seed.json"
# The worker reports one of these once the episode, or the battery, has started.
STARTED = (("episode", "running"), ("battery", "running"), ("check", "running"))
CALL_SECONDS = 60
# The bundle push may take all the time left, and no more.
BUNDLE_SECONDS = math.inf
STATUS_BYTES = 64 * 1024


@dataclass(frozen=True)
class Progress:
    """One boot step's result. With neither failure nor playing set, the run waits."""

    failure: str | None = None
    # The episode, or the battery, has started, or has already finished.
    playing: bool = False
    # The worker's report, kept on the run.
    status: WorkerStatus | None = None


@dataclass(frozen=True)
class StatusRead:
    reply: Reply
    status: WorkerStatus | None = None
    malformed: bool = False
    # A status that names another game, assignment or worker than the run's own.
    mismatched: bool = False


def game_identity(run_id):
    """One game per worker: the game is the run, its one assignment the first, and its
    worker the run's own machine."""
    return {"game_id": run_id, "assignment": 1, "worker_id": run_id}


def game_directory(run_id):
    return f"{GAMES_DIR}/{run_id}"


def model_socket(run_id):
    return f"{game_directory(run_id)}/{SOCKET_NAME}"


def status_command(run_id):
    """The game's status, or while it has none, setup's. A missing file reads as nothing."""
    return (f"cat {game_directory(run_id)}/status.json 2>/dev/null"
            f" || cat {WORKER_DIR}/setup.json 2>/dev/null || true")


def unbound(status):
    """The status as the ledger keeps it: the identity it was checked by is left out, so
    a record stays in the shape earlier releases read."""
    archive = status.evidence_archive
    if archive is not None:
        archive = archive.model_copy(update=dict.fromkeys(IDENTITY))
    return status.model_copy(update=dict.fromkeys(IDENTITY) | {"evidence_archive": archive})


def bound_read(reply, record, status):
    """The read of a status the run may trust: setup's own, which is news only once it
    failed, or the game's, whose identity and its archive's match the run's."""
    expected = game_identity(record.run_id)
    if status.worker_id != expected["worker_id"]:
        return StatusRead(reply, mismatched=True)
    if status.game_id is None and status.assignment is None:
        return StatusRead(reply, status if status.state == "failed" else None)
    archive = status.evidence_archive
    if (identity_of(status) != expected
            or archive is not None and identity_of(archive) != expected):
        return StatusRead(reply, mismatched=True)
    return StatusRead(reply, status)


def identity_of(found):
    return {name: getattr(found, name) for name in IDENTITY}


def boot_timeout_reason(record):
    """A pin still unverified at the boot timeout is named; anything else is a boot failure."""
    return "host_key_mismatch" if record.last_ssh_failure == "host_key_mismatch" else "boot_failed"


def boot_deadline(record, settings):
    """When the boot timeout ends. Like the run deadline, it holds from that instant on."""
    return record.created_at + timedelta(seconds=settings.boot_timeout_seconds)


def stop_reason(record, settings, now):
    """Why a supervised run must stop at `now`, whatever its worker reports: a cancel, the
    run deadline, then while it provisions, the boot deadline. Every check uses this."""
    if record.cancel_requested:
        return "cancelled"
    if now >= record.deadline:
        return "deadline"
    if record.state == "provisioning" and now >= boot_deadline(record, settings):
        return boot_timeout_reason(record)
    return None


class WorkerLink:
    """SSH calls to one run's Droplet, as root, through the run's pinned host key."""

    def __init__(self, transport, access, ledger_root, settings=None):
        self.transport = transport
        self.access = access
        self.ledger_root = ledger_root
        # Where a seeded run's bound seed is read, to refuse a status that holds it.
        self.settings = settings

    def call(self, record, command, *, stdin=None, stdout=None, timeout=CALL_SECONDS):
        return ssh(self.transport, self.access.ssh_key_path,
                   known_hosts_path(self.ledger_root, record.run_id), record.address, command,
                   stdin=stdin, stdout=stdout, timeout=timeout)

    def read_status(self, record, timeout=CALL_SECONDS):
        """The one place a worker's status is parsed. A check run's must fit the closed
        check model and hold its bound seed nowhere, as the receipt is checked, and its data
        the record then keeps as the generic status; a play or certify run's fits the generic
        one. A seeded run's follows the check's rules too: no tails, no observed seed and
        its bound seed nowhere. A status that fits neither, or whose seed can't be read to
        check it, is malformed; one that fits but names another game, assignment or worker
        is mismatched, so a stale one is never read as this game's."""
        reply = self.call(record, status_command(record.run_id), timeout=timeout)
        if not reply.ok or not reply.stdout.strip():
            return StatusRead(reply)
        if len(reply.stdout) > STATUS_BYTES:
            return StatusRead(reply, malformed=True)
        try:
            if record.kind == "check":
                check = CheckStatus.model_validate_json(reply.stdout)
                if bound_seed(self.ledger_root, record.seed_ref) in check.model_dump_json():
                    return StatusRead(reply, malformed=True)
                status = check.as_worker_status()
            else:
                status = WorkerStatus.model_validate_json(reply.stdout)
                if record.classification == "seeded" and self.seed_shown(record, reply.stdout,
                                                                        status):
                    return StatusRead(reply, malformed=True)
            return bound_read(reply, record, status)
        except (ValidationError, SeedRefUnavailable):
            return StatusRead(reply, malformed=True)

    def seed_shown(self, record, data, status):
        """Whether a seeded run's status breaks the check's rules: a log tail or an observed
        seed, which could hold the seed, or the bound seed itself anywhere in its bytes. A
        seed that can't be read to check counts as shown."""
        if status.evidence or "seed" in status.observed:
            return True
        try:
            seed = seeded_bound_seed(self.settings, self.ledger_root, record.run_id)
        except (OSError, ValueError):
            return True
        return seed.encode() in data or seed in status.model_dump_json()


class Install:
    """Boot steps for one provisioning run, from an active Droplet to the start of its job."""

    def __init__(self, ledger, provider, link, settings, clock, models=None):
        self.ledger = ledger
        self.provider = provider
        self.link = link
        self.settings = settings
        self.clock = clock
        # The model runs' links, which only the launch's process holds.
        self.models = models

    def step(self, record):
        if record.worker_started_at is not None:
            return self.check_worker(record)
        droplet, gone = self.read_droplet(record)
        if gone:
            return Progress(failure="boot_failed")
        if droplet is None or droplet.status != "active":
            return Progress()
        # Before the address check, so a run that fails it still shows what the provider sent.
        keep_network_shape(self.ledger.root, record.run_id, droplet.network_shape)
        if droplet.public_ipv4 is None:
            return Progress(failure="no_public_ipv4")
        if record.address is None:
            record.address = droplet.public_ipv4
            self.ledger.save(record)
        return self.start_worker(record)

    def read_droplet(self, record):
        """The Droplet, and whether it is known gone; a failed read is neither. The read may
        take only the time left, and one that runs out of it has failed."""
        droplet_id = min(record.resource_ids(), default=None)
        if droplet_id is None:
            return None, True
        try:
            droplet = self.provider.get_droplet(
                droplet_id, time_left=lambda: self.time_left(record)[1])
        except Exception:
            return None, False
        return droplet, droplet is None

    def start_worker(self, record):
        if record.model_run is not None and (self.models is None
                                             or not self.models.ready(record)):
            # Only the process that recorded a model run holds its key and token.
            return Progress(failure="model_link_unavailable")
        try:
            for step, command, stdin, timeout in self.install_calls(record):
                stop, left = self.time_left(record)
                if stop:
                    return Progress(failure=stop)
                if step == "start" and record.classification == "seeded":
                    try:
                        mark_start_sent(self.settings, self.ledger.root, record.run_id)
                    except (OSError, ValueError):
                        # Unrecorded, a start could be sent and its game later judged unplayed.
                        return Progress(failure="start_unrecorded")
                if step == "start" and record.model_run is not None:
                    failure = self.models.open(record)
                    if failure:
                        return Progress(failure=failure)
                reply = self.call(record, command, stdin=stdin, timeout=min(timeout, left))
                if not reply.ok:
                    return self.failed_call(record, step, reply)
        except SeedRefUnavailable:
            # Raised as the seed's push is built, so none of it was sent and the worker
            # was not started.
            return Progress(failure="seed_ref_unavailable")
        record.worker_started_at = self.clock()
        self.ledger.save(record)
        return Progress()

    def install_calls(self, record):
        """The pinned probe, the worker's files, the bundle, the harness, a play or check run's
        certificate, a check run's seed and a model run's token, then the detached start. A
        model run's link opens just before the start. The game's own files go in its
        directory."""
        bundle = self.link.access.bundle
        game = game_directory(record.run_id)
        yield "probe", "true", None, CALL_SECONDS
        seeded = record.classification == "seeded"
        # A seeded play job deletes what its seed reached with the check job's cleanup.
        kinds = (record.kind, *KIND_NEEDS.get(record.kind, ()), *(("check",) if seeded else ()))
        for name in (*WORKER_FILES, *(KIND_FILES[kind] for kind in kinds)):
            source = (WORKER_SOURCE / name).read_bytes()
            yield "push_worker", push_command(name), source, CALL_SECONDS
        yield "push_bundle", push_command(bundle.name), bundle.path, BUNDLE_SECONDS
        # A batch's runs share the archive, named after its first run.
        yield ("push_harness", push_command(HARNESS_NAME),
               harness_path(self.ledger.root, record.batch), BUNDLE_SECONDS)
        certificate = record.certificate_used
        if certificate is not None:
            yield ("push_certificate", push_command(CERTIFICATE_NAME, game),
                   generation_file(self.ledger.root, bundle.sha256, certificate.generation,
                                   CERTIFICATE), CALL_SECONDS)
        if record.seed_ref is not None:
            # On stdin, so the seed is in no argument list; the one slot, in the file's shape.
            # The seed bound at admission, on every attempt; never the operator's file.
            seed = bound_seed(self.ledger.root, record.seed_ref)
            yield ("push_seed", push_command(SEED_NAME, game),
                   json.dumps({"seeds": [seed]}).encode(), CALL_SECONDS)
        configuration = record.configuration
        if seeded:
            # As a check run's, on stdin and on every attempt, read through its private record,
            # which keeps its pair too. Unreadable, nothing is started.
            try:
                seed, configuration = seeded_start(self.settings, self.ledger.root,
                                                   record.run_id)
            except (OSError, ValueError):
                raise SeedRefUnavailable from None
            yield ("push_seed", push_command(SEED_NAME, game),
                   json.dumps({"seeds": [seed]}).encode(), CALL_SECONDS)
        if record.model_run is not None:
            # On stdin, so the token is in no argument list.
            yield ("push_token", push_command(TOKEN_NAME, game),
                   self.models.token(record.run_id).encode(), CALL_SECONDS)
        # Read as the start is built, just before it is sent: the unit ends by the deadline.
        # Never 0, which several systemd timeouts read as no limit: under a second left still
        # ends in one.
        seconds = max(1, math.floor((record.deadline - self.clock()).total_seconds()))
        command = start_command(bundle, record.deadline, record.kind, record.harness,
                                certificate, record.config, record.model_run, seeded,
                                configuration, record.soul_check, run_id=record.run_id,
                                seconds=seconds)
        yield "start", command, None, CALL_SECONDS

    def check_worker(self, record):
        stop, left = self.time_left(record)
        if stop:
            return Progress(failure=stop)
        read = self.link.read_status(record, timeout=min(CALL_SECONDS, left))
        self.note_failure(record, read.reply)
        if not read.reply.ok:
            return self.failed_call(record, "status", read.reply)
        if read.malformed:
            return Progress(failure="worker_status_malformed")
        if read.mismatched:
            return Progress(failure="worker_status_mismatch")
        status = read.status
        if status is None:
            return Progress()
        if status.state == "failed":
            return Progress(failure=worker_failure(record, status), status=status)
        if status.state == "finished" or (status.stage, status.state) in STARTED:
            return Progress(playing=True, status=status)
        return Progress()

    def time_left(self, record):
        """Read the clock: why the boot must stop now, if it must, and the seconds left
        before the earlier of the boot and run deadlines. Earlier calls' time is spent."""
        now = self.clock()
        ends = min(boot_deadline(record, self.settings), record.deadline)
        return stop_reason(record, self.settings, now), (ends - now).total_seconds()

    def call(self, record, command, *, stdin, timeout):
        reply = self.link.call(record, command, stdin=stdin, timeout=timeout)
        self.note_failure(record, reply)
        return reply

    def note_failure(self, record, reply):
        """Keep the latest retried failure, cleared by a success, to name a boot timeout."""
        if not reply.ok and reply.outcome not in RETRIED:
            return
        failure = None if reply.ok else reply.outcome
        if record.last_ssh_failure != failure:
            record.last_ssh_failure = failure
            self.ledger.save(record)

    def failed_call(self, record, step, reply):
        """Unreachable and mismatched hosts wait for the boot timeout. A call that timed out
        with no time left was cut off by its cap, so the deadline names it. Any other
        failure is named by its step."""
        if reply.outcome in RETRIED:
            return Progress()
        if reply.outcome == "timed_out":
            stop, _ = self.time_left(record)
            if stop:
                return Progress(failure=stop)
        return Progress(failure=f"ssh_{reply.outcome}:{step}")


def push_command(name, directory=WORKER_DIR):
    """Write stdin to a root-only file, renamed into place so a retried push replaces it whole."""
    target = shlex.quote(f"{directory}/{name}")
    partial = shlex.quote(f"{directory}/{name}.part")
    folder = shlex.quote(directory)
    return f"umask 077 && mkdir -p {folder} && cat > {partial} && mv {partial} {target}"


def start_command(bundle, deadline, kind, harness, certificate=None, config=None,
                  model_run=None, seeded=False, configuration=None, soul_check=None, *,
                  run_id, seconds):
    """One detached unit, named for the game and ending `seconds` from now, at the run's
    deadline: setup, then only once setup exits 0, the game. The game names its game ID,
    assignment and worker ID, the job's kind, the harness archive's descriptor and, for a
    play job, the certificate's, then a config other than the smoke config, a model run's
    agent and caps, whether a play job is seeded, its chosen deck and stake, and a seeded
    run's study policy with the run's ID, which its attestation names. The seed itself is
    never here. Each invocation appends to its own log."""
    identity = game_identity(run_id)
    game = game_directory(run_id)
    described = ["--game-id", identity["game_id"], "--assignment", str(identity["assignment"]),
                 "--worker-id", identity["worker_id"], "--kind", kind,
                 "--harness-bytes", str(harness.bytes), "--harness-sha256", harness.sha256]
    if certificate is not None:
        described += ["--certificate-bytes", str(certificate.bytes),
                      "--certificate-sha256", certificate.sha256]
    if config is not None:
        described += ["--config", config]
    if model_run is not None:
        described += ["--agent", model_run.agent,
                      "--max-episode-cost-usd", repr(model_run.max_episode_cost_usd),
                      "--max-batch-cost-usd", repr(model_run.max_batch_cost_usd)]
    if seeded:
        described.append("--seeded")
    if configuration is not None:
        described += ["--deck", configuration.deck, "--stake", configuration.stake]
    if soul_check is not None:
        described += ["--soul-check", soul_check, "--run-id", run_id]
    worker = ["/usr/bin/python3", "-I", f"{WORKER_DIR}/worker.py"]
    setup = [*worker, "setup", "--worker-id", identity["worker_id"]]
    play = [*worker, "game", *described,
            "--bundle-name", bundle.name, "--bundle-bytes", str(bundle.bytes),
            "--bundle-sha256", bundle.sha256, "--deadline", deadline.isoformat()]
    script = (f"{shlex.join(setup)} >> {shlex.quote(WORKER_DIR + '/setup.log')} 2>&1"
              f" && exec {shlex.join(play)} >> {shlex.quote(game + '/worker.log')} 2>&1")
    unit = shlex.join([
        "systemd-run", f"--unit=bh-worker-{run_id}", "--collect", "--property=UMask=0077",
        f"--property=RuntimeMaxSec={seconds}", "/bin/sh", "-c", script,
    ])
    return f"umask 077 && mkdir -p {shlex.quote(game)} && {unit}"


def networks_path(ledger_root, run_id):
    return Path(ledger_root) / "networks" / f"{run_id}.json"


def keep_network_shape(ledger_root, run_id, shape):
    """Write the first shape an active read carries, owner-only, and never replace it."""
    path = networks_path(ledger_root, run_id)
    try:
        if shape is not None and not path.exists():
            durable_json(path, shape, private=True)
    except Exception:
        # A diagnostic must never block the install or a teardown.
        pass

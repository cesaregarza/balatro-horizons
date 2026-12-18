"""Install and start the worker on an active Droplet, then read its status file.

The order is fixed: wait for SSH with the pinned host key, push the worker, the stages
both jobs share, the job's own stages and the pins, fetch or push the two archives,
a play run's certificate and a model run's token, open a model run's link to its proxy,
then start the worker detached, so no tick waits on the install. Each later tick reads
the worker's status file. The boot timeout covers all of it, from the create until the
worker reports that the episode, or the battery, has started. Each step starts only while
time is left before the earlier of the boot and run deadlines, read from the clock as it
starts, and may take no more than that time.
"""

import hashlib
import json
import math
import re
import shlex
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from pydantic import ValidationError

from balatro_horizons.results.screen import leaks

from . import games, pool, spaces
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
from .worker.reset import REFUSALS as RESET_REFUSALS

# On the Droplet, root-only and outside any login home. The worker uses the same paths:
# what setup installs and the shared archives here, and each game's own files in its
# directory under GAMES_DIR, named by its game ID.
WORKER_DIR = "/var/lib/bh-worker"
GAMES_DIR = f"{WORKER_DIR}/games"
WORKER_SOURCE = Path(__file__).parent / "worker"
# The worker, its reset, its failure diagnostics, the stages both jobs share and the pins;
# the worker loads the rest and each job's own stages from their files, by their paths.
WORKER_FILES = ("worker.py", "reset.py", "diagnostics.py", "capture.py", "harness_setup.py",
                "pins.toml")
KIND_FILES = {"play": "episode.py", "certify": "certify.py", "check": "check.py"}
# The pool event that records which release's scripts set a worker up. A reused worker keeps
# them, so only that release reuses it.
SETUP_EVENT = "setup"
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


def game_identity(game):
    """What binds a status, and its archive, to the game: its ID, its assignment and its
    worker."""
    return {"game_id": game.game_id, "assignment": game.assignment, "worker_id": game.worker_id}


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


def bound_read(reply, game, status):
    """The read of a status the game may trust: its worker's setup's own, which is news only
    once it failed, or the game's, whose identity and its archive's match the game's."""
    expected = game_identity(game)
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
    start = record.created_at
    if record.pool_id and record.games and len(record.games) > 1:
        start = record.history[-1].at
    return start + timedelta(seconds=settings.boot_timeout_seconds)


def stop_reason(record, settings, now):
    """Why a supervised worker must stop at `now`, whatever it reports: a cancel, the
    worker's deadline, then while it provisions, the boot deadline. Every check uses this."""
    if record.cancel_requested:
        return "cancelled"
    if now >= record.deadline:
        return "worker_deadline"
    if record.state == "provisioning" and now >= boot_deadline(record, settings):
        return boot_timeout_reason(record)
    return None


def game_stop_reason(worker, game, settings, now):
    """Why the worker's game must stop at `now`: a cancel, the game's own limit, then its
    worker's reasons. Until its start the game's limit is its worker's deadline, and a limit
    that falls with its worker's deadline, as when the two hours are the same, names the
    game's: the controller says `deadline` as it always did, and only the reconciler, which
    reads no game, says `worker_deadline`."""
    if not worker.cancel_requested and now >= ends(worker, game):
        return "deadline"
    return stop_reason(worker, settings, now)


def ends(worker, game):
    """When the game must be over: its own limit once started, else its worker's."""
    return game.deadline or worker.deadline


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

    def read_status(self, worker, game, timeout=CALL_SECONDS):
        """The one place a worker's status is parsed. A check game's must fit the closed
        check model and hold its bound seed nowhere, as the receipt is checked, and its data
        the record then keeps as the generic status; a play or certify game's fits the
        generic one. A seeded game's follows the check's rules too: no tails, no observed
        seed and its bound seed nowhere. A status that fits neither, or whose seed can't be
        read to check it, is malformed; one that fits but names another game, assignment or
        worker is mismatched, so a stale one is never read as this game's."""
        reply = self.call(worker, status_command(game.game_id), timeout=timeout)
        if not reply.ok or not reply.stdout.strip():
            return StatusRead(reply)
        if len(reply.stdout) > STATUS_BYTES:
            return StatusRead(reply, malformed=True)
        try:
            if game.kind == "check":
                check = CheckStatus.model_validate_json(reply.stdout)
                if bound_seed(self.ledger_root, game.seed_ref) in check.model_dump_json():
                    return StatusRead(reply, malformed=True)
                status = check.as_worker_status()
            else:
                status = WorkerStatus.model_validate_json(reply.stdout)
                if game.classification == "seeded" and self.seed_shown(game, reply.stdout,
                                                                      status):
                    return StatusRead(reply, malformed=True)
            return bound_read(reply, game, status)
        except (ValidationError, SeedRefUnavailable):
            return StatusRead(reply, malformed=True)

    def seed_shown(self, game, data, status):
        """Whether a seeded game's status breaks the check's rules: a log tail or an observed
        seed, which could hold the seed, or the bound seed itself anywhere in its bytes. A
        seed that can't be read to check counts as shown."""
        if status.evidence or "seed" in status.observed:
            return True
        try:
            seed = seeded_bound_seed(self.settings, self.ledger_root, game.game_id)
        except (OSError, ValueError):
            return True
        return leaks({"wire": data, "status": status.model_dump_json().encode()}, [seed])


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

    def step(self, worker, game):
        # An opening check can retry with its original binding. A lost SSH reply
        # for a game must never dispatch that game a second time.
        if worker.worker_started_at is not None or (
                game.kind != "check" and game.start_sent_at is not None):
            return self.check_worker(worker, game)
        droplet, gone = self.read_droplet(worker, game)
        if gone:
            return Progress(failure="boot_failed")
        if droplet is None or droplet.status != "active":
            return Progress()
        # Before the address check, so a worker that fails it still shows what the provider
        # sent.
        keep_network_shape(self.ledger.root, worker.run_id, droplet.network_shape)
        if droplet.public_ipv4 is None:
            return Progress(failure="no_public_ipv4")
        if worker.address is None:
            worker.address = droplet.public_ipv4
            self.ledger.save(worker)
        return self.start_worker(worker, game)

    def read_droplet(self, worker, game):
        """The Droplet, and whether it is known gone; a failed read is neither. The read may
        take only the time left, and one that runs out of it has failed."""
        droplet_id = min(worker.resource_ids(), default=None)
        if droplet_id is None:
            return None, True
        try:
            droplet = self.provider.get_droplet(
                droplet_id, time_left=lambda: self.time_left(worker, game)[1])
        except Exception:
            return None, False
        return droplet, droplet is None

    def start_worker(self, worker, game):
        """Install the worker and its game's files, then start the game. The caller holds the
        worker's run lock, which a stop takes too: the game's start is recorded, with its
        limit, before its start is sent, so a stop that wins the lock sends none, and once
        it is recorded the game counts as started, sent or not."""
        if game.model_run is not None and (self.models is None
                                           or not self.models.ready(game)):
            # Only the process that recorded a model game holds its key and token.
            return Progress(failure="model_link_unavailable")
        try:
            reused = bool(worker.pool_id and len(worker.games) > 1)
            proof = None
            if reused:
                proof = self.reset(worker, game)
                if proof is None:
                    return Progress(failure="reset_unverified")
            # Send and screen the same binding even if a private file later changes.
            seed, configuration = (self.seeded_pair(game) if game.classification == "seeded"
                                   else (None, game.configuration))
            failure = self.install_files(worker, game, reused, seed)
            if failure is not None:
                return failure
        except SeedRefUnavailable:
            # Raised as the seed's push or the start is built, so none of it was sent and
            # the worker was not started.
            return Progress(failure="seed_ref_unavailable")
        stop, _ = self.time_left(worker, game)
        if stop:
            return Progress(failure=stop)
        if worker.pool_id:
            with self.ledger.lock(30):
                current = pool.read(self.ledger, worker.pool_id)
                if current.state != "running":
                    return Progress(failure="pool_stopped")
                if not reused:
                    current.record(self.ledger, self.clock(), SETUP_EVENT, worker.run_id,
                                   game.game_id, scripts_release())
                games.start(self.ledger, self.settings, worker, game, self.clock())
                current.record(self.ledger, game.start_sent_at, "start", worker.run_id,
                               game.game_id)
        else:
            games.start(self.ledger, self.settings, worker, game, self.clock())
        if game.classification == "seeded":
            try:
                mark_start_sent(self.settings, self.ledger.root, game.game_id)
            except (OSError, ValueError):
                # Unrecorded, a start could be sent and its game later judged unplayed.
                return Progress(failure="start_unrecorded")
        if game.model_run is not None:
            failure = self.models.open(worker, game, private_seed=seed)
            if failure:
                return Progress(failure=failure)
        stop, left = self.time_left(worker, game)
        if stop:
            return Progress(failure=stop)
        reply = self.call(worker, self.start_of(worker, game, configuration, proof), stdin=None,
                          timeout=min(CALL_SECONDS, left))
        if not reply.ok:
            return self.failed_call(worker, game, "start", reply)
        worker.worker_started_at = self.clock()
        self.ledger.save(worker)
        return Progress()

    def install_files(self, worker, game, reused, seed):
        for step, command, stdin, timeout in self.install_calls(game, reused=reused, seed=seed):
            if step in ("push_bundle", "push_harness"):
                reply = self.fetch(worker, game, step)
                if reply is not None:
                    if reply.ok:
                        continue
                    if reply.outcome in RETRIED:
                        return self.failed_call(worker, game, step, reply)
            # A cache miss or timeout spends real boot time. Recheck before the SSH push.
            stop, left = self.time_left(worker, game)
            if stop:
                return Progress(failure=stop)
            reply = self.call(worker, command, stdin=stdin, timeout=min(timeout, left))
            if not reply.ok:
                if reused:
                    return Progress(failure="reuse_push_failed")
                return self.failed_call(worker, game, step, reply)
        return None

    def fetch(self, worker, game, step):
        bundle = self.link.access.bundle
        name, descriptor = ((bundle.name, bundle) if step == "push_bundle"
                            else (HARNESS_NAME, game.harness))
        ticket = spaces.ticket(self.settings.region, name, descriptor)
        if not ticket:
            return None
        stop, left = self.time_left(worker, game)
        if stop:
            return None
        started = self.clock()
        reply = self.call(worker, f"umask 077 && exec /usr/bin/python3 -I {WORKER_DIR}/worker.py fetch",
                          stdin=ticket, timeout=min(CALL_SECONDS, left))
        path = self.ledger.root / "transfers" / worker.run_id / f"{step}.json"
        try:
            durable_json(path, {"spaces": reply.outcome, "bytes": descriptor.bytes,
                                "seconds": (self.clock() - started).total_seconds()}, private=True)
        except OSError:
            pass  # The diagnostic must never block a verified transfer or its fallback.
        return reply

    def reset(self, worker, game):
        """Use the same transient unit name so reset cannot overlap the previous job."""
        stop, left = self.time_left(worker, game)
        if stop:
            return None
        command = shlex.join([
            "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
            f"--unit=bh-worker-{worker.run_id}", "--property=UMask=0077",
            f"--property=RuntimeMaxSec={max(1, math.floor(left))}",
            "/usr/bin/python3", "-I", f"{WORKER_DIR}/worker.py", "reset", game.game_id,
            str(game.assignment), worker.run_id, worker.games[-2]])
        reply = self.call(worker, command, stdin=None, timeout=left)
        lines = reply.stdout.splitlines()
        if not reply.ok or not lines or not re.fullmatch(rb"[0-9a-f]{64}", lines[-1]):
            # A failed reset's files disappear on teardown. Save only a recognized
            # code, never any of the worker log or the next game's private input.
            code = reset_failure(reply, lines)
            with self.ledger.lock(30):
                current = pool.read(self.ledger, worker.pool_id)
                current.record(self.ledger, self.clock(), "reset_failed", worker.run_id,
                               game.game_id, code)
            return None
        proof = lines[-1].decode()
        with self.ledger.lock(30):
            current = pool.read(self.ledger, worker.pool_id)
            if current.state != "running":
                return None
            current.record(self.ledger, self.clock(), "reset", worker.run_id, game.game_id, proof)
        return proof

    def install_calls(self, game, *, reused=False, seed=None):
        """The pinned probe, the worker's files, the bundle, the harness, a play or check
        game's certificate, a check game's seed and a model game's token. The game's own
        files go in its directory."""
        bundle = self.link.access.bundle
        directory = game_directory(game.game_id)
        if not reused:
            yield from self.machine_calls(game, bundle)
        yield from self.game_calls(game, bundle, directory, seed)

    def machine_calls(self, game, bundle):
        yield "probe", "true", None, CALL_SECONDS
        seeded = game.classification == "seeded"
        # A seeded play job deletes what its seed reached with the check job's cleanup.
        kinds = (game.kind, *KIND_NEEDS.get(game.kind, ()), *(("check",) if seeded else ()))
        for name in (*WORKER_FILES, *(KIND_FILES[kind] for kind in kinds)):
            source = (WORKER_SOURCE / name).read_bytes()
            yield "push_worker", push_command(name), source, CALL_SECONDS
        yield "push_bundle", push_command(bundle.name), bundle.path, BUNDLE_SECONDS
        # A batch's games share the archive, named after its first game.
        yield ("push_harness", push_command(HARNESS_NAME),
               harness_path(self.ledger.root, game.batch), BUNDLE_SECONDS)

    def game_calls(self, game, bundle, directory, seed):
        certificate = game.certificate_used
        if certificate is not None:
            yield ("push_certificate", push_command(CERTIFICATE_NAME, directory),
                   generation_file(self.ledger.root, bundle.sha256, certificate.generation,
                                   CERTIFICATE), CALL_SECONDS)
        if game.seed_ref is not None:
            # On stdin, so the seed is in no argument list; the one slot, in the file's shape.
            # The seed bound at admission, on every attempt; never the operator's file.
            seed = bound_seed(self.ledger.root, game.seed_ref)
            yield ("push_seed", push_command(SEED_NAME, directory),
                   json.dumps({"seeds": [seed]}).encode(), CALL_SECONDS)
        elif game.classification == "seeded":
            if seed is None:
                seed, _ = self.seeded_pair(game)
            yield ("push_seed", push_command(SEED_NAME, directory),
                   json.dumps({"seeds": [seed]}).encode(), CALL_SECONDS)
        if game.model_run is not None:
            # On stdin, so the token is in no argument list.
            yield ("push_token", push_command(TOKEN_NAME, directory),
                   self.models.token(game.game_id).encode(), CALL_SECONDS)

    def seeded_pair(self, game):
        try:
            return seeded_start(self.settings, self.ledger.root, game.game_id)
        except (OSError, ValueError):
            raise SeedRefUnavailable from None

    def start_of(self, worker, game, configuration, proof=None):
        """The detached start, built just before it is sent: the game ends by its own limit,
        and the unit by its worker's deadline. Never 0, which several systemd timeouts read
        as no limit: under a second left still ends in one."""
        seeded = game.classification == "seeded"
        seconds = max(1, math.floor((worker.deadline - self.clock()).total_seconds()))
        return start_command(self.link.access.bundle, game.deadline, game.kind, game.harness,
                             game.certificate_used, game.config, game.model_run, seeded,
                             configuration, game.soul_check, game=game, seconds=seconds,
                             reset_sha256=proof,
                             memory=(self.settings.game_memory_reserve_mib,
                                     self.settings.host_memory_floor_mib))

    def check_worker(self, worker, game):
        stop, left = self.time_left(worker, game)
        if stop:
            return Progress(failure=stop)
        read = self.link.read_status(worker, game, timeout=min(CALL_SECONDS, left))
        self.note_failure(worker, read.reply)
        if not read.reply.ok:
            return self.failed_call(worker, game, "status", read.reply)
        if read.malformed:
            return Progress(failure="worker_status_malformed")
        if read.mismatched:
            return Progress(failure="worker_status_mismatch")
        status = read.status
        if status is None:
            return Progress()
        if status.state == "failed":
            return Progress(failure=worker_failure(game, status), status=status)
        if status.state == "finished" or (status.stage, status.state) in STARTED:
            return Progress(playing=True, status=status)
        return Progress()

    def time_left(self, worker, game):
        """Read the clock: why the boot must stop now, if it must, and the seconds left
        before the earlier of the boot deadline and the game's end. Earlier calls' time is
        spent."""
        now = self.clock()
        end = min(boot_deadline(worker, self.settings), ends(worker, game))
        return game_stop_reason(worker, game, self.settings, now), (end - now).total_seconds()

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

    def failed_call(self, worker, game, step, reply):
        """Unreachable and mismatched hosts wait for the boot timeout. A call that timed out
        with no time left was cut off by its cap, so the deadline names it. Any other
        failure is named by its step."""
        if reply.outcome in RETRIED:
            return Progress()
        if reply.outcome == "timed_out":
            stop, _ = self.time_left(worker, game)
            if stop:
                return Progress(failure=stop)
        return Progress(failure=f"ssh_{reply.outcome}:{step}")


def reset_failure(reply, lines):
    if reply.ok:
        return "RESET_INVALID_PROOF"
    if reply.outcome in ("host_key_mismatch", "unreachable", "timed_out"):
        return "RESET_SSH_" + reply.outcome.upper()
    if lines:
        for code in RESET_REFUSALS.values():
            if lines[-1] == code.encode():
                return code
    return "RESET_UNVERIFIED"


def scripts_release(source=WORKER_SOURCE):
    """This release's worker scripts, as one digest over every file the install pushes."""
    names = sorted({*WORKER_FILES, *KIND_FILES.values()})
    listing = "".join(f"{name} {hashlib.sha256((source / name).read_bytes()).hexdigest()}\n"
                      for name in names)
    return hashlib.sha256(listing.encode()).hexdigest()


def push_command(name, directory=WORKER_DIR):
    """Write stdin to a root-only file, renamed into place so a retried push replaces it whole."""
    target = shlex.quote(f"{directory}/{name}")
    partial = shlex.quote(f"{directory}/{name}.part")
    folder = shlex.quote(directory)
    return f"umask 077 && mkdir -p {folder} && cat > {partial} && mv {partial} {target}"


def start_command(bundle, deadline, kind, harness, certificate=None, config=None,
                  model_run=None, seeded=False, configuration=None, soul_check=None, *,
                  game, seconds, memory, reset_sha256=None):
    """One detached unit, named for the worker and ending `seconds` from now, at its
    worker's deadline: setup, then only once setup exits 0, the game, which ends by its own
    `deadline`. The game names its game ID, assignment and worker ID, the job's kind, the
    harness archive's descriptor and, for a play job, the certificate's, then a config other
    than the smoke config, a model game's agent and caps, whether a play job is seeded, its
    chosen deck and stake, and a seeded game's study policy with the game's ID, which its
    attestation names, and the game's memory reserve and host floor in MiB, which the worker
    sets the game's cap from. The seed itself is never here. Each invocation appends to its
    own log."""
    identity = game_identity(game)
    directory = game_directory(game.game_id)
    described = ["--game-id", identity["game_id"], "--assignment", str(identity["assignment"]),
                 "--worker-id", identity["worker_id"], "--kind", kind,
                 "--harness-bytes", str(harness.bytes), "--harness-sha256", harness.sha256]
    if reset_sha256:
        described += ["--reset-sha256", reset_sha256]
    if certificate is not None:
        described += ["--certificate-bytes", str(certificate.bytes),
                      "--certificate-sha256", certificate.sha256]
    if config is not None:
        described += ["--config", config]
    if model_run is not None:
        described += ["--agent", model_run.agent,
                      "--max-episode-cost-usd", repr(model_run.max_episode_cost_usd),
                      "--max-batch-cost-usd", repr(model_run.max_batch_cost_usd)]
        if model_run.provider != "openai":
            described += ["--model-provider", model_run.provider]
        if model_run.reasoning_effort:
            described += ["--reasoning-effort", model_run.reasoning_effort]
    if seeded:
        described.append("--seeded")
    if configuration is not None:
        described += ["--deck", configuration.deck, "--stake", configuration.stake]
    if soul_check is not None:
        described += ["--soul-check", soul_check, "--run-id", game.game_id]
    reserve_mib, host_floor_mib = memory
    described += ["--game-memory-reserve-mib", str(reserve_mib),
                  "--host-memory-floor-mib", str(host_floor_mib)]
    worker = ["/usr/bin/python3", "-I", f"{WORKER_DIR}/worker.py"]
    setup = [*worker, "setup", "--worker-id", identity["worker_id"]]
    play = [*worker, "game", *described,
            "--bundle-name", bundle.name, "--bundle-bytes", str(bundle.bytes),
            "--bundle-sha256", bundle.sha256, "--deadline", deadline.isoformat()]
    script = (f"{shlex.join(setup)} >> {shlex.quote(WORKER_DIR + '/setup.log')} 2>&1"
              f" && exec {shlex.join(play)} >> {shlex.quote(directory + '/worker.log')} 2>&1")
    if reset_sha256:
        script = f"exec {shlex.join(play)} >> {shlex.quote(directory + '/worker.log')} 2>&1"
    unit = shlex.join([
        "systemd-run", f"--unit=bh-worker-{game.worker_id}", "--collect",
        "--property=UMask=0077", f"--property=RuntimeMaxSec={seconds}", "/bin/sh", "-c", script,
    ])
    return f"umask 077 && mkdir -p {shlex.quote(directory)} && {unit}"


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

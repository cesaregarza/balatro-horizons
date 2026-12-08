"""The run lifecycle: persist, create, supervise, always tear down, then import.

Every operation reads the ledger from disk under a lock before it writes: a run's step
under that run's lock, any other operation under the ledger lock. The ledger is the only
state, so a reconciler can interleave with the steps without racing. Each run's step runs
on a thread of its own, so one run's slow step holds up no other run. A play run's import
is local work, so it runs once the run is torn down, outside both locks.
"""

import re
import tarfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import ExitStack
from datetime import timedelta

import yaml

from balatro_horizons.harness.opening_check import OUTCOMES, require_gold
from balatro_horizons.harness.terminals import GAME_TERMINAL_OUTCOMES

from .certificates import CertificateRefused, selected_certificate, store_certificate
from .channel import SshChannel
from .creation import CreateResolver, definite_rejection, never_acted
from .digitalocean import REQUEST_SECONDS
from .gate import launch_refusals
from .harness import Checkout, HarnessRefused, harness_path
from .hostkey import (
    KEYGEN_SECONDS,
    HostKeyError,
    generate_host_key,
    known_hosts_path,
    pin_host_key,
    user_data,
)
from .install import CALL_SECONDS, Install, WorkerLink, boot_deadline, stop_reason
from .ledger import RUN_ID_PATTERN, LedgerBusy, ModelRun, RunRecord
from .model_run import (
    DEFAULT_CONFIG,
    ChoiceRefused,
    EpisodeChoice,
    choice_refusal,
    episode_config,
    episode_model,
    final_spend,
    packed_config,
)
from .played import judge_attempt
from .preflight import preflight_refusals
from .provider import DropletSpec
from .reconcile import reconcile_inventory
from .results import copy_evidence, copy_receipt, evidence_path
from .seed_checks import MISSING, make_ref, store_receipt
from .seeded import arithmetic_refusals, bind, is_seeded, private_root, seeded_refusals
from .settings import droplet_name, run_tag, utc_now
from .stores import import_store
from .teardown import Teardown

SUPERVISED_STATES = ("provisioning", "running")
# A finished play run's reason from its teardown until its import ends.
IMPORT_PENDING = "import_pending"
# The reconciler holds the ledger lock while it verifies cleanup, up to the cleanup
# bound for each run it tears down, so the controller waits rather than failing.
LOCK_WAIT_SECONDS = 1800


def require_run_id(run_id):
    if not re.fullmatch(RUN_ID_PATTERN, run_id):
        raise ValueError("INVALID_RUN_ID")
    return run_id


def grew(count, seen):
    return count is not None and count > seen


def refused(run_id, reasons, record=None):
    """Nothing is created for the run, so this refuses like the preflight. An ID recorded
    already shows its record's state."""
    state = {} if record is None else {"state": record.state}
    return {"outcome": "refused", "run_id": run_id, "reasons": reasons} | state


def created(outcome, record):
    """A recorded run's result: its outcome and state, and its batch if it has one."""
    batch = {} if record.batch_id is None else {"batch_id": record.batch_id}
    return {"outcome": outcome, "run_id": record.run_id, "state": record.state} | batch


def seal_spend(ledger, runs, models=None):
    """Seal the spend of each model run in `runs` that is in no supervised state, has a spend
    file, and has no link in this process (`models`): when the file isn't final, or the
    record doesn't hold its final totals, finalize the file from disk and keep its totals on
    the record. A second pass changes nothing, and nothing goes upstream. The caller holds
    the ledger lock and the controller lock, which proves no other launch's process is
    alive, so no proxy can be writing the file. Never raises: a run whose file can't be read
    or written is left as it is and listed as unsealed."""
    sealed, unsealed = [], []
    for record in runs:
        if (record.model_run is None or record.state in SUPERVISED_STATES
                or (models is not None and models.holds(record.run_id))):
            continue
        try:
            spend = final_spend(ledger.root, record)
            if spend is not None and spend != record.model_spend:
                record.model_spend = spend
                ledger.save(record)
                sealed.append(record.run_id)
        except Exception:
            unsealed.append(record.run_id)
    return {"sealed": sealed, "unsealed": unsealed}


def finished_reason(record):
    """How a run whose worker finished ends. It succeeds only with what it brought home in
    place: a certify run's checked certificate stored, or, once its import has ended, a play
    run's store imported with an episode that reached a game terminal. Otherwise the reason
    names what is missing, and the record's fields name why. A check run succeeds with a
    receipt stored, which is its outcome."""
    if record.kind == "check":
        return "succeeded" if record.receipt in OUTCOMES else "receipt_not_stored"
    if record.kind == "certify":
        if record.certificate == "stored":
            return "succeeded"
        # Selected, but a power loss may undo the selection: not a success.
        return ("certificate_selection_uncertain" if record.certificate == "selection_uncertain"
                else "certificate_not_stored")
    if record.store_import != "imported":
        return "store_not_imported"
    if record.episode_summary.outcome not in GAME_TERMINAL_OUTCOMES:
        return "episode_incomplete"
    return "succeeded"


def check_config(archive, name):
    """Refuse a check's config unless it names its deck and Gold stake explicitly, by the
    rule `bh check-opening` applies on the worker, before anything is recorded."""
    try:
        require_gold(yaml.safe_load(packed_config(archive, name)))
    except ValueError as refusal:
        raise ChoiceRefused(str(refusal)) from None


class Controller:
    """Launching and booting need the access settings and an SSH transport; teardown never
    does. A launch also packs `checkout`, this checkout unless a test gives one. Only the
    launch's controller has `models`, the model runs' links, which its teardowns stop."""

    def __init__(self, ledger, provider, settings, *, access=None, transport=None,
                 channel=None, checkout=None, models=None, clock=utc_now, sleep=time.sleep):
        self.ledger = ledger
        self.checkout = checkout or Checkout()
        self.provider = provider
        self.settings = settings
        self.access = access
        self.transport = transport
        self.models = models
        self.clock = clock
        self.sleep = sleep
        self.teardown = Teardown(ledger, provider, settings, clock, sleep)
        self.teardown.before = self.close_link
        self.resolver = CreateResolver(ledger, provider, settings, self.teardown, clock)
        self.link = WorkerLink(transport, access, ledger.root)
        self.install = Install(ledger, provider, self.link, settings, clock, models)
        self.channel = channel or SshChannel(ledger, self.link)
        # Each run's step in flight, one a run at most, and the error each failed run's
        # step was contained with: that run gets no further steps.
        self.steps = {}
        self.failures = {}

    def launch(self, run_id, kind="play", choice=None):
        return self.launch_batch([run_id], kind, choice)[0]

    def launch_batch(self, run_ids, kind="play", choice=None, report=None):
        """Launch the runs in `run_ids`, all with the same kind and choice. The batch is
        admitted as a whole before anything is recorded, then each run is created in turn.
        One result a run, in order, each given to `report` as soon as it is known. Any
        error that escapes tears every supervised run down, as on the shared loop, so no
        run created here is left unsupervised, and is then raised."""
        for run_id in run_ids:
            require_run_id(run_id)
        choice = choice or EpisodeChoice()
        reasons, seeds = self.front_refusals(run_ids, kind, choice)
        if reasons:
            results = [refused(run_id, reasons) for run_id in run_ids]
            for result in results if report is not None else ():
                report(result)
            return results
        results = []
        try:
            with self.ledger.lock(LOCK_WAIT_SECONDS):
                for result in self.batch_results(run_ids, kind, choice, seeds):
                    results.append(result)
                    if report is not None:
                        report(result)
        except BaseException:
            # Once the ledger lock is let go, so the teardowns hold up no other writer.
            self.abandon()
            raise
        return results

    def front_refusals(self, run_ids, kind, choice):
        """The refusals that need no record read, ledger lock, pack, create or call, all
        before any of those: the batch's IDs and kind, its choice, its count and worst case,
        then a seeded batch's root and seeds, read once here and returned."""
        if len(set(run_ids)) < len(run_ids):
            return ["RUN_ID_REPEATED"], None
        if kind in ("certify", "check") and len(run_ids) > 1:
            return [f"{kind.upper()}_TAKES_ONE_RUN"], None
        reason = self.choice_refusal(run_ids, kind, choice)
        if reason:
            return [reason], None
        reasons = arithmetic_refusals(self.settings, kind, choice, len(run_ids))
        if reasons or not is_seeded(kind, choice):
            return reasons, None
        return seeded_refusals(self.settings, self.ledger.root, choice, len(run_ids))

    def batch_results(self, run_ids, kind, choice, seeds=None):
        """Each run's result, in order. A batch whose runs are all recorded already reports
        each as a duplicate. The harness is packed once, so every run carries the same
        commit and certificate. The creates stop at the first run not launched, and every
        run after it is refused, with that run's codes or its failed create's. So a batch's
        first run is recorded before any other, and as its ID is then taken, no later launch
        packs over the archive the batch shares. Nothing is retried."""
        existing = [self.ledger.get(run_id) for run_id in run_ids]
        if all(existing) and len(set(run_ids)) == len(run_ids):
            for record in existing:
                yield {"outcome": "duplicate", "run_id": record.run_id, "state": record.state}
            return
        reasons, shared = self.batch_refusals(run_ids, existing), None
        if not reasons:
            reason, shared = self.pack(run_ids[0], kind, choice)
            reasons = [reason] if reason else []
        batch_id = run_ids[0] if len(run_ids) > 1 else None
        launched = []
        for slot, (run_id, record) in enumerate(zip(run_ids, existing, strict=True)):
            seed = None if seeds is None else (slot, seeds[slot])
            result = (refused(run_id, reasons, record) if reasons
                      else self.create(run_id, kind, choice, shared, batch_id, launched, seed))
            if result["outcome"] == "launched":
                launched.append(run_id)
            elif not reasons:
                reasons = result.get("reasons") or [result["outcome"].upper()]
            yield result

    def batch_refusals(self, run_ids, existing):
        """Why the batch can't launch as a whole, once its front checks passed: a recorded
        run ID, a run still under supervision, or the admission checks for all its runs."""
        if any(existing):
            return ["RUN_ID_EXISTS"]
        # A run still supervised, such as a running run the launch's recovery kept, gets no
        # step until the creates end, and their checks count only the batch's own runs, so
        # the batch is refused before anything is read or created.
        if any(record.state in SUPERVISED_STATES for record in self.ledger.runs()):
            return ["RECOVERED_RUN_LIVE"]
        return self.admission_refusals(len(run_ids))

    def choice_refusal(self, run_ids, kind, choice):
        """The episode choice's own checks for a batch of these runs, then each model run's
        key and socket path."""
        reason = choice_refusal(choice, kind, len(run_ids))
        if reason or not choice.model:
            return reason
        if self.models is None:
            return "MODEL_KEY_MISSING"
        return next(filter(None, map(self.models.check, run_ids)), None)

    def admission_refusals(self, size=1):
        # Admit nothing until what we already own is accounted for.
        reconcile_inventory(self.ledger, self.provider, self.settings, self.teardown,
                            self.clock)
        # The read must follow the sweep, so the gate decides on what the sweep recorded. Its
        # time is taken before the read, so the read's own duration cannot tip the budget.
        now = self.clock()
        # The preflight only reads, and runs before the run is recorded, so its refusal
        # leaves no record. It runs only once the gate admits the launch.
        # The checkout must be clean, so the harness's commit names what runs.
        return (launch_refusals(self.ledger.read(), self.settings, now, size)
                or preflight_refusals(self.provider, self.settings, self.access)
                + self.checkout.refusals())

    def pack(self, run_id, kind, choice):
        """Pack the harness once for the batch, named after its first run; for a play batch,
        load the episode's config from it, check a model run's model, and read the selected
        certificate for the config's deck and stake. The code that refuses the batch, or
        what every run shares: the harness, the certificate and the model."""
        packed = harness_path(self.ledger.root, run_id)
        try:
            harness = self.checkout.pack(packed)
        except HarnessRefused as refusal:
            return str(refusal), None
        except (OSError, tarfile.TarError):
            return "HARNESS_UNAVAILABLE", None
        certificate = model = None
        if kind in ("play", "check"):
            try:
                config = episode_config(packed, choice.config)
                if kind == "check":
                    check_config(packed, choice.config)
                model = episode_model(config, choice)
                certificate = selected_certificate(
                    self.ledger.root, self.access.bundle.sha256, harness,
                    (config.environment.deck, config.environment.stake))
            except (ChoiceRefused, CertificateRefused) as refusal:
                # No run is recorded yet; once one is, its install pushes this archive.
                packed.unlink(missing_ok=True)
                return str(refusal), None
        return None, (harness, certificate, model)

    def create(self, run_id, kind, choice, shared, batch_id=None, earlier=(), seed=None):
        """Pin a fresh host key, persist the run, and create its Droplet. `earlier` names the
        runs this batch created before it, which get no step until the creates end. Only the
        key and the create are bounded: before the key, both their time limits and a poll
        must fit before those runs' next deadline. The local work between them, the pin, a
        model run's token and the run's record, is not, so a write that stalls can carry
        those runs past a deadline before their first step, which then ends them as it ends
        any run past one. Right before the send, the create's limit and a poll must still
        fit, so this create is never sent late. A create known to have made nothing ends its
        run at once. A seeded run's `seed`, its slot and value, is bound before its record is
        written, so no seeded record lacks its binding."""
        harness, certificate, model = shared
        if earlier and self.too_near(earlier, KEYGEN_SECONDS + REQUEST_SECONDS):
            return refused(run_id, ["DEADLINE_TOO_NEAR"])
        try:
            host_key = generate_host_key(self.transport)
            pin_host_key(known_hosts_path(self.ledger.root, run_id), host_key)
        except (HostKeyError, OSError):
            return refused(run_id, ["HOST_KEY_UNAVAILABLE"])
        model_run = None
        if model is not None:
            self.models.prepare(run_id, *model)
            model_run = ModelRun(agent=choice.agent, model=model[0].model,
                                 max_episode_cost_usd=choice.max_episode_cost_usd,
                                 max_batch_cost_usd=choice.max_batch_cost_usd)
        # A check always names its config, as its worker needs it.
        config_path = (None if choice.config == DEFAULT_CONFIG and kind != "check"
                       else choice.config)
        try:
            seed_ref = make_ref(self.ledger.root, choice) if kind == "check" else None
            if seed is not None:
                bind(private_root(self.settings, self.ledger.root), run_id, *seed)
        except ValueError as refusal:
            return refused(run_id, [str(refusal)])
        except OSError:
            return refused(run_id, ["SEEDED_ROOT_UNSAFE"])
        record = self.persist_new(run_id, kind, harness, certificate, config_path, model_run,
                                  batch_id, seed_ref, seed is not None)
        if earlier and self.too_near(earlier, REQUEST_SECONDS):
            return self.close_unsent(record, "DEADLINE_TOO_NEAR")
        try:
            droplet = self.send_create(self.spec(run_id, host_key), earlier)
        except Exception as error:
            if never_acted(error):
                return self.close_unsent(record, "NO_TIME_LEFT")
            return self.create_failed(record, error, deferred=bool(earlier))
        record.remember(droplet.id)
        self.ledger.save(record)
        return created("launched", record)

    def send_create(self, spec, earlier):
        """Send the create. When runs were created before it, its whole call, retries and
        waits included, must fit in one request's time from its start, so those runs wait
        no longer for their first step; one cut off raises NoTimeLeft, its outcome unknown
        unless no attempt may have acted."""
        if not earlier:
            return self.provider.create_droplet(spec)
        ends = self.clock() + timedelta(seconds=REQUEST_SECONDS)
        return self.provider.create_droplet(
            spec, time_left=lambda: (ends - self.clock()).total_seconds())

    def too_near(self, run_ids, seconds):
        """Whether `seconds` more and a poll could carry one of these runs past its boot or
        run deadline before its first step."""
        ends = min(min(boot_deadline(record, self.settings), record.deadline)
                   for record in map(self.ledger.get, run_ids))
        margin = timedelta(seconds=seconds + self.settings.poll_seconds)
        return self.clock() + margin >= ends

    def close_unsent(self, record, code):
        """End a run whose create made nothing: it was never sent, or the API answered each
        attempt 429. There is nothing to look for or delete, so the run settles at once at
        no cost, with its model run's key and token let go, and is refused with `code`."""
        self.close_link(record)
        now = self.clock()
        record.teardown_reason = "create_not_sent"
        record.teardown_started_at = record.verified_at = now
        record.settled_usd = 0.0
        record.move("torn_down", now, record.teardown_reason)
        self.ledger.save(record)
        judge_attempt(self.ledger.root, self.settings, record)
        return created("refused", record) | {"reasons": [code]}

    def create_failed(self, record, error, deferred=False):
        """Tear down a create the API rejected, or hold one that may have succeeded. When
        `deferred`, only the first step is taken here, durably, and the run's own step takes
        the rest, as for any teardown it resumes."""
        rejected = definite_rejection(error)
        if rejected:
            record.create_rejected = True
        if deferred:
            # Runs created before it get no step until the creates end, so its step resolves it.
            if rejected:
                self.teardown.begin(record, "create_failed")
            else:
                self.resolver.hold(record, "create_failed", resolve=False)
        elif rejected:
            record = self.resolver.tear_down(record, "create_failed")
        else:
            # The create may have succeeded; only positive evidence may release it.
            record = self.resolver.hold(record, "create_failed")
        outcome = "create_unresolved" if record.state == "create_unresolved" else "create_failed"
        return created(outcome, record)

    def persist_new(self, run_id, kind="play", harness=None, certificate=None, config=None,
                    model_run=None, batch_id=None, seed_ref=None, seeded=False):
        """Write the run, its kind, batch, classification and absolute deadline, its
        harness, a play or check run's certificate and config, a check run's seed reference,
        and a model run's agent, model and caps, before the create."""
        now = self.clock()
        record = RunRecord(
            run_id=run_id, kind=kind, batch_id=batch_id, harness=harness,
            certificate_used=certificate, config=config, model_run=model_run,
            seed_ref=seed_ref, classification="seeded" if seeded else "ordinary",
            state="provisioning", created_at=now,
            deadline=now + timedelta(hours=self.settings.max_run_hours),
            reserved_usd=self.settings.worst_case_usd, create_attempted_at=now,
        )
        record.move("provisioning", now)
        self.ledger.save(record)
        return record

    def spec(self, run_id, host_key):
        return DropletSpec(
            name=droplet_name(run_id), region=self.settings.region, size=self.settings.size,
            image=self.settings.image, tags=(self.settings.owner_tag, run_tag(run_id)),
            ssh_key=self.access.ssh_key_fingerprint, user_data=user_data(host_key),
        )

    def tick(self):
        """Start a step for each live run with none in flight, and for each run whose link
        this process still holds, then wait up to one poll for the steps just started. A
        step still going then runs on beside the loop, and the run gets no other step
        until it ends. Seal the spend of each model run that left supervision. True while
        any run still needs supervision or has a step in flight."""
        started = []
        for record in self.ledger.runs():
            if (record.run_id not in self.steps and record.run_id not in self.failures
                    and (record.live or (self.models is not None
                                         and self.models.holds(record.run_id)))):
                # Tracked before the next start is tried, so if that one fails, the
                # shared stop still waits on this step.
                self.steps[record.run_id] = self.start(self.step, record.run_id)
                started.append(self.steps[record.run_id])
        wait(started, timeout=self.settings.poll_seconds)
        self.collect()
        runs = self.seal_idle()
        return bool(self.steps) or any(record.state in SUPERVISED_STATES for record in runs)

    def start(self, work, run_id):
        """`work` for the run, its step or its teardown, on a thread of its own; its outcome
        lands in the future returned. A thread that can't be started raises here, and
        nothing tracks its future."""
        future = Future()

        def run():
            try:
                future.set_result(work(run_id))
            except BaseException as error:
                future.set_exception(error)

        # Not a daemon, so a teardown under way finishes before the process exits.
        threading.Thread(target=run, name=f"{work.__name__}-{run_id}").start()
        return future

    def step(self, run_id):
        """Evaluate the run under its run lock alone, then stop the link of a run that left
        supervision, such as by a cancel from another process. An error tears this run
        down alone, stops its link, and is returned. Anything else escapes to the shared
        loop."""
        with ExitStack() as held:
            if not self.ledger.claim(held, run_id):
                # Another writer, such as a cancel, has the run; the next tick tries again.
                return None
            record = self.ledger.get(run_id)
            if record.live:
                try:
                    self.evaluate(record)
                except Exception as error:
                    record = self.ledger.get(run_id)
                    if record.state in SUPERVISED_STATES:
                        # If this teardown fails too, its error escapes to the shared loop,
                        # whose teardown of every supervised run is the last resort.
                        self.resolver.tear_down(record, "controller_error")
                    # The run gets no further steps, so its link stops now, whatever the
                    # teardown left; an error stopping it escapes to the shared loop.
                    self.close_link(self.ledger.get(run_id), held_only=True)
                    return error
                record = self.ledger.get(run_id)
            if record.state not in SUPERVISED_STATES:
                self.close_link(record, held_only=True)
        return None

    def collect(self):
        """Take in each step that ended: a returned error is its run's failure, and one
        that escaped the step is raised here, on the shared loop."""
        for run_id, future in list(self.steps.items()):
            if future.done():
                del self.steps[run_id]
                error = future.result()
                if error is not None:
                    self.failures[run_id] = error

    def seal_idle(self):
        """Seal the spend of each model run that left supervision and has no step in flight,
        and return the runs as read. The ledger lock is taken only when there is such a run,
        and never waited for: a cancel or a reconcile holding it across a teardown must not
        stall the loop, and the next tick tries again."""
        runs = self.ledger.runs()
        idle = [record.run_id for record in runs if record.model_run is not None
                and record.state not in SUPERVISED_STATES and record.run_id not in self.steps]
        if idle:
            with ExitStack() as held:
                try:
                    held.enter_context(self.ledger.lock())
                except LedgerBusy:
                    return runs
                seal_spend(self.ledger, [self.ledger.get(run_id) for run_id in idle],
                           self.models)
        return runs

    def evaluate(self, record):
        if record.state in ("create_unresolved", "tearing_down", "cleanup_unverified"):
            return self.resolver.tear_down(record, record.teardown_reason)
        self.note_link(record)
        if record.state == "provisioning":
            return self.check_boot(record)
        reason = self.teardown_reason(record)
        return self.resolver.tear_down(record, reason) if reason else record

    def teardown_reason(self, record):
        """Why a running run ends in this tick, if it does. Only a higher committed-move or
        heartbeat count, read by this controller, restarts the heartbeat grace."""
        now = self.clock()
        reason = stop_reason(record, self.settings, now)
        if reason:
            return reason
        left = (record.deadline - now).total_seconds()
        report = self.channel.report(record.run_id, timeout=min(CALL_SECONDS, left))
        if report.status is not None:
            # Saved with this tick's teardown or progress, as evidence even when a stop
            # reason wins; a read that brings neither changes nothing worth keeping.
            record.worker_status = report.status
        # The read took time, so its report counts only if no stop reason holds once it has
        # returned, and the heartbeat grace is judged at that time too.
        read_at = self.clock()
        reason = stop_reason(record, self.settings, read_at)
        if reason:
            return reason
        if report.failure:
            self.copy_home(record, report.status)
            return report.failure
        if report.finished:
            # The teardown follows the copy and a certify run's store. A copied play run's
            # import follows the teardown, and its result then replaces this reason.
            self.copy_home(record, report.status)
            # A copy that succeeds only once the deadline has passed keeps what it brought
            # home, and the deadline names the run. One the deadline cut off is named in
            # the copy's outcome, and the run by what is missing.
            reason = stop_reason(record, self.settings, self.clock())
            if reason and record.results_copy == "copied":
                return reason
            return IMPORT_PENDING if record.import_pending else finished_reason(record)
        if grew(report.actions, record.actions_seen) or grew(report.beats, record.beats_seen):
            record.actions_seen = max(report.actions or 0, record.actions_seen)
            record.beats_seen = max(report.beats or 0, record.beats_seen)
            record.grace_from = read_at
            self.ledger.save(record)
        if read_at - record.grace_from > timedelta(seconds=self.settings.heartbeat_grace_seconds):
            return "heartbeat_lost"
        return None

    def note_link(self, record):
        """Once a model run's worker has started, a tunnel the launch's process finds gone
        is noted once. The run goes on to its own end: its next model request fails. A
        process without the links, such as a cancel's, can't see the tunnel."""
        if (self.models is not None and record.model_run is not None
                and record.model_link is None and record.worker_started_at is not None
                and self.models.lost(record)):
            record.model_link = "lost"
            self.ledger.save(record)

    def close_link(self, record, held_only=False):
        """Stop a model run's proxy, then its tunnel, and keep its final spend on the
        record. With `held_only`, only a link this process holds is stopped."""
        if self.models is None or record.model_run is None:
            return
        if held_only and not self.models.holds(record.run_id):
            return
        before = record.model_spend
        self.models.close(record)
        if record.model_spend != before:
            self.ledger.save(record)

    def check_boot(self, record):
        """A run provisions from the create until its worker reports that the episode, or
        the battery, has started."""
        reason = stop_reason(record, self.settings, self.clock())
        if reason:
            return self.resolver.tear_down(record, reason)
        progress = self.install.step(record)
        if progress.status is not None:
            record.worker_status = progress.status
        if progress.failure:
            self.copy_home(record, progress.status)
            return self.resolver.tear_down(record, progress.failure)
        # The step took time, so a stop reason that holds once it has returned comes first:
        # the start is then too late, and no news is not waited on.
        returned_at = self.clock()
        reason = stop_reason(record, self.settings, returned_at)
        if reason:
            return self.resolver.tear_down(record, reason)
        if progress.playing:
            record.actions_seen = progress.status.actions
            record.beats_seen = progress.status.beats
            record.grace_from = returned_at
            record.move("running", returned_at)
            self.ledger.save(record)
        return record

    def copy_home(self, record, status):
        """Before the teardown, a run brings its archive home once the worker packed it: a
        certify run's evidence, once its battery began, or a play run's episode, once it
        began. A passed battery's certificate is then stored. A copied episode is imported
        after the teardown, whether the worker finished or failed, once it matches the size
        and SHA256 the copy checked, which the record keeps in the worker's status. A check
        run has no archive: it brings home its receipt alone, whose outcome the record keeps."""
        if status is not None and record.kind == "check":
            return self.bring_receipt(record, status)
        if status is None or status.evidence_archive is None:
            return
        record.results_copy = copy_evidence(self.link, record, status.evidence_archive,
                                            self.ledger.root, self.clock)
        if record.results_copy != "copied" or record.kind == "play":
            return
        archive = evidence_path(self.ledger.root, record.run_id)
        if status.state == "finished":
            record.certificate = store_certificate(archive, record,
                                                   self.link.access.bundle.sha256,
                                                   self.ledger.root)

    def bring_receipt(self, record, status):
        """Copy the check's receipt when the worker's status says it wrote one, and keep its
        outcome: the receipt's own, or that it was refused or never came."""
        data = None
        if status.receipt is not None:
            data = copy_receipt(self.link, record, self.clock)
        record.receipt = MISSING if data is None else store_receipt(self.ledger.root, record,
                                                                    data)

    def cancel(self, run_id, *, now=False):
        """Record the request; with now=True also tear down in this call. A step in flight
        would save over the request, so cancel first waits for the run lock, then takes the
        ledger lock: waiting on a step while holding the ledger lock would hold up every
        other writer for as long as the step waits on the network."""
        require_run_id(run_id)
        if self.ledger.get(run_id) is None:
            # Before the run lock, so a run that doesn't exist gets no lock file.
            raise ValueError("UNKNOWN_RUN")
        with (self.ledger.run_lock(run_id, LOCK_WAIT_SECONDS),
              self.ledger.lock(LOCK_WAIT_SECONDS)):
            record = self.ledger.get(run_id)
            if record.live and not record.cancel_requested:
                record.cancel_requested = True
                self.ledger.save(record)
            if record.live and now:
                record = self.evaluate(record)
            return {"run_id": run_id, "state": record.state, "cancel_requested": True}

    def recover(self):
        """Re-evaluate every live run after a controller restart, seal the spend of every
        model run that left supervision, then import what is pending."""
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            for record in self.ledger.runs():
                if not record.live:
                    continue
                if record.state == "provisioning":
                    self.abandon_provisioning(record)
                    continue
                if record.state == "running":
                    record.grace_from = self.clock()
                    self.ledger.save(record)
                self.evaluate(record)
            reconcile_inventory(self.ledger, self.provider, self.settings, self.teardown,
                                self.clock)
            seal_spend(self.ledger, self.ledger.runs(), self.models)
        self.import_stores()

    def abandon_provisioning(self, record):
        """Never adopt a half-made worker: its boot was not observed."""
        return self.resolver.tear_down(record, "restart_while_provisioning")

    def supervise(self):
        """Tick until no run needs supervision and no step is in flight, then import what
        is pending, then raise the first error a run's step was contained with. Any other
        error tears every supervised run down first. Before the imports, or on the way out
        after an error, every model run's link this process still holds stops."""
        self.failures = {}
        try:
            while self.tick():
                self.sleep(self.settings.poll_seconds)
        except BaseException:
            self.abandon()
            raise
        finally:
            if self.models is not None:
                self.models.close_all()
        self.import_stores()
        if self.failures:
            raise next(iter(self.failures.values()))

    def abandon(self):
        """Fence every model run's link at once and for good, then start each supervised
        run's teardown on a thread of its own, so none waits on another: a run with no step
        in flight at once, and one whose step is in flight once that step returns, since a
        step can't be cut off part way. A run whose thread can't be started, as when the
        process is out of threads, is torn down on this thread instead, once every other
        start in that pass was tried. Each teardown runs under its run lock, within its
        own time bound, and is tried once. The first error, in the order the teardowns
        began, is raised once every teardown and step has ended, and a run whose teardown
        failed is left as it stands, for the reconciler."""
        if self.models is not None:
            self.models.fence()
        teardowns = {}
        while True:
            # Taken before the runs are read, so a step that ends meanwhile is waited on,
            # which returns at once, and its run is read again.
            flying = [run_id for run_id, future in self.steps.items() if not future.done()]
            unstarted = []
            for record in self.ledger.runs():
                if (record.state in SUPERVISED_STATES and record.run_id not in flying
                        and record.run_id not in teardowns):
                    try:
                        teardowns[record.run_id] = self.start(self.abandon_run, record.run_id)
                    except Exception:
                        unstarted.append(record.run_id)
            for run_id in unstarted:
                # Kept with the threads' teardowns, in the order the teardowns began.
                teardowns[run_id] = Future()
                teardowns[run_id].set_result(self.abandon_run(run_id))
            pending = [self.steps[run_id] for run_id in flying] + [
                future for future in teardowns.values() if not future.done()]
            if not pending:
                break
            wait(pending, return_when=FIRST_COMPLETED)
        self.steps = {}
        errors = [error for error in (future.result() for future in teardowns.values())
                  if error is not None]
        if errors:
            raise errors[0]

    def abandon_run(self, run_id):
        """Tear the run down as `controller_error` under its run lock, if it is still
        supervised; an error is returned, not raised."""
        try:
            with self.ledger.run_lock(run_id, LOCK_WAIT_SECONDS):
                record = self.ledger.get(run_id)
                if record.state in SUPERVISED_STATES:
                    self.resolver.tear_down(record, "controller_error")
        except Exception as error:
            return error
        return None

    def import_stores(self):
        """Import each pending store outside the ledger lock, so local work never holds up a
        teardown or a run. An import starts only once its run is torn down, verified gone
        and settled, and no run is live: a run still cleaning up may still bill, so it holds
        every import back. One pass at a time imports a ledger's stores; a pass that finds
        another holding the import lock changes nothing."""
        with ExitStack() as held:
            try:
                held.enter_context(self.ledger.import_lock())
            except LedgerBusy:
                return
            # An import that ends directory_sync_failed stays pending, so one try a pass.
            tried = set()
            while (record := self.next_import(tried)) is not None:
                tried.add(record.run_id)
                self.import_run(record)

    def next_import(self, tried):
        """Read under the ledger lock: a torn-down run not yet tried whose import is pending,
        or None once there is none or while any run is live."""
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            runs = self.ledger.runs()
            if any(record.live for record in runs):
                return None
            return next((record for record in runs if record.state == "torn_down"
                         and record.import_pending and record.run_id not in tried), None)

    def import_run(self, record):
        """Import the run's copied archive once it matches the size and SHA256 its record
        keeps, then save how it went over the record as it reads now. An import_pending
        reason becomes the run's result, in a history entry of its own; any other reason
        stands."""
        kept = record.episode_summary if record.store_import == "directory_sync_failed" else None
        outcome = import_store(evidence_path(self.ledger.root, record.run_id), self.ledger.root,
                               record.run_id, record.worker_status.evidence_archive,
                               self.clock, kept)
        ended_at = self.clock()
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            record = self.ledger.get(record.run_id)
            record.store_import, record.episode_summary = outcome
            if record.teardown_reason == IMPORT_PENDING and not record.import_pending:
                record.teardown_reason = finished_reason(record)
                record.move(record.state, ended_at, record.teardown_reason)
            self.ledger.save(record)

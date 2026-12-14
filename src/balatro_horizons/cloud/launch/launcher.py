"""The launcher: the one process that turns a dashboard request into a launch.

Each start takes the launcher's lock, checks the ledger's identity, finishes any request it
took before a crash, issues or refuses each prepare item, and takes at most one confirmed
request. Owner authorization comes before the controller lock; every check that depends on
time or the ledger then runs once the lock is held, so nothing a CLI controller does falls
between a check and the take. The take is one durable write, and it is also the restart
trigger: a taken record with no final state is what the next start looks for. A taken
request never launches again.

The provider mode is fixed when the launcher starts. With provider calls off it never builds
a provider client, and never recovers, supervises or tears down, on any path. Every start
answers each inbox item it reads and removes it, so the path unit never fires again for it.
The launcher exits non-zero only with provider calls on and a taken request left unfinished.
"""

import json
import secrets
import signal
from contextlib import ExitStack

import yaml

from balatro_horizons.storage.journal import digest

from .. import pool
from ..access import AccessError
from ..ledger import Ledger, LedgerBusy, exclusive, never_admitted
from ..model_run import EpisodeChoice
from ..settings import read_settings
from .identity import IDENTITY_NAME, identity_refusal
from .owner import confirmation_refusal, read_owner
from .plan import PinnedCheckout, build_plan
from .records import (
    EXPIRY,
    OPEN_CHALLENGES,
    ConfirmItem,
    LaunchFiles,
    LaunchRecord,
    LaunchRequest,
    PrepareItem,
    RunOutcome,
    assertion_digest,
    log,
    open_challenges,
    within_expiry,
)


class Stopped(BaseException):
    """SIGTERM with provider calls on: the batch's runs get the shared stop."""


def emit(payload, code=0):
    print(json.dumps(payload, sort_keys=True), flush=True)
    return code


def choice_from(plan):
    """The batch's choice, from the signed plan alone."""
    preset, model = plan["preset"], plan["model"]
    if model is None:
        return EpisodeChoice(preset["agent"], preset["config"], stake=plan["stake"])
    return EpisodeChoice(preset["agent"], preset["config"], True, model["per_game_cap_usd"],
                         model["batch_cap_usd"], stake=plan["stake"])


class Launcher:
    """`controller(ledger, provider, settings, access)` builds the controller a batch runs
    with, as `bh cloud launch` builds its own; `client()` builds the provider client, and is
    called only with provider calls on."""

    def __init__(self, deployment, *, provider_calls, client, controller, load_access, clock):
        self.deployment = deployment
        self.provider_calls = provider_calls
        self.client = client
        self.controller = controller
        self.load_access = load_access
        self.clock = clock
        self.ledger = Ledger(deployment.ledger_root)
        self.files = LaunchFiles(deployment.ledger_root)
        self.settings = None
        self.stopping = False
        # Set when a take couldn't be made durable: nothing more is taken in this start.
        self.halted = False

    def check(self):
        """Only the identity: no lock, no inbox. The deploy and the phone check compare the
        ledger ID it prints with the dashboard's."""
        try:
            settings, _ = read_settings(self.deployment.settings)
        except (OSError, ValueError, yaml.YAMLError):
            return emit({"error": "CLOUD_SETTINGS_INVALID"}, 1)
        refusal = identity_refusal(self.deployment, settings)
        if refusal:
            return emit({"error": refusal}, 1)
        return emit({"ledger_id": self.deployment.ledger_id}, 0)

    def start(self):
        # Before the lock, which creates the launcher's directory: a deployment that names
        # the wrong data directory creates nothing there.
        if not (self.deployment.ledger_root / IDENTITY_NAME).is_file():
            return emit({"error": "CONTROLLER_IDENTITY_MISMATCH"})
        with ExitStack() as held:
            try:
                held.enter_context(exclusive(self.files.paths.lock, 0.0, "LAUNCHER_BUSY"))
            except LedgerBusy:
                return emit({"error": "LAUNCHER_BUSY"})
            if not self.provider_calls:
                # A stop exits at once: there is nothing this mode would tear down.
                return self.steps()
            previous = signal.signal(signal.SIGTERM, self.stop)
            try:
                return self.steps()
            except Stopped:
                # Outside a batch, where nothing this start launched is left to stop. An
                # item not yet answered stays for the next start.
                log({"stopped": "outside a batch"})
                return 1
            finally:
                signal.signal(signal.SIGTERM, previous)

    def stop(self, signum, frame):
        # The first SIGTERM starts the shared stop; any later one waits for it to end.
        if not self.stopping:
            self.stopping = True
            raise Stopped()

    def steps(self):
        try:
            self.settings, _ = read_settings(self.deployment.settings)
        except (OSError, ValueError, yaml.YAMLError):
            return self.answer_all("CLOUD_SETTINGS_INVALID")
        refusal = identity_refusal(self.deployment, self.settings)
        if refusal:
            return self.answer_all(refusal)
        code = self.unfinished()
        if code is not None:
            return code
        items = self.inbox()
        for name, item in items:
            if isinstance(item, PrepareItem):
                self.prepare(name, item)
        return self.confirm([(name, item) for name, item in items
                             if isinstance(item, ConfirmItem)])

    # Items -------------------------------------------------------------------------------

    def inbox(self):
        """Each item, in order; anything that isn't one is moved aside."""
        items = []
        for name in self.files.item_names():
            item = self.files.read_item(name)
            if item is None:
                self.files.move_aside(name)
            else:
                items.append((name, item))
        return items

    def answer_all(self, code, exit_code=0):
        """Answer every item with `code`. A prepare gets a refused record; a confirm only a
        note, so a request stays open until a valid confirmation or its expiry."""
        for name, item in self.inbox():
            self.settle(name, self.answer, item, code)
        return exit_code

    def answer(self, item, code):
        record = self.files.get(item.request_id)
        if isinstance(item, PrepareItem):
            if record is None:
                self.files.save(self.refused(self.new_record(item), [code]))
        elif record is not None:
            record.note(code, self.clock())
            self.files.save(record)

    def settle(self, name, write, *arguments):
        """Write an item's answer, then remove it; an item whose answer can't be written is
        moved aside instead, so it never stays."""
        try:
            write(*arguments)
        except (OSError, ValueError) as error:
            log({"item": name, "unanswered": type(error).__name__})
            self.files.move_aside(name)
            return
        self.files.remove_item(name)

    def new_record(self, item):
        request = LaunchRequest(preset=item.preset, count=item.count, stake=item.stake,
                                benchmark=item.benchmark,
                                preview_hash=item.preview_hash)
        return LaunchRecord(request_id=item.request_id, request=request, state="issued")

    def save_refused(self, record, reasons, assertion):
        self.files.save(self.refused(record, reasons, assertion))

    def refused(self, record, reasons, assertion=None):
        """Refuse the request with `reasons`, which ends a request never taken. After the take
        a refusal is the batch's outcome only: the record stays the restart trigger until
        finish() finds the batch resolved."""
        record.reasons = list(reasons)
        if assertion is not None:
            record.assertion_sha256 = assertion_digest(assertion)
        expired = reasons[0] == "CLOUD_LAUNCH_EXPIRED"
        record.move("expired" if expired else "refused", self.clock(),
                    final=False if record.taken else None)
        return record

    # Step 3: a request taken before the last exit ------------------------------------------

    def unfinished(self):
        """None to go on to the inbox, or the exit code once every item is answered."""
        left = [record for record in self.files.all()
                if record.unfinished and not self.finish(record)]
        if not left:
            return None
        if not self.provider_calls:
            for record in left:
                # The runs, their cleanup and any live worker stay as they are, for an
                # operator to reconcile; the note is the record's only change.
                if record.reconciliation_needed_at is None:
                    record.reconciliation_needed_at = self.clock()
                    self.files.save(record)
                log({"request_id": record.request_id,
                     "note": "CLOUD_LAUNCH_RECONCILIATION_NEEDED"})
            return self.answer_all("CLOUD_LAUNCH_RECONCILIATION_NEEDED")
        self.answer_all("CLOUD_LAUNCH_BUSY")
        self.resume()
        return 0 if all([self.finish(record) for record in left]) else 1

    def access(self):
        """Recovery and teardown work without the access settings, as on the command line."""
        try:
            return self.load_access(self.deployment.access)
        except AccessError:
            return None

    def finish(self, record):
        """Make the record final once its batch is resolved, read from the ledger: none of
        its games' workers was recorded, or every one is torn down. A game whose admission
        never finished counts as refused. Unresolved, as while any other game has no worker
        record, which is damage, it is left as it is."""
        found = {}
        names = record.run_ids
        if names and pool.location(self.ledger, names[0]).exists():
            current = pool.read(self.ledger, names[0])
            if current.request_id != record.request_id or current.state not in (
                    "complete", "stopped"):
                return False
            names = current.workers
        elif any(item.outcome == "launched" for item in record.runs) and record.request.benchmark:
            # A pool is durable before any create. Losing it cannot prove cleanup.
            return False
        for run_id in names:
            game = self.ledger.get_game(run_id)
            worker = self.ledger.get(run_id if game is None else game.worker_id)
            if worker is not None:
                found[run_id] = worker
            elif game is not None and not never_admitted(game, worker):
                return False
        if not all(run.state == "torn_down" for run in found.values()):
            return False
        known = {outcome.run_id for outcome in record.runs}
        record.runs = [outcome.model_copy(update={"state": found[outcome.run_id].state})
                       if outcome.run_id in found else outcome for outcome in record.runs]
        record.runs += [RunOutcome(run_id=run_id, outcome="recovered", state=run.state)
                        for run_id, run in found.items() if run_id not in known]
        if record.state == "taken":
            # Taken, and never launched: a restart, or a stop, came between.
            record.move("interrupted", self.clock(), final=True)
        else:
            record.final_at = self.clock()
        self.files.save(record)
        return True

    def resume(self):
        """With provider calls on, as after any controller restart: recover and supervise
        what's left under the controller lock, and make the shared stop on SIGTERM. The
        client is built only once the lock is held. An error, a CLI controller holding the
        lock included, is logged, and leaves the record as it is."""
        try:
            with self.ledger.controller_lock():
                controller = self.controller(self.ledger, self.client(), self.settings,
                                             self.access())
                try:
                    controller.recover()
                    controller.supervise()
                except Stopped:
                    self.shared_stop(controller)
        except (Exception, Stopped) as error:
            log({"resume": type(error).__name__, "code": str(error)[:100]})

    # Step 4: prepare items --------------------------------------------------------------

    def prepare(self, name, item):
        self.settle(name, self.issue_once, item)

    def issue_once(self, item):
        # A record already written answers the item: nothing is issued twice.
        if self.files.get(item.request_id) is None:
            self.files.save(self.issue(item))

    def issue(self, item):
        record = self.new_record(item)
        if item.ledger_id != self.deployment.ledger_id:
            return self.refused(record, ["CONTROLLER_IDENTITY_MISMATCH"])
        if open_challenges(self.files.all(), self.clock()) >= OPEN_CHALLENGES:
            return self.refused(record, ["CLOUD_LAUNCH_BUSY"])
        try:
            with self.ledger.controller_lock():
                plan, reasons, _ = self.rebuild(record, item.preview_hash)
        except LedgerBusy as busy:
            plan, reasons = None, [str(busy)]
        except (OSError, ValueError):
            plan, reasons = None, ["CLOUD_LEDGER_UNREADABLE"]
        if reasons:
            return self.refused(record, reasons)
        issued = self.clock()
        record.terms = {"request_id": item.request_id, "ledger_id": item.ledger_id,
                        "plan": plan, "nonce": secrets.token_hex(16),
                        "issued_at": issued.isoformat(),
                        "expires_at": (issued + EXPIRY).isoformat()}
        record.plan_hash = digest(plan)
        record.move("issued", issued)
        return record

    def rebuild(self, record, preview_hash=None):
        """The plan from the launcher's own files, the settings file read again, and the
        settings and access it was built from; or no plan and the reasons."""
        try:
            settings, settings_sha256 = read_settings(self.deployment.settings)
            access = self.load_access(self.deployment.access)
        except AccessError as error:
            return None, [str(error)], None
        except (OSError, ValueError, yaml.YAMLError):
            return None, ["CLOUD_SETTINGS_INVALID"], None
        controller = self.controller(self.ledger, None, settings, access)
        plan, reasons = build_plan(controller, settings, settings_sha256, record.request,
                                   record.request_id, self.deployment.ledger_id, self.clock(),
                                   preview_hash)
        return plan, reasons, (settings, access)

    def changed(self, record):
        """Why the plan rebuilt now isn't the signed one, with the gate's codes kept; or no
        reasons, and the settings and access the rebuild read."""
        plan, reasons, read = self.rebuild(record)
        if reasons or plan != record.terms["plan"]:
            return list(dict.fromkeys(["CLOUD_LAUNCH_PLAN_CHANGED", *reasons])), None
        return [], read

    # Step 5: confirm items ----------------------------------------------------------------

    def confirm(self, items):
        owner = read_owner(self.files.paths)
        with ExitStack() as held:
            taken = None
            for name, item in items:
                if taken is None and not self.halted:
                    taken = self.consider(name, item, owner, held)
                else:
                    self.settle(name, self.authorized, item, owner, ["CLOUD_LAUNCH_BUSY"])
            if self.halted:
                return 1 if self.provider_calls else 0
            return 0 if taken is None else self.launch(taken)

    def authorized(self, item, owner, reasons):
        """Refuse the item's request with `reasons` if the owner's passkey confirmed it;
        anything less only adds a note. The record and its check, or None."""
        record = self.files.get(item.request_id)
        if record is None:
            return None
        check = None
        if record.state != "issued":
            record.note("CLOUD_LAUNCH_NOT_ISSUED", self.clock())
        elif owner is None:
            record.note("OWNER_NOT_ENROLLED", self.clock())
        elif check := confirmation_refusal(owner, self.deployment.origin, self.deployment.rp_id,
                                           record.terms, item.assertion):
            record.note("OWNER_CONFIRMATION_INVALID", self.clock(), check)
        elif reasons:
            self.refused(record, reasons, item.assertion)
        else:
            return record
        self.files.save(record)
        return None

    def consider(self, name, item, owner, held):
        """Take the request if the owner confirmed it and it still stands under the
        controller lock. Only a take keeps the lock, in `held`, until the batch ends."""
        try:
            record = self.authorized(item, owner, [])
        except (OSError, ValueError):
            self.files.move_aside(name)
            return None
        if record is None:
            self.files.remove_item(name)
            return None
        with ExitStack() as lock:
            try:
                lock.enter_context(self.ledger.controller_lock())
                reasons = self.admission(record)
            except LedgerBusy as busy:
                reasons = [str(busy)]
            except (OSError, ValueError):
                reasons = ["CLOUD_LEDGER_UNREADABLE"]
            if not reasons and self.take(name, record, item):
                held.enter_context(lock.pop_all())
                return record
        if reasons:
            self.settle(name, self.save_refused, record, reasons, item.assertion)
        return None

    def take(self, name, record, item):
        """Step 5.7, one durable write and the restart trigger; whether it was made."""
        record.assertion_sha256 = assertion_digest(item.assertion)
        record.move("taken", self.clock())
        try:
            self.files.save(record)
        except OSError as error:
            # Visible maybe, durable maybe not: stop before any provider call. The next
            # start finds the record taken, or issued again.
            log({"request_id": record.request_id, "take": type(error).__name__})
            self.halted = True
            self.files.move_aside(name)
            return False
        try:
            self.files.remove_item(name)
        except OSError as error:
            # The next start finds the request taken, and only notes the item.
            log({"item": name, "kept": type(error).__name__})
        return True

    def admission(self, record):
        """Steps 5.4 to 5.6 under the controller lock, then the expiry once more: the
        rebuild can run git for minutes."""
        if not within_expiry(record, self.clock()):
            return ["CLOUD_LAUNCH_EXPIRED"]
        try:
            settings, _ = read_settings(self.deployment.settings)
        except (OSError, ValueError, yaml.YAMLError):
            return ["CLOUD_LAUNCH_PLAN_CHANGED", "CLOUD_SETTINGS_INVALID"]
        refusal = identity_refusal(self.deployment, settings, record.terms["ledger_id"])
        if refusal:
            return [refusal]
        if any(self.ledger.get(run_id) is not None or self.ledger.get_game(run_id) is not None
               for run_id in record.run_ids):
            return ["RUN_ID_EXISTS"]
        reasons, _ = self.changed(record)
        if reasons:
            return reasons
        if not within_expiry(record, self.clock()):
            return ["CLOUD_LAUNCH_EXPIRED"]
        return None

    def launch(self, record):
        """Steps 5.8 to 5.12, under the controller lock the take holds, so neither recovery
        nor supervision takes it a second time. Recovery runs first; the batch's controller
        is then built from the settings and access the last rebuild checked against the
        signed plan, and from nothing read before it. With provider calls on it returns 0 only
        once finish() makes the record final, and 1 while it stays the restart trigger."""
        if not self.provider_calls:
            record.move("admitted", self.clock())
            try:
                self.files.save(record)
            except OSError as error:
                log({"request_id": record.request_id, "admit": type(error).__name__})
            return 0
        controller = None
        try:
            provider = self.client()
            controller = self.controller(self.ledger, provider, self.settings, self.access())
            controller.recover()
            reasons, read = self.changed(record)
            if reasons:
                self.files.save(self.refused(record, reasons))
            else:
                controller = self.controller(self.ledger, provider, *read)
                self.batch(controller, record)
        except Stopped:
            if controller is not None:
                self.shared_stop(controller)
        except Exception as error:
            log({"request_id": record.request_id, "batch": type(error).__name__,
                 "code": str(error)[:100]})
        return 0 if self.finish(record) else 1

    def batch(self, controller, record):
        """The launch, through a checkout pinned to the signed harness, then supervision,
        as on the command line. A batch that launched no run is refused at once with its
        first run's codes, or its outcome when it has none, but stays the restart trigger
        until every run it recorded is torn down."""
        plan = record.terms["plan"]
        controller.checkout = PinnedCheckout(controller.checkout, plan["harness"])
        options = {}
        if "benchmark" in plan:
            from .benchmark import Panel

            panel = Panel(controller.settings, self.ledger, plan)
            choice = panel.choices[0]
            options = {"panel": panel, "workers": plan["benchmark"]["workers"]}
        else:
            choice = choice_from(plan)
        results = controller.launch_batch(plan["run_ids"], "play", choice,
                                          report=lambda result: self.outcome(record, result),
                                          **options)
        if not any(result["outcome"] == "launched" for result in results):
            first = results[0]
            self.files.save(self.refused(record,
                                         first.get("reasons") or [first["outcome"].upper()]))
        controller.supervise()

    def shared_stop(self, controller):
        try:
            controller.abandon()
        except Exception as error:
            log({"shared_stop": type(error).__name__})

    def outcome(self, record, result):
        """Each run's outcome, kept as soon as it is known."""
        emit(result)
        record.runs.append(RunOutcome(run_id=result["run_id"], outcome=result["outcome"],
                                      state=result.get("state"),
                                      reasons=result.get("reasons", [])))
        if result["outcome"] == "launched" and record.state == "taken":
            record.move("launched", self.clock())
        self.files.save(record)


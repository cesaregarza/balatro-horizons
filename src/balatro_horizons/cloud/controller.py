"""The run lifecycle: persist, create, supervise, always tear down and finish imports.

Every operation reads the ledger from disk under a lock before it writes: a run's step
under that run's lock, any other operation under the ledger lock. The ledger is the only
state, so a reconciler can interleave with the steps without racing. Each run's step runs
on a thread of its own, so one run's slow step holds up no other run. A pool's completed
games can be verified locally alongside play, outside both locks.
"""

import re
import tarfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import ExitStack
from datetime import timedelta

import yaml

from balatro_horizons.harness.opening_check import require_gold

from . import games, pool
from .certificates import CertificateRefused, selected_certificate
from .channel import SshChannel
from .creation import CreateResolver, definite_rejection, never_acted
from .digitalocean import REQUEST_SECONDS
from .gate import launch_refusals
from .harness import Checkout, HarnessRefused, harness_path
from .homecoming import IMPORT_PENDING, LOCK_WAIT_SECONDS, Homecoming, LiveImports, finished_reason
from .hostkey import (
    KEYGEN_SECONDS,
    HostKeyError,
    generate_host_key,
    known_hosts_path,
    pin_host_key,
    user_data,
)
from .install import (
    CALL_SECONDS,
    Install,
    WorkerLink,
    boot_deadline,
    ends,
    game_stop_reason,
    unbound,
)
from .ledger import RUN_ID_PATTERN, LaunchPair, LedgerBusy, LedgerDamaged, RunRecord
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
from .seed_checks import make_ref
from .seeded import arithmetic_refusals, bind, is_seeded, private_root, seeded_refusals
from .settings import droplet_name, run_tag, utc_now
from .teardown import Teardown

SUPERVISED_STATES = ("provisioning", "running")
# A live worker with no game in play: its game ended before its teardown began.
GAME_ENDED = "game_ended"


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


def created(outcome, record, game):
    """A recorded run's result: its outcome and state, and its game's batch if it has
    one."""
    batch = {} if game is None or game.batch_id is None else {"batch_id": game.batch_id}
    return {"outcome": outcome, "run_id": record.run_id, "state": record.state} | batch


def seal_spend(ledger, runs, models=None):
    """Seal the spend of each model game on a worker in `runs` that is in no supervised
    state, has a spend file, and has no link in this process (`models`): when the file isn't
    final, or the game doesn't hold its final totals, finalize the file from disk and keep
    its totals on the game. A second pass changes nothing, and nothing goes upstream. The
    caller holds the ledger lock and the controller lock, which proves no other launch's
    process is alive, so no proxy can be writing the file. Never raises: a game whose file
    can't be read or written is left as it is and listed as unsealed."""
    sealed, unsealed = [], []
    for record in runs:
        if record.state in SUPERVISED_STATES:
            continue
        try:
            assigned = ledger.assigned(record)
        except Exception:
            unsealed.append(record.run_id)
            continue
        for game in assigned:
            try:
                if (game is None or game.model_run is None
                        or (models is not None and models.holds(game.game_id))):
                    continue
                spend = final_spend(ledger.root, game)
                if spend is not None and game.model_spend is not None:
                    spend = with_kept_refusals(spend, game.model_spend)
                if spend is not None and spend != game.model_spend:
                    game.model_spend = spend
                    ledger.save_game(game)
                    sealed.append(game.game_id)
            except Exception:
                unsealed.append(game.game_id)
    return {"sealed": sealed, "unsealed": unsealed}


def with_kept_refusals(found, kept):
    """Refusals only grow, and a proxy's own snapshot may hold one no write landed: each
    count by code, by check and by count status is the larger of the two."""
    def grown(old, new):
        return {name: max(count, old.get(name, 0)) for name, count in (old | new).items()}

    return found.model_copy(update={
        "refusals": grown(kept.refusals, found.refusals),
        "refusal_checks": grown(kept.refusal_checks, found.refusal_checks),
        "count_statuses": grown(kept.count_statuses, found.count_statuses)})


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
        self.link = WorkerLink(transport, access, ledger.root, settings)
        self.install = Install(ledger, provider, self.link, settings, clock, models)
        self.channel = channel or SshChannel(ledger, self.link)
        self.home = Homecoming(ledger, self.link, settings, clock)
        # Each run's step in flight, one a run at most, and the error each failed run's
        # step was contained with: that run gets no further steps.
        self.queue = None
        self.live_imports = None
        self.steps = {}
        self.failures = {}

    def launch(self, run_id, kind="play", choice=None):
        return self.launch_batch([run_id], kind, choice)[0]

    def launch_batch(self, run_ids, kind="play", choice=None, report=None, *, workers=None,
                     panel=None):
        """Admit a batch, then report each machine as soon as its create resolves.
        With a worker count, run IDs name the queued games and workers have distinct IDs. Any
        error that escapes tears every supervised run down, as on the shared loop, so no
        run created here is left unsupervised, and is then raised."""
        for run_id in run_ids:
            require_run_id(run_id)
        choice = choice or EpisodeChoice()
        if panel is not None and workers is None:
            reasons, seeds = ["INVALID_BENCHMARK_WIDTH"], None
        elif workers is not None and (kind != "play" or not is_seeded(kind, choice)
                                    or not 1 <= workers <= len(run_ids)):
            reasons, seeds = ["INVALID_BENCHMARK_WIDTH"], None
        else:
            reasons, seeds = self.front_refusals(run_ids, kind, choice, workers, panel)
        if reasons:
            results = [refused(run_id, reasons) for run_id in run_ids]
            for result in results if report is not None else ():
                report(result)
            return results
        results = []
        try:
            # A failed create's teardown, and an orphan's in the admission sweep, run under
            # the ledger lock; their tag samples are written once it is let go.
            with self.teardown.held_samples(), self.ledger.lock(LOCK_WAIT_SECONDS):
                if workers is None:
                    batch = self.batch_results(run_ids, kind, choice, seeds)
                else:
                    batch = self.pool_results(run_ids, choice, workers, seeds, panel)
                for result in batch:
                    results.append(result)
                    if report is not None:
                        report(result)
        except BaseException:
            # Once the ledger lock is let go, so the teardowns hold up no other writer.
            self.abandon()
            raise
        return results

    def front_refusals(self, run_ids, kind, choice, workers=None, panel=None):
        """The refusals that need no record read, ledger lock, pack, create or call, all
        before any of those: the batch's IDs and kind, its choice, its count and worst case,
        then a seeded batch's root and seeds, read once here and returned."""
        if len(set(run_ids)) < len(run_ids):
            return ["RUN_ID_REPEATED"], None
        if kind in ("certify", "check") and len(run_ids) > 1:
            return [f"{kind.upper()}_TAKES_ONE_RUN"], None
        if panel is not None:
            if workers != panel.width:
                return ["BENCHMARK_PANEL_INVALID"], None
            reasons = panel.refusals(self, run_ids)
            if reasons:
                return reasons, None
        reason = None if panel else self.choice_refusal(run_ids, kind, choice)
        if reason:
            return [reason], None
        reasons = arithmetic_refusals(self.settings, kind, choice, workers or len(run_ids))
        if reasons or not is_seeded(kind, choice):
            return reasons, None
        if panel is not None:
            return [], panel.seeds
        return seeded_refusals(self.settings, self.ledger.root, choice, len(run_ids))

    def pool_results(self, order, choice, width, seeds, panel):
        """Reserve machines by width. The signed panel determines the model budget."""
        machines = pool.worker_ids(order[0], width)
        names = order + machines
        reasons = self.batch_refusals(names, [self.ledger.get(n) for n in names], width)
        if not reasons and len(set(names)) != len(names):
            reasons = ["RUN_ID_REPEATED"]
        if not reasons:
            reason, shared = self.pack(order[0], "play", choice)
            if reason:
                reasons = [reason]
            elif panel is not None:
                reasons = panel.check(self, shared)
        if reasons:
            yield refused(order[0], reasons)
            return
        self.queue = pool.Queue(self, order, machines, choice, shared, seeds, panel)
        launched = []
        for name in machines:
            result = self.create(name, "play", choice, shared, order[0], launched, pooled=True)
            yield result
            if result["outcome"] != "launched":
                if result["outcome"] == "create_unresolved":
                    pool.read(self.ledger, order[0]).stop(self.ledger, self.clock(),
                                                          "CREATE_UNRESOLVED")
                break
            launched.append(name)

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

    def batch_refusals(self, run_ids, existing, width=None):
        """Why the batch can't launch as a whole, once its front checks passed: a run ID
        recorded as a worker or a game, a run still under supervision, or the admission
        checks for all its runs."""
        if (any(existing) or any(map(self.ledger.get_game, run_ids))
                or pool.reserved(self.ledger, run_ids)):
            return ["RUN_ID_EXISTS"]
        # A run still supervised, such as a running run the launch's recovery kept, gets no
        # step until the creates end, and their checks count only the batch's own runs, so
        # the batch is refused before anything is read or created.
        if any(record.state in SUPERVISED_STATES for record in self.ledger.runs()):
            return ["RECOVERED_RUN_LIVE"]
        return self.admission_refusals(width or len(run_ids))

    def choice_refusal(self, run_ids, kind, choice, *, budget=None):
        """The episode choice's own checks for a batch of these runs, then each model run's
        key and socket path."""
        # Shared admission covers one pool of money. Still check every socket.
        reason = choice_refusal(choice, kind, 1 if budget else len(run_ids))
        if reason or not choice.model:
            return reason
        if self.models is None:
            return "MODEL_KEY_MISSING"
        return next(filter(None, map(self.models.check, run_ids)), None)

    def admission_refusals(self, size=1):
        # Admit nothing until what we already own is accounted for.
        reconcile_inventory(self.ledger, self.provider, self.settings, self.teardown,
                            self.clock)
        # The gate decides on the inventory recorded by this sweep.
        now = self.clock()
        # The preflight only reads, and runs before the run is recorded, so its refusal
        # leaves no record. It runs only once the gate admits the launch.
        # The checkout must be clean, so the harness's commit names what runs.
        return (launch_refusals(self.ledger.read(), self.settings, now, size)
                or preflight_refusals(self.provider, self.settings, self.access)
                + self.checkout.refusals())

    def checked_model(self, config, choice):
        model = episode_model(config, choice)
        if model:
            self.models.key_for(model[0])
        return model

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
        certificate = model = pair = None
        if kind in ("play", "check"):
            try:
                config = episode_config(packed, choice.config)
                if kind == "check":
                    check_config(packed, choice.config)
                model = self.checked_model(config, choice)
                # Resolved once for the batch: each flag replaces its half of the config's.
                deck = choice.deck or config.environment.deck
                stake = choice.stake or config.environment.stake
                if (choice.deck, choice.stake) != (None, None):
                    pair = LaunchPair(deck=deck, stake=stake)
                certificate = selected_certificate(
                    self.ledger.root, self.access.bundle.sha256, harness, (deck, stake))
            except (ChoiceRefused, CertificateRefused) as refusal:
                # No run is recorded yet; once one is, its install pushes this archive.
                packed.unlink(missing_ok=True)
                return str(refusal), None
        return None, (harness, certificate, model, pair)

    def create(self, run_id, kind, choice, shared, batch_id=None, earlier=(), seed=None,
               pooled=False):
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
        harness, certificate, model, pair = shared
        if earlier and self.too_near(earlier, KEYGEN_SECONDS + REQUEST_SECONDS):
            return refused(run_id, ["DEADLINE_TOO_NEAR"])
        try:
            host_key = generate_host_key(self.transport)
            pin_host_key(known_hosts_path(self.ledger.root, run_id), host_key)
        except (HostKeyError, OSError):
            return refused(run_id, ["HOST_KEY_UNAVAILABLE"])
        if pooled:
            record = self.new_worker(run_id, [], self.clock(), batch_id)
            return self.provision(record, None, host_key, earlier)
        model_run = None
        if model is not None:
            model_run = self.models.prepare(run_id, choice, *model)
        # A check always names its config, as its worker needs it.
        config_path = (None if choice.config == DEFAULT_CONFIG and kind != "check"
                       else choice.config)
        try:
            seed_ref = make_ref(self.ledger.root, choice) if kind == "check" else None
            if seed is not None:
                bind(private_root(self.settings, self.ledger.root), run_id, *seed, pair)
        except ValueError as refusal:
            return refused(run_id, [str(refusal)])
        except OSError:
            return refused(run_id, ["SEEDED_ROOT_UNSAFE"])
        # A seeded run's pair is kept privately, beside its seed's binding.
        record, game = self.persist_new(run_id, kind, harness, certificate, config_path,
                                        model_run, batch_id, seed_ref, seed is not None,
                                        None if seed is not None else pair, choice.soul_check)
        return self.provision(record, game, host_key, earlier)

    def provision(self, record, game, host_key, earlier):
        run_id = record.run_id
        if earlier and self.too_near(earlier, REQUEST_SECONDS):
            return self.close_unsent(record, game, "DEADLINE_TOO_NEAR")
        try:
            droplet = self.send_create(self.spec(run_id, host_key), earlier)
        except Exception as error:
            if never_acted(error):
                return self.close_unsent(record, game, "NO_TIME_LEFT")
            return self.create_failed(record, game, error, deferred=bool(earlier))
        record.remember(droplet.id)
        self.ledger.save(record)
        if record.pool_id:
            game = self.queue.assign(record)
        return created("launched", record, game)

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

    def close_unsent(self, record, game, code):
        """End a run whose create made nothing: it was never sent, or the API answered each
        attempt 429. There is nothing to look for or delete, so the worker settles at once
        at no cost, with its model game's key and token let go, then its game ends, and the
        run is refused with `code`."""
        self.close_link(record)
        now = self.clock()
        record.teardown_reason = "create_not_sent"
        record.teardown_started_at = record.verified_at = now
        record.settled_usd = 0.0
        record.move("torn_down", now, record.teardown_reason)
        self.ledger.save(record)
        game = games.end_unended(self.ledger, record, now)
        judge_attempt(self.ledger.root, self.settings, game)
        return created("refused", record, game) | {"reasons": [code]}

    def create_failed(self, record, game, error, deferred=False):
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
        return created(outcome, record, game)

    def persist_new(self, run_id, kind="play", harness=None, certificate=None, config=None,
                    model_run=None, batch_id=None, seed_ref=None, seeded=False,
                    configuration=None, soul_check=None):
        """Write the game, then its worker, before the create. The game holds its kind,
        batch, classification, harness, a play or check game's certificate and config, a
        check game's seed reference, a model game's agent, model and caps, an ordinary play
        game's pair, and a seeded game's study policy. The worker holds its absolute
        deadline and its reservation for its whole lifetime. In this release a worker plays
        one game, and both take the run's ID."""
        now = self.clock()
        game = games.assign(
            self.ledger, run_id, run_id, now, kind=kind, batch_id=batch_id, harness=harness,
            certificate_used=certificate, config=config, model_run=model_run,
            seed_ref=seed_ref, classification="seeded" if seeded else "ordinary",
            configuration=configuration, soul_check=soul_check)
        return self.new_worker(run_id, [game.game_id], now), game

    def new_worker(self, run_id, assigned, now, pool_id=None):
        record = RunRecord(
            run_id=run_id, games=assigned, pool_id=pool_id, state="provisioning", created_at=now,
            deadline=now + timedelta(hours=self.settings.worker_hours),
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
                    and (record.live or self.holds(record))):
                # Tracked before the next start is tried, so if that one fails, the
                # shared stop still waits on this step.
                self.steps[record.run_id] = self.start(self.step, record.run_id)
                started.append(self.steps[record.run_id])
        wait(started, timeout=self.settings.poll_seconds)
        self.collect()
        runs = self.seal_idle()
        if self.live_imports is not None:
            self.live_imports.offer(runs, self.steps)
        if self.queue is not None and self.queue.replenish() is not None:
            return True
        # A held run, failed but not torn down, needs no more supervision from this loop.
        return bool(self.steps) or any(record.state in SUPERVISED_STATES
                                       and record.run_id not in self.failures
                                       for record in runs)

    def holds(self, record):
        """Whether this process holds a link of one of the worker's games."""
        return self.models is not None and any(map(self.models.holds, games.ids(record)))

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
                except LedgerDamaged as error:
                    # A worker whose game can't be read is held, never torn down on a
                    # guess; the gate refuses launches until the ledger is mended.
                    return error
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
        try:
            modelled = {game.worker_id for game in self.ledger.games()
                        if game.model_run is not None}
        except LedgerDamaged:
            # Sealing waits for a ledger every reader can read.
            return runs
        idle = [record.run_id for record in runs if record.run_id in modelled
                and record.state not in SUPERVISED_STATES and record.run_id not in self.steps]
        if idle:
            with ExitStack() as held:
                try:
                    held.enter_context(self.ledger.lock())
                except LedgerBusy:
                    return runs
                covered = [self.ledger.get(run_id) for run_id in idle]
                seal_spend(self.ledger, covered, self.models)
                # Under the same lock: a verdict an unfinished file held back at settlement.
                games.judge_settled(self.ledger, self.settings, covered, self.models)
        return runs

    def evaluate(self, record):
        if record.state in ("create_unresolved", "tearing_down", "cleanup_unverified"):
            return self.resolver.tear_down(record, record.teardown_reason)
        game = self.ledger.game_of(record)
        if game is None or game.ended:
            # Its game ended before its teardown began, or it was given none.
            return self.resolver.tear_down(record, GAME_ENDED)
        self.note_link(record, game)
        if record.state == "provisioning":
            return self.check_boot(record, game)
        reason = self.teardown_reason(record, game)
        return self.end(record, game, reason) if reason else record

    def end(self, record, game, reason):
        """A free worker takes the next game without waiting for any peer."""
        games.end(self.ledger, game, reason, self.clock())
        if (record.pool_id and self.queue is not None and record.pool_id == self.queue.key
                and not record.cancel_requested):
            self.close_link(record)
            if pool.lost_worker(game, reason):
                # A silent machine may still be playing. Close its proxy and prove
                # deletion before offering the position to any other worker.
                ended = self.resolver.tear_down(record, reason)
                self.queue.advance(ended, self.ledger.get_game(game.game_id), reason)
                return ended
            if self.queue.advance(record, self.ledger.get_game(game.game_id), reason):
                return record
        return self.resolver.tear_down(record, reason)

    def teardown_reason(self, record, game):
        """Why a running game, and its worker, end in this tick, if they do. Only a higher
        committed-move or heartbeat count, read by this controller, restarts the heartbeat
        grace."""
        now = self.clock()
        reason = game_stop_reason(record, game, self.settings, now)
        if reason:
            return reason
        left = (ends(record, game) - now).total_seconds()
        report = self.channel.report(record.run_id, timeout=min(CALL_SECONDS, left))
        if report.status is not None:
            # Saved with this tick's end or progress, as evidence even when a stop reason
            # wins; a read that brings neither changes nothing worth keeping.
            self.keep_status(game, report.status)
        # The read took time, so its report counts only if no stop reason holds once it has
        # returned, and the heartbeat grace is judged at that time too.
        read_at = self.clock()
        reason = game_stop_reason(record, game, self.settings, read_at)
        if reason:
            return reason
        if report.failure:
            self.home.copy(record, game, report.status)
            return self.named_failure(game, report.failure)
        if report.finished:
            # A copied play game's verified result will replace the pending reason.
            self.home.copy(record, game, report.status)
            # A copy that succeeds only once the deadline has passed keeps what it brought
            # home, and the deadline names the game. One the deadline cut off is named in
            # the copy's outcome, and the game by what is missing.
            reason = game_stop_reason(record, game, self.settings, self.clock())
            if reason and game.results_copy == "copied":
                return reason
            return IMPORT_PENDING if game.import_pending else finished_reason(game)
        if grew(report.actions, game.actions_seen) or grew(report.beats, game.beats_seen):
            game.actions_seen = max(report.actions or 0, game.actions_seen)
            game.beats_seen = max(report.beats or 0, game.beats_seen)
            game.grace_from = read_at
            self.ledger.save_game(game)
        if read_at - game.grace_from > timedelta(seconds=self.settings.heartbeat_grace_seconds):
            return "heartbeat_lost"
        return None

    def named_failure(self, game, failure):
        """A seeded model game whose proxy could not mark its boundary ends under that name,
        ahead of the provider error its worker then reports."""
        if self.models is not None and self.models.boundary_unwritable(game.game_id):
            return "boundary_unwritable"
        return failure

    def keep_status(self, game, status):
        """The worker's status as the game keeps it, without the identity its read was
        checked by: a seeded game's also without its archive's size and SHA256, which only
        its private record keeps."""
        # The first observed move can arrive with a terminal report, even at boot.
        # Running reports still advance the counters with their heartbeat grace.
        if status.state in ("failed", "finished"):
            game.actions_seen = max(game.actions_seen, status.actions)
        status = unbound(status)
        if game.classification == "seeded":
            status = status.model_copy(update={"evidence_archive": None})
        game.worker_status = status

    def note_link(self, record, game):
        """Once a model game's worker has started, a tunnel the launch's process finds gone
        is noted once. The game goes on to its own end: its next model request fails. A
        process without the links, such as a cancel's, can't see the tunnel."""
        if (self.models is not None and game.model_run is not None
                and game.model_link is None and record.worker_started_at is not None
                and self.models.lost(game)):
            game.model_link = "lost"
            self.ledger.save_game(game)

    def close_link(self, record, held_only=False):
        """Stop the proxy of the worker's model game, then its tunnel, and keep its final
        spend on the game. With `held_only`, only a link this process holds is stopped."""
        if self.models is None:
            return
        game = self.ledger.game_of(record)
        if game is None or game.model_run is None:
            return
        if held_only and not self.models.holds(game.game_id):
            return
        before = game.model_spend, game.replayed, game.replay_failed
        self.models.close(game)
        if (game.model_spend, game.replayed, game.replay_failed) != before:
            self.ledger.save_game(game)

    def check_boot(self, record, game):
        """A worker provisions from the create until it reports that its game's episode, or
        battery, has started."""
        reason = game_stop_reason(record, game, self.settings, self.clock())
        if reason:
            return self.end(record, game, reason)
        progress = self.install.step(record, game)
        if progress.status is not None:
            self.keep_status(game, progress.status)
        if progress.failure:
            self.home.copy(record, game, progress.status)
            return self.end(record, game, self.named_failure(game, progress.failure))
        # The step took time, so a stop reason that holds once it has returned comes first:
        # the start is then too late, and no news is not waited on.
        returned_at = self.clock()
        reason = game_stop_reason(record, game, self.settings, returned_at)
        if reason:
            return self.end(record, game, reason)
        if progress.playing:
            game.actions_seen = progress.status.actions
            game.beats_seen = progress.status.beats
            game.grace_from = returned_at
            games.playing(self.ledger, game, returned_at)
            record.move("running", returned_at)
            self.ledger.save(record)
        return record

    def cancel(self, run_id, *, now=False):
        """Record the request; with now=True also tear down in this call. A step in flight
        would save over the request, so cancel first waits for the run lock, then takes the
        ledger lock: waiting on a step while holding the ledger lock would hold up every
        other writer for as long as the step waits on the network."""
        require_run_id(run_id)
        if self.ledger.get(run_id) is None:
            # Before the run lock, so a run that doesn't exist gets no lock file.
            raise ValueError("UNKNOWN_RUN")
        # The tag samples of a teardown here are written once both locks are let go.
        with (self.teardown.held_samples(), self.ledger.run_lock(run_id, LOCK_WAIT_SECONDS),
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
        model run that left supervision, judge every settled seeded game left unjudged, then
        import what is pending."""
        # The tag samples of its teardowns are written once the ledger lock is let go.
        with self.teardown.held_samples(), self.ledger.lock(LOCK_WAIT_SECONDS):
            # A live worker whose game can't be read stops recovery before anything ends.
            pool.interrupt(self.ledger, self.clock())
            self.ledger.check_games()
            for record in self.ledger.runs():
                if not record.live:
                    continue
                if record.state == "provisioning":
                    self.abandon_provisioning(record)
                    continue
                game = self.ledger.game_of(record)
                if record.state == "running" and game is not None and not game.ended:
                    game.grace_from = self.clock()
                    self.ledger.save_game(game)
                self.evaluate(record)
            reconcile_inventory(self.ledger, self.provider, self.settings, self.teardown,
                                self.clock)
            games.settle_games(self.ledger, self.clock())
            seal_spend(self.ledger, self.ledger.runs(), self.models)
            # Once every spend is final and no proxy is alive: a judgment a crash, a failed
            # write or a spend file not yet final left out after a worker settled.
            games.judge_settled(self.ledger, self.settings, models=self.models)
        self.home.import_stores()
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            pool.settle(self.ledger, self.clock())

    def abandon_provisioning(self, record):
        """Never adopt a half-made worker: its boot was not observed."""
        return self.resolver.tear_down(record, "restart_while_provisioning")

    def supervise(self):
        """Drain the workers before waiting on any local verification. The idle pass
        catches missed or interrupted imports, including after a controller restart."""
        self.failures = {}
        try:
            if self.queue is not None:
                self.live_imports = LiveImports(self.home, self.queue.key)
            while self.tick():
                self.sleep(self.settings.poll_seconds)
        except BaseException:
            self.abandon()
            raise
        finally:
            with ExitStack() as closing:
                if self.live_imports is not None:
                    closing.callback(self.live_imports.close)
                    self.live_imports = None
                if self.models is not None:
                    self.models.close_all()
                if self.queue is not None:
                    self.queue.close_progress()
        self.home.import_stores()
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            pool.settle(self.ledger, self.clock())
            if self.queue is not None and self.queue.panel is not None:
                from .scores import publish_score_groups

                try:
                    publish_score_groups(self.ledger, self.settings)
                except (OSError, ValueError):
                    # An unavailable grouping must not fail a completed benchmark.
                    # The read-only dashboard can still show each launch separately.
                    pass
        self.queue = None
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
        if self.queue is not None:
            with self.ledger.lock(LOCK_WAIT_SECONDS):
                pool.read(self.ledger, self.queue.key).stop(self.ledger, self.clock(), "ABANDON")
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

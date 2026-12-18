"""One ordered, bounded benchmark queue per launch.

The controller lock has a single owner for the queue's lifetime. Its worker threads and
Stop serialize claims and start fences with the ledger lock. Nothing resumes the cursor
in another process. The interrupted queue and all unclaimed games remain as evidence.
"""

import hashlib
from datetime import timedelta
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from . import games
from .durable import durable_json
from .ledger import GameId, LedgerDamaged, json_files
from .progress import Position, Session
from .seeded import bind, private_dir, private_root, seeded_run
from .settings import Effort, PresetName, Stake


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at: AwareDatetime
    action: str
    worker: GameId | None = None
    game: GameId | None = None
    reason: str | None = None


class Agent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    preset: PresetName
    agent: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    model: str | None = Field(min_length=1, max_length=200)
    effort: Effort | None
    tool_history: Literal["calls"] | None = None
    per_game_cap_usd: float = Field(ge=0)


class Pool(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: list[GameId] = Field(min_length=1)
    workers: list[GameId] = Field(min_length=1)
    state: Literal["binding", "running", "draining", "stopped", "complete"] = "binding"
    history: list[Event] = []
    model_cap_usd: float | None
    cap_scope: Literal["game", "run"] = "game"
    worker_reserve_usd: float
    infrastructure_cap_usd: float | None = Field(default=None, gt=0)
    queue: PresetName | None = None
    stake: Stake | None = None  # Older pools did not record difficulty.
    variants: list[Agent] = []
    request_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    continuation_of: GameId | None = None
    # A redo pool replays failed positions of a stopped run, named by its first game.
    redo_of: GameId | None = None

    @property
    def key(self):
        return self.order[0]

    def record(self, ledger, now, action, worker=None, game=None, reason=None):
        self.history.append(Event(at=now, action=action, worker=worker, game=game, reason=reason))
        self.save(ledger)

    def retry(self, ledger, now, redone):
        """Name the run position each new game redoes, all in one durable write."""
        self.history += retries(now, redone)
        self.save(ledger)

    def save(self, ledger):
        durable_json(location(ledger, self.key), self.model_dump(mode="json"), private=True)

    def stop(self, ledger, now, reason):
        if self.state in ("binding", "running"):
            self.state = "draining"
            self.record(ledger, now, "stop", reason=reason)

    def unclaimed(self):
        taken = {e.game for e in self.history if e.action == "claim"}
        return [name for name in self.order if name not in taken]


def retries(now, redone):
    """A retry event for each new game and the run position it redoes."""
    return [Event(at=now, action="retry", game=name, reason=str(position))
            for name, position in redone]


def worker_ids(first, width):
    # Stable, independent of the private panel, short enough for the SSH socket.
    prefix = hashlib.sha256(first.encode()).hexdigest()[:20]
    return [f"w-{prefix}-{n + 1}" for n in range(width)]


def location(ledger, key):
    return ledger.root / "pools" / f"{key}.json"


def read(ledger, key):
    pool = Pool.model_validate_json(location(ledger, key).read_bytes())
    names = pool.order + pool.workers
    claims = [e.game for e in pool.history if e.action == "claim"]
    if (pool.key != key or not pool.history or len(set(names)) != len(names)
            or claims != pool.order[:len(claims)]
            or (pool.variants and len(pool.order) % len(pool.variants))):
        raise LedgerDamaged("POOL_DAMAGED")
    return pool


def pools(ledger):
    return [read(ledger, path.stem) for path in json_files(ledger.root / "pools")]


def reserved(ledger, names):
    wanted = set(names)
    return any(wanted.intersection(p.order + p.workers) for p in pools(ledger))


def interrupt(ledger, now):
    """Called only with controller and ledger locks. A crash never starts a new game."""
    for pool in pools(ledger):
        if pool.state in ("complete", "stopped"):
            continue
        pool.stop(ledger, now, "CONTROLLER_RESTART")
        # A crash can separate the game write from the worker's list update. Restore
        # only that link, never a start. A claim alone has sent no game to the worker.
        for claim in (event for event in pool.history if event.action == "claim"):
            game = ledger.get_game(claim.game)
            if game is None:
                continue
            worker = ledger.get(claim.worker)
            if (worker is None or worker.pool_id != pool.key or worker.games is None
                    or game.worker_id != worker.run_id or game.batch != pool.key):
                raise LedgerDamaged("POOL_DAMAGED")
            if game.game_id not in worker.games:
                if game.state != "assigned" or game.start_sent_at or (
                        worker.games and not ledger.game_of(worker).ended):
                    raise LedgerDamaged("POOL_DAMAGED")
                worker.games.append(game.game_id)
                ledger.save(worker)
                pool.record(ledger, now, "linked", worker.run_id, game.game_id)


def settle(ledger, now):
    """Account for every worker once and every game separately, including unfinished work."""
    for pool in pools(ledger):
        if pool.state in ("complete", "stopped"):
            continue
        workers = [ledger.get(name) for name in pool.workers]
        if any(w is not None and w.live for w in workers):
            continue
        found = [ledger.get_game(name) for name in pool.order]
        complete = pool.state == "running" and completed_within_budget(pool, found)
        pool.state = "complete" if complete else "stopped"
        pool.record(ledger, now, pool.state)


def closed_charge(spend):
    """The maximum final liability in micro-dollars, including every unpriced response."""
    if not spend or not spend.final or spend.open_usd or spend.reservation_exceeded:
        return None
    return round(spend.measured_usd * 1_000_000) + round(spend.exposure_usd * 1_000_000)


def cleared(spend):
    """Only exact charges qualify for price comparisons."""
    return closed_charge(spend) is not None and not spend.exposure_usd


def completed_within_budget(pool, games):
    charged = 0
    for game in games:
        if (not game or not game.ended or game.result != "succeeded"
                or game.store_import != "imported"):
            return False
        if game.model_run:
            cost = closed_charge(game.model_spend)
            if cost is None or (pool.cap_scope == "game" and game.model_spend.exposure_usd):
                return False
            charged += cost
    return pool.cap_scope == "game" or charged <= round((pool.model_cap_usd or 0) * 1_000_000)


def failed_in_play(game, reason):
    """A worker episode failure whose evidence came home for its import."""
    return reason == "worker_failed:episode" and game.import_pending


def lost_worker(game, reason):
    """No archive to import. The proxy must close and the machine must settle first."""
    return reason == "heartbeat_lost" or (reason == "worker_failed:episode"
                                           and not game.import_pending)


def cut_off(worker, game, reason, settings):
    """A game its worker's deadline ended before its own limit, and not the worker's first:
    a first game's limit is its worker's lifetime by design, and ends it as its own."""
    return (reason == "deadline" and game.start_sent_at is not None
            and games.ids(worker).index(game.game_id) > 0
            and game.deadline == worker.deadline
            and game.deadline < game.start_sent_at + timedelta(hours=settings.max_run_hours))


def retryable(worker, game, reason, settings):
    from .continuation import first_move_attempted, no_result

    if lost_worker(game, reason):
        return (worker.teardown_reason == reason and game.result == reason
                and no_result(game, worker) and bool(game.actions_seen or game.replayed
                                                     or game.replay_failed or game.model_spend.paid_calls))
    if not (game.actions_seen or first_move_attempted(game) or game.replay_failed):
        return False
    return failed_in_play(game, reason) or cut_off(worker, game, reason, settings)


def played_a_game(ledger, worker):
    """Whether any game of the worker was started."""
    started = (ledger.get_game(name) for name in games.ids(worker))
    return any(game is not None and game.start_sent_at is not None for game in started)


def set_up_by(pool, worker_id):
    """The release whose scripts set the worker up, from its setup event; None when no event
    names one, as for a worker a release before these events set up."""
    from .install import SETUP_EVENT

    return next((e.reason for e in reversed(pool.history)
                 if e.action == SETUP_EVENT and e.worker == worker_id), None)


def replacement_fits(pool, workers, settings, now):
    from .gate import exposure_usd

    spent = sum(Decimal(str(exposure_usd(w, settings, now))) for w in workers if w)
    cap = Decimal(str(pool.infrastructure_cap_usd or settings.infrastructure_budget_usd))
    return spent + settings.worker_reservation(1) <= cap


def can_retire(ledger, settings, pool, worker, now):
    """Check the launch gate as it would stand after this one worker leaves."""
    from .gate import launch_refusals

    workers = [ledger.get(name) for name in pool.workers]
    # Keep the retiring worker's full reservation in the cost estimate.
    if not replacement_fits(pool, workers, settings, now):
        return False
    records = ledger.read()
    remaining = [w for w in records.runs if w.run_id != worker.run_id]
    name = worker_ids(pool.key, len(pool.workers) + 1)[-1]
    return (ledger.get(name) is None
            and not launch_refusals(records.model_copy(update={"runs": remaining}), settings, now))


def short_on_time(pool, worker, now):
    """Estimate room for a repeat from this agent's observed start-to-copy times.

    Reserving the full game limit here would disable reuse whenever the worker
    lifetime equals that limit. Leave a first claim and mixed-agent pools alone.
    """
    if not worker.games or len(pool.variants) != 1:
        return False
    left = worker.deadline - now
    starts = {e.game: e.at for e in pool.history if e.action == "start"}
    return any(e.at - starts[e.game] >= left for e in pool.history
               if e.action == "end" and e.reason == "import_pending" and e.game in starts)


def replacements_owed(ledger, pool, workers):
    """Workers of the run that ended after playing a game, less the replacements started."""
    ended = sum(w is not None and not w.live and played_a_game(ledger, w) for w in workers)
    return ended - sum(e.action == "worker" for e in pool.history)


def charged(budget, game):
    """An unknown price may advance only when its full reservation is already committed."""
    if not game.model_run or cleared(game.model_spend):
        return True
    cost = closed_charge(game.model_spend)
    if cost is None or budget is None:
        return False
    with budget.changed:
        return (not budget.reason and budget.games.get(game.game_id) == (cost, 0)
                and budget.committed + budget.pending <= budget.cap)


class Queue:
    """Only the admitting controller has the prepared model and can assign games."""

    def __init__(self, controller, order, workers, choice, shared, seeds, panel):
        self.controller = controller
        self.key = order[0]
        self.panel = panel
        self.budget = panel.budget if panel is not None else None
        self.choice = choice
        self.shared = shared
        self.harness, self.certificate, self.model, pair = shared
        ledger, settings = controller.ledger, controller.settings
        root = private_root(settings, ledger.root)
        self.progress_root = root
        self.progress = {}
        cap = choice.max_batch_cost_usd if panel is None else panel.model_cap
        if panel is None:
            model = self.model[0] if self.model else None
            variants = [Agent(preset="cli", agent=choice.agent,
                              model=model.model if model else None,
                              tool_history=model.tool_history if model else None,
                              effort=model.settings.get("reasoning_effort") if model else None,
                              per_game_cap_usd=choice.max_episode_cost_usd or 0)]
        else:
            variants = panel.variants
        pool = Pool(order=order, workers=workers, model_cap_usd=cap,
                    infrastructure_cap_usd=(settings.infrastructure_budget_usd if panel is None
                                            else float(panel.infrastructure_cap)),
                    cap_scope="run" if self.budget else "game",
                    continuation_of=None if panel is None else panel.continuation_of,
                    redo_of=None if panel is None else panel.redo_of,
                    request_id=None if panel is None else panel.request_id,
                    queue=None if panel is None else panel.queue_name,
                    stake=pair.stake if pair else None,
                    variants=variants,
                    worker_reserve_usd=settings.worst_case_usd)
        now = controller.clock()
        if panel is not None and panel.redo_of:
            # The redo pool's first write already names every position it redoes, so a
            # stop at any later write leaves a whole redo, never one its run can't join.
            pool.history = retries(now, zip(order, panel.positions, strict=True))
        pool.record(ledger, now, "binding")
        # Bind all inputs exactly once, before creating even the first machine.
        for slot, (name, seed) in enumerate(zip(order, seeds, strict=True)):
            if seeded_run(root, name) is not None:
                raise ValueError("RUN_ID_EXISTS")
            bind(root, name, slot, seed, pair if panel is None else panel.pairs[slot])
        pool.state = "running"
        pool.record(ledger, controller.clock(), "admitted")

    def session(self, pool, name):
        """Share a position only with its verified retries in this same single-agent pool."""
        from .retry import live_position

        if not self.budget or len(pool.variants) != 1:
            return None
        slot = live_position(self.controller.ledger, pool, name)
        if slot not in self.progress:
            self.progress[slot] = Position(private_dir(self.progress_root, "progress"))
        return Session(self.progress[slot])

    def close_progress(self):
        for position in self.progress.values():
            position.close()
        self.progress.clear()

    def assign(self, worker):
        """The caller owns the ledger lock and, after creation, the worker lock."""
        ctl = self.controller
        pool = read(ctl.ledger, self.key)
        if worker.run_id not in pool.workers or worker.pool_id != self.key:
            raise LedgerDamaged("POOL_DAMAGED")
        now = ctl.clock()
        if pool.state != "running" or worker.cancel_requested or now >= worker.deadline:
            return None
        waiting = pool.unclaimed()
        if not waiting:
            return None
        if (self.budget and short_on_time(pool, worker, now)
                and can_retire(ctl.ledger, ctl.settings, pool, worker, now)):
            pool.record(ctl.ledger, now, "retire", worker.run_id, reason="short_lease")
            return None
        from .install import scripts_release

        if worker.games and set_up_by(pool, worker.run_id) != scripts_release():
            # Its scripts are another release's, which may not read this one's job. A
            # fresh worker takes the game, with this release's scripts.
            pool.record(ctl.ledger, now, "retire", worker.run_id, reason="release_changed")
            return None
        name = waiting[0]
        if ctl.ledger.get_game(name) is not None:
            raise LedgerDamaged("POOL_DAMAGED")
        from .model_run import DEFAULT_CONFIG

        choice, model, model_run = self.choice, self.model, None
        if self.panel is not None:
            choice, model = self.panel.job(pool.order.index(name))
        if model is not None:
            model_run = ctl.models.prepare(name, choice, *model, budget=self.budget,
                                           progress=self.session(pool, name))
        pool.record(ctl.ledger, now, "claim", worker.run_id, name)
        game = games.assign(
            ctl.ledger, name, worker.run_id, now, batch_id=self.key, harness=self.harness,
            certificate_used=self.certificate, config=None if choice.config == DEFAULT_CONFIG
            else choice.config, model_run=model_run, classification="seeded",
            soul_check=choice.soul_check)
        worker.games.append(name)
        worker.worker_started_at = None
        worker.move("provisioning", now)
        ctl.ledger.save(worker)
        return game

    def advance(self, worker, game, reason):
        ctl = self.controller
        with ctl.ledger.lock(30):
            pool = read(ctl.ledger, self.key)
            pool.record(ctl.ledger, ctl.clock(), "end", worker.run_id, game.game_id, reason)
            # A failed reconstruction is never evidence for another replay. Keep
            # the attempt and its bill, and start the next allowed retry fresh.
            if self.progress and (game.replay_failed or reason == "import_pending"):
                from .retry import live_position

                slot = live_position(ctl.ledger, pool, game.game_id)
                if position := self.progress.pop(slot, None):
                    position.close()
            if self.budget and self.budget.reason:
                pool.stop(ctl.ledger, ctl.clock(), self.budget.reason)
                return False
            if not charged(self.budget, game):
                pool.stop(ctl.ledger, ctl.clock(), "GAME_FAILED")
                return False
            if self.budget and game.model_run and game.ended and retryable(
                    worker, game, reason, ctl.settings):
                # Retire this worker. The other workers can finish untouched games, and a
                # redo of this one, which never goes back to it.
                from .retry import requeue

                requeue(ctl.ledger, ctl.settings, pool, self, game, ctl.clock())
                return False
            if reason != "import_pending":
                pool.stop(ctl.ledger, ctl.clock(), "GAME_FAILED")
                return False
            return self.assign(worker) is not None

    def replenish(self):
        """Start a fresh worker in place of a worker of the running run that ended after
        playing a game, while positions, ordinary or redone, remain unclaimed: one for one,
        under the launch gate and the run's infrastructure cap. A worker that never reached
        a game is not replaced, so a failing boot can't loop. A replacement that can't start
        is tried again on a later pass while another worker of the run is live, and stops
        the run once none is, which then ends with its positions as they stood."""
        from .gate import launch_refusals

        ctl = self.controller
        ledger, settings = ctl.ledger, ctl.settings
        with ctl.teardown.held_samples(), ledger.lock(30):
            pool = read(ledger, self.key)
            workers = [ledger.get(name) for name in pool.workers]
            if (pool.state != "running" or not pool.unclaimed()
                    or replacements_owed(ledger, pool, workers) <= 0):
                return None
            now = ctl.clock()
            name = worker_ids(pool.key, len(pool.workers) + 1)[-1]
            if (not replacement_fits(pool, workers, settings, now) or ledger.get(name) is not None
                    or launch_refusals(ledger.read(), settings, now)):
                if not any(w is not None and w.live for w in workers):
                    pool.stop(ledger, now, "REPLACEMENT_WORKER_REFUSED")
                return None
            pool.workers.append(name)
            pool.record(ledger, now, "worker", worker=name)
            return ctl.create(name, "play", self.choice, self.shared, self.key, pooled=True)

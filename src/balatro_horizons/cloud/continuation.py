"""An operator may finish an untouched suffix in a new pool. Never reopen a stopped one."""

from decimal import Decimal

from balatro_horizons.harness.terminals import VALID_GAME_OUTCOMES

from .homecoming import IMPORT_PENDING
from .ledger import LedgerDamaged
from .model_run import cap_micro_usd
from .model_spend import read_spend, spend_path, totals
from .pool import Agent, closed_charge, pools, read
from .seeded import bound_seed, private_root, seeded_run


def columns(variants):
    # The per-worker limit shrinks with the remaining shared balance.
    return [v.model_dump(exclude={"per_game_cap_usd"}) for v in variants]


def first_move_attempted(game):
    """A paid decision reached the worker's first-action boundary before a commit."""
    return bool(game.worker_status and game.worker_status.boundary == "crossed"
                and game.model_spend and game.model_spend.paid_calls)


def recorded(game, *, for_retry=False):
    """A played episode can consume its position without earning a score."""
    if game.store_import != "imported" or game.results_copy != "copied":
        return False
    if game.result == "succeeded":
        return True
    summary = game.seeded_summary
    zero_move_failure = (for_retry and summary and summary.outcome == "INFRASTRUCTURE_FAILURE"
                         and game.replay_failed)
    return (game.result in ("worker_failed:episode", "episode_incomplete")
            and game.classification == "seeded" and summary is not None
            and summary.evidence == "native"
            and (bool(summary.actions) or (for_retry and first_move_attempted(game)) or zero_move_failure)
            and summary.outcome in VALID_GAME_OUTCOMES | {"INFRASTRUCTURE_FAILURE"})


def matches(prior, queue, stake, variants, count, cap, games):
    """Require an imported prefix, no later start, and exactly the remaining money."""
    cut = len(prior.order) - count
    if (prior.state != "stopped" or prior.request_id or prior.queue != queue or prior.stake != stake
            or any(e.action == "retry" for e in prior.history)
            or prior.cap_scope != "run" or not prior.model_cap_usd or not cap
            or not variants or columns(prior.variants) != columns(variants)
            or not 0 < cut < len(prior.order) or cut % len(variants)):
        return False
    sent = [event.game for event in prior.history if event.action == "start"]
    if len(sent) != cut or set(sent) != set(prior.order[:cut]):
        return False
    balance = cap_micro_usd(prior.model_cap_usd)
    for i, name in enumerate(prior.order):
        game = games.get(name)
        if i >= cut:
            if game and (game.start_sent_at or game.model_spend or not game.ended):
                return False
            continue
        if (not game or not game.start_sent_at or not game.ended or not recorded(game)
                or game.batch != prior.key
                or game.worker_id not in prior.workers):
            return False
        if game.model_run:
            cost = closed_charge(game.model_spend)
            if cost is None:
                return False
            balance -= cost
    return balance == cap_micro_usd(cap)


def eligible(controller, panel, harness, certificate, bindings):
    """Under the admission lock, before any create. Only the operator sees private bindings."""
    from .scores import ScoreArchive

    ledger, settings = controller.ledger, controller.settings
    prior = read(ledger, panel.continuation_of)
    if (not panel.budget or panel.request_id
            or any(p.continuation_of == prior.key for p in pools(ledger))):
        return False
    games = {g.game_id: g for g in ledger.games()}
    archived = ScoreArchive.read(ledger.root).pools
    # A redone position has more attempts than the suffix arithmetic below can see.
    redone = {p.redo_of for p in pools(ledger) if p.redo_of}
    variants = [Agent(**v) for v in panel.variants]
    count, cap = len(panel.seeds), panel.model_cap
    chain = []
    # Each parent must be strictly longer than its child. The first pool must
    # account for the whole panel, even after several interrupted continuations.
    while True:
        size = len(prior.order)
        if (prior.key in archived or prior.key in redone or size > len(bindings)
                or not matches(prior, panel.queue_name, panel.stake, variants, count, cap, games)
                or not same_bindings(settings, ledger, prior, panel, games, harness, certificate,
                                     bindings[-size:], size - count)):
            return False
        chain.append(prior)
        if not prior.continuation_of:
            return size == len(bindings) and infrastructure_fits(ledger, chain, panel, settings)
        count, cap = size, prior.model_cap_usd
        prior = read(ledger, prior.continuation_of)


def infrastructure_fits(ledger, chain, panel, settings):
    """A continuation spends the original run's balance, including every earlier pool."""
    total = settings.worker_reservation(panel.width)
    limit = panel.infrastructure_cap
    for prior in chain:
        if prior.infrastructure_cap_usd is not None:
            limit = min(limit, Decimal(str(prior.infrastructure_cap_usd)))
        for name in prior.workers:
            worker = ledger.get(name)
            if (not worker or worker.pool_id != prior.key or worker.state != "torn_down"
                    or not worker.verified_at or worker.settled_usd is None):
                return False
            total += Decimal(str(worker.settled_usd))
    return total <= limit


def same_bindings(settings, ledger, prior, panel, games, harness, certificate, bindings, cut):
    root = private_root(settings, ledger.root)
    for i, name in enumerate(prior.order):
        bound = seeded_run(root, name)
        if (not bound or bound.run_id != name or bound.slot != i or bound.start_sent != (i < cut)
                or (bound_seed(root, bound.seed_ref), bound.configuration) != bindings[i]):
            return False
        if i < cut:
            game = games[name]
            if ((game.result != "succeeded" and bound.attempt != "played")
                    or game.harness != harness or game.certificate_used != certificate
                    or game.soul_check != panel.choices[i % len(panel.choices)].soul_check):
                return False
            if game.model_run:
                book = read_spend(spend_path(ledger.root, name))
                if not book or book.run_id != name or totals(book) != game.model_spend:
                    return False
        elif bound.attempt == "played" or read_spend(spend_path(ledger.root, name)):
            return False
    return True


def failed_attempt(game):
    return (game and game.ended and game.start_sent_at and game.result != "succeeded"
            and recorded(game, for_retry=True)
            and game.seeded_summary.outcome == "INFRASTRUCTURE_FAILURE"
            and game.model_run and closed_charge(game.model_spend) is not None)


def no_result(game, worker):
    """An attempt that ended with nothing left to import: its worker is gone and settled, its
    charge is closed, and no import ran or is still to run, so no late import can score it."""
    return bool(game and game.ended and game.start_sent_at and game.model_run
                and game.result not in (None, "succeeded", IMPORT_PENDING)
                and game.store_import != "imported" and not game.import_pending
                and closed_charge(game.model_spend) is not None
                and worker and worker.state == "torn_down" and worker.verified_at
                and worker.settled_usd is not None)


def replaceable(game, workers):
    """Whether a redo may take an attempt's position: an imported infrastructure failure, or
    an attempt that ended with no result."""
    return bool(failed_attempt(game) or (game and no_result(game, workers.get(game.worker_id))))


def chains(view):
    """Map each retried position's original game to its later attempts, in order."""
    later, seen = {}, set(view.order)
    for event in view.history:
        if event.action != "retry":
            continue
        pos = event.reason or ""
        if not (pos.isascii() and pos.isdigit() and len(pos) <= 6 and 1 <= int(pos) <= len(view.order)):
            raise LedgerDamaged("POOL_DAMAGED")
        if not event.game or event.game in seen:
            raise LedgerDamaged("POOL_DAMAGED")
        seen.add(event.game)
        later.setdefault(view.order[int(pos) - 1], []).append(event.game)
    return later


def void(view, games, workers, name):
    """Whether an attempt demonstrably never ran, so it can never be a position's result.
    Every one of these must hold: its own pool has closed, no start was ever sent for it, its
    machine isn't live, nothing was charged to it, and nothing was imported for it. Anything
    less certain is not void."""
    named = [i for i, e in enumerate(view.history) if e.game == name]
    if not named or any(view.history[i].action == "start" for i in named):
        return False
    # Pools join in the order they began, and a later one joins only once the one before it
    # has closed, so the attempt's own pool has closed exactly when a closing event follows
    # its first event. Only a pool's settlement writes one.
    if not any(e.action in ("stopped", "complete") for e in view.history[named[0]:]):
        return False
    game = games.get(name)
    if game is None:
        return True
    machine = workers.get(game.worker_id)
    return (not (machine and machine.live) and game.start_sent_at is None
            and game.store_import is None and not game.import_pending
            and game.results_copy is None and game.seeded_summary is None
            and game.episode_summary is None
            and (game.model_spend is None or closed_charge(game.model_spend) == 0))


def effective(view, games, workers):
    """Each retried position's attempts that count, in order: a void attempt never does. A
    position whose later attempts are all void keeps its first."""
    later = {name: [a for a in attempts if not void(view, games, workers, a)]
             for name, attempts in chains(view).items()}
    return {name: attempts for name, attempts in later.items() if attempts}


def scored_attempts(view, games, workers):
    """The attempt each position shows: the first one a redo may not replace, which is a
    result, a pending import or a game still to play; otherwise the last one that counts. A
    void attempt never counts. A redo queued before its original's import is an extra when
    that import finds a real result."""
    later = effective(view, games, workers)
    shown = {}
    for name in view.order:
        tried = [name, *later.get(name, [])]
        shown[name] = next((a for a in tried if not replaceable(games.get(a), workers)), tried[-1])
    return shown


def extras(pool):
    """A live pool's redos, which must be the tail of its queue and never a position."""
    extra = [e.game for e in pool.history if e.action == "retry"]
    count = len(pool.order) - len(extra)
    if count <= 0 or extra != pool.order[count:] or (extra and len(pool.variants) != 1):
        raise LedgerDamaged("POOL_DAMAGED")
    return extra, count


def joined(prior, original, pool, games):
    # A retry is appended to the physical queue, never to the benchmark denominator.
    _, count = extras(pool)
    if (pool.request_id or pool.cap_scope != "run"
            or not matches(prior, pool.queue, pool.stake, pool.variants, count, pool.model_cap_usd, games)
            or set(original.workers).intersection(pool.workers)
            or set(original.order).intersection(pool.order)):
        raise LedgerDamaged("POOL_DAMAGED")
    view = original.model_copy(update={
        "state": pool.state, "history": original.history[:1] + pool.history,
        "order": original.order[:-count] + pool.order[:count],
        "infrastructure_cap_usd": min((n for n in (original.infrastructure_cap_usd,
                                                   pool.infrastructure_cap_usd) if n), default=None),
        "workers": original.workers + pool.workers})
    # The prefix this continuation continues and the tail it plays: together, the joined
    # order. An operator's redo retries the prefix and the live requeue the tail; a retry
    # outside the order has already failed the range check in chains.
    allowed = set(original.order[:-count]) | set(pool.order[:count])
    if any(name not in allowed for name in chains(view)):
        raise LedgerDamaged("POOL_DAMAGED")
    return view


def redone(view, redo):
    """A redo pool plays failed positions of a stopped run again. It adds attempts and
    machines, never positions, and keeps the run's agent, cap, stake and signed request."""
    extra = [e.game for e in redo.history if e.action == "retry"]
    if (view.state not in ("stopped", "complete") or not extra or extra != redo.order
            or redo.continuation_of or redo.request_id != view.request_id
            or (redo.stake, redo.cap_scope) != (view.stake, "run") or len(view.variants) != 1
            or columns(redo.variants) != columns(view.variants)
            or set(view.workers).intersection(redo.workers)
            or set(view.order).intersection(redo.order)):
        raise LedgerDamaged("POOL_DAMAGED")
    live = redo.state not in ("stopped", "complete")
    return view.model_copy(update={
        "state": redo.state if live else view.state, "history": view.history + redo.history,
        "workers": view.workers + redo.workers})


def reports(ledger, games, workers, archived):
    """Validate each physical pool before joining positions for display only."""
    result = {}
    for pool in sorted(pools(ledger), key=lambda p: p.history[0].at):
        for name in pool.order:
            game = games.get(name)
            if game and (game.batch != pool.key or game.worker_id not in pool.workers):
                raise LedgerDamaged("POOL_DAMAGED")
        for name in pool.workers:
            if name in workers and workers[name].pool_id != pool.key:
                raise LedgerDamaged("POOL_DAMAGED")
        retired = pool.key in archived
        if pool.redo_of:
            key = next((k for k, (_, view, _) in result.items() if view.key == pool.redo_of), None)
            if key is None:
                raise LedgerDamaged("POOL_DAMAGED")
            physical, view, hidden = result[key]
            result[key] = (physical, redone(view, pool), hidden or retired)
            continue
        view = pool
        if pool.continuation_of:
            previous = result.pop(pool.continuation_of, None)
            if not previous:
                raise LedgerDamaged("POOL_DAMAGED")
            prior, original, hidden = previous
            view = joined(prior, original, pool, games)
            retired |= hidden
        else:
            _, count = extras(pool)
            view = pool.model_copy(update={"order": pool.order[:count]})
            chains(view)
        result[pool.key] = (pool, view, retired)
    return [(view, retired) for _, view, retired in reversed(result.values())]

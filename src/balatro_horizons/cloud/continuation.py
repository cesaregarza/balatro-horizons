"""An operator may finish an untouched suffix in a new pool. Never reopen a stopped one."""

from decimal import Decimal

from balatro_horizons.harness.terminals import VALID_GAME_OUTCOMES

from .ledger import LedgerDamaged
from .model_run import cap_micro_usd
from .model_spend import read_spend, spend_path, totals
from .pool import Agent, closed_charge, pools, read
from .seeded import bound_seed, private_root, seeded_run


def columns(variants):
    # The per-worker limit shrinks with the remaining shared balance.
    return [v.model_dump(exclude={"per_game_cap_usd"}) for v in variants]


def recorded(game):
    """A played episode can consume its position without earning a score."""
    if game.store_import != "imported" or game.results_copy != "copied":
        return False
    if game.result == "succeeded":
        return True
    summary = game.seeded_summary
    return (game.result in ("worker_failed:episode", "episode_incomplete")
            and game.classification == "seeded" and summary is not None
            and summary.evidence == "native" and bool(summary.actions)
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
    variants = [Agent(**v) for v in panel.variants]
    count, cap = len(panel.seeds), panel.model_cap
    chain = []
    # Each parent must be strictly longer than its child. The first pool must
    # account for the whole panel, even after several interrupted continuations.
    while True:
        size = len(prior.order)
        if (prior.key in archived or size > len(bindings)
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
            and recorded(game) and game.seeded_summary.outcome == "INFRASTRUCTURE_FAILURE"
            and game.model_run and closed_charge(game.model_spend) is not None)


def replacements(view):
    """Map each retried position's original game to its one additional attempt."""
    pairs = {}
    for event in view.history:
        if event.action != "retry":
            continue
        pos = event.reason or ""
        if not (pos.isascii() and pos.isdigit() and len(pos) <= 6 and 1 <= int(pos) <= len(view.order)):
            raise LedgerDamaged("POOL_DAMAGED")
        name = view.order[int(pos) - 1]
        if name in pairs or not event.game:
            raise LedgerDamaged("POOL_DAMAGED")
        pairs[name] = event.game
    return pairs


def joined(prior, original, pool, games):
    # A retry is appended to the physical queue, never to the benchmark denominator.
    extra = [e.game for e in pool.history if e.action == "retry"]
    count = len(pool.order) - len(extra)
    if (pool.request_id or pool.cap_scope != "run" or count <= 0
            or extra != pool.order[count:] or (extra and len(pool.variants) != 1)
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
    for name in replacements(view):
        if name not in original.order[:-count] or not failed_attempt(games.get(name)):
            raise LedgerDamaged("POOL_DAMAGED")
    return view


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
        view = pool
        if pool.continuation_of:
            previous = result.pop(pool.continuation_of, None)
            if not previous:
                raise LedgerDamaged("POOL_DAMAGED")
            prior, original, hidden = previous
            view = joined(prior, original, pool, games)
            retired |= hidden
        elif any(e.action == "retry" for e in pool.history):
            raise LedgerDamaged("POOL_DAMAGED")
        result[pool.key] = (pool, view, retired)
    return [(view, retired) for _, view, retired in reversed(result.values())]

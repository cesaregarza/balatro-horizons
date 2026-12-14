"""Operator-requested replacement of a verified DNF on a live manual queue."""

import secrets

from .continuation import failed_attempt, replacements, reports
from .launch.benchmark import panel_inputs
from .ledger import LedgerBusy
from .model_spend import read_spend, spend_path, totals
from .pool import pools, reserved
from .scores import ScoreArchive
from .seeded import bind, private_root, run_start, seeded_run


def active_queue(ledger, records, created_at):
    try:
        with ledger.controller_lock():
            raise ValueError("NO_LIVE_CONTROLLER")
    except LedgerBusy:
        pass
    games = {g.game_id: g for g in records.games}
    workers = {w.run_id: w for w in records.runs}
    views = reports(ledger, games, workers, ScoreArchive.read(ledger.root).pools)
    selected = [v for v, hidden in views if not hidden and v.state == "running"
                and v.history[0].at.isoformat() == created_at]
    active = [p for p in pools(ledger) if p.state == "running"]
    if len(selected) != 1 or len(active) != 1:
        raise ValueError("BENCHMARK_NOT_RUNNING")
    view, pool = selected[0], active[0]
    if (not pool.continuation_of or pool.request_id or view.request_id
            or len(pool.variants) != 1 or pool.cap_scope != "run" or not pool.model_cap_usd
            or pool.workers != view.workers[-len(pool.workers):]
            or not any(w.live and not w.cancel_requested and w.pool_id == pool.key
                       for w in workers.values())):
        raise ValueError("RETRY_QUEUE_UNAVAILABLE")
    return view, pool, games


def verified_input(ledger, settings, root, pool, games, name, position):
    source = games.get(name)
    first = games.get(pool.key)
    if (name in pool.order or not failed_attempt(source) or not first or not first.start_sent_at
            or source.harness != first.harness or source.certificate_used != first.certificate_used
            or not first.model_run or source.soul_check != first.soul_check):
        raise ValueError("RETRY_REQUIRES_IMPORTED_DNF")
    variant = pool.variants[0]
    for run in (source.model_run, first.model_run):
        if (run.agent, run.model, run.reasoning_effort) != (variant.agent, variant.model, variant.effort):
            raise ValueError("RETRY_AGENT_CHANGED")
    worker = ledger.get(source.worker_id)
    book = read_spend(spend_path(ledger.root, name))
    bound = seeded_run(root, name)
    if (not worker or worker.state != "torn_down" or not worker.verified_at or worker.settled_usd is None
            or not book or book.run_id != name or totals(book) != source.model_spend or not bound
            or not bound.start_sent or bound.attempt != "played"):
        raise ValueError("RETRY_ATTEMPT_UNSETTLED")
    rows, policy, _, _ = panel_inputs(settings, ledger, pool.queue)
    seed, pair = run_start(settings, ledger.root, name)
    if (position > len(rows) or policy != source.soul_check or seed != rows[position - 1]["seed"]
            or not pair or pair.stake != pool.stake
            or pair.deck != rows[position - 1].get("deck", pair.deck)):
        raise ValueError("RETRY_INPUT_CHANGED")
    return seed, pair


def retry_dnf(ledger, settings, created_at, position, now, *, check):
    """Serialize with claim and stop. Never rewrite the first attempt or increase any cap."""
    with ledger.lock(30):
        view, pool, games = active_queue(ledger, ledger.read(), created_at)
        if not 1 <= position <= len(view.order):
            raise ValueError("RETRY_POSITION_INVALID")
        name = view.order[position - 1]
        if name in replacements(view):
            raise ValueError("RETRY_ALREADY_RECORDED")
        root = private_root(settings, ledger.root)
        seed, pair = verified_input(ledger, settings, root, pool, games, name, position)
        if not check:
            new = "r-" + secrets.token_hex(9)
            if (reserved(ledger, [new]) or new in games or ledger.get(new) or seeded_run(root, new)
                    or spend_path(ledger.root, new).exists()):
                raise ValueError("RUN_ID_EXISTS")
            bind(root, new, len(pool.order), seed, pair)
            pool.order.append(new)
            pool.record(ledger, now, "retry", game=new, reason=str(position))
        return {"position": position, "stake": pool.stake, "outcome": "eligible" if check else "queued",
                "ahead": len(pool.unclaimed()) - int(not check), "new_workers": 0}

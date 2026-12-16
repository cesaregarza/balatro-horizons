"""Operator-requested redo of verified infrastructure failures, each in its own position.

A running run takes a redo at the back of its live queue. A stopped run takes its redos in a
pool no wider than the original launch. Each redo replays the failed attempt's exact inputs
and spends only what the run has left.
"""

import secrets
from decimal import Decimal

from .comparison import unpublished
from .continuation import chains, recorded, replaceable, reports, scored_attempts, void
from .launch.benchmark import Panel, certificate_terms, launch_terms, panel_inputs
from .launch.plan import PinnedCheckout
from .ledger import LedgerBusy
from .model_run import cap_micro_usd
from .model_spend import read_spend, spend_path, totals
from .pool import closed_charge, pools, read, reserved
from .scores import ScoreArchive
from .seeded import bind, private_root, run_start, seeded_run


def run_view(ledger, records, created_at):
    """The shown run that started at `created_at`, joined across its pools."""
    games = {g.game_id: g for g in records.games}
    workers = {w.run_id: w for w in records.runs}
    views = reports(ledger, games, workers, ScoreArchive.read(ledger.root).pools)
    selected = [v for v, hidden in views if not hidden and v.history[0].at.isoformat() == created_at]
    if len(selected) != 1:
        raise ValueError("BENCHMARK_NOT_FOUND")
    view = selected[0]
    if len(view.variants) != 1:
        raise ValueError("RETRY_VARIANTS_UNSUPPORTED")
    if view.cap_scope != "run" or not view.model_cap_usd:
        raise ValueError("RETRY_QUEUE_UNAVAILABLE")
    return view, games, workers


def active_queue(ledger, view, workers):
    """The live pool of a running run, while its controller holds the lock."""
    try:
        with ledger.controller_lock():
            raise ValueError("NO_LIVE_CONTROLLER")
    except LedgerBusy:
        pass
    active = [p for p in pools(ledger) if p.state == "running"]
    if len(active) != 1:
        raise ValueError("BENCHMARK_NOT_RUNNING")
    pool = active[0]
    if (not pool.continuation_of or pool.request_id
            or pool.workers != view.workers[-len(pool.workers):]
            or not any(w.live and not w.cancel_requested and w.pool_id == pool.key
                       for w in workers.values())):
        raise ValueError("RETRY_QUEUE_UNAVAILABLE")
    return pool


def last_attempt(view, games, workers, position):
    """The attempt a redo would replace: the one the position shows, which a redo must be
    able to replace once a redo has been tried there."""
    if not 1 <= position <= len(view.order):
        raise ValueError("RETRY_POSITION_INVALID")
    name = view.order[position - 1]
    if name not in chains(view):
        return name
    shown = scored_attempts(view, games, workers)[name]
    game = games.get(shown)
    if not replaceable(game, workers):
        # A queued or scored attempt stands; an ended one is still settling, its import included.
        settling = game and game.ended and game.store_import != "imported"
        raise ValueError("RETRY_ATTEMPT_UNSETTLED" if settling else "RETRY_ALREADY_RECORDED")
    return shown


def same_inputs(settings, ledger, pool, harness, certificate, game, position):
    """The attempt played the position's inputs: the run's harness, certificate and agent,
    and the queue's seed, deck and policy for that position. Needs no import, so a live run
    can check it the moment a game fails."""
    variant, run = pool.variants[0], game.model_run
    if (game.harness != harness or game.certificate_used != certificate or not run
            or (run.agent, run.model, run.reasoning_effort)
            != (variant.agent, variant.model, variant.effort)):
        raise ValueError("RETRY_AGENT_CHANGED")
    bound = seeded_run(private_root(settings, ledger.root), game.game_id)
    rows, policy, _, _ = panel_inputs(settings, ledger, pool.queue)
    seed, pair = run_start(settings, ledger.root, game.game_id)
    if (not bound or not bound.start_sent or position > len(rows) or policy != game.soul_check
            or seed != rows[position - 1]["seed"] or not pair or pair.stake != pool.stake
            or pair.deck != rows[position - 1].get("deck", pair.deck)):
        raise ValueError("RETRY_INPUT_CHANGED")
    return seed, pair


def verified_input(ledger, settings, pool, games, workers, name, position):
    """An operator's redo also needs the attempt settled: imported or ended with no result,
    its worker gone and its spend book matching the ledger."""
    source, first = games.get(name), games.get(pool.key)
    if not replaceable(source, workers) or not first or not first.start_sent_at or not first.model_run:
        raise ValueError("RETRY_REQUIRES_IMPORTED_DNF")
    if first.soul_check != source.soul_check:
        raise ValueError("RETRY_INPUT_CHANGED")
    worker = ledger.get(source.worker_id)
    book = read_spend(spend_path(ledger.root, name))
    bound = seeded_run(private_root(settings, ledger.root), name)
    # A replay rejected before move zero has neither an action nor a paid
    # request. Preserve the unplayed verdict on that specific attempt.
    refused_replay = (source.replay_failed and bound and bound.attempt == "unplayed"
                      and bound.attempt_evidence == "both_marks_absent")
    if (not worker or worker.state != "torn_down" or not worker.verified_at or worker.settled_usd is None
            or not book or book.run_id != name or totals(book) != source.model_spend or not bound
            or (bound.attempt != "played" and not refused_replay)):
        raise ValueError("RETRY_ATTEMPT_UNSETTLED")
    return same_inputs(settings, ledger, pool, first.harness, first.certificate_used, source, position)


def queue_redo(ledger, settings, pool, position, seed, pair, now):
    """Queue a redo of a run position at the back of a live pool: a new game bound to the
    replaced attempt's seed and pair, recorded as a retry of that position."""
    root = private_root(settings, ledger.root)
    new = "r-" + secrets.token_hex(9)
    if (reserved(ledger, [new]) or ledger.get_game(new) or ledger.get(new) or seeded_run(root, new)
            or spend_path(ledger.root, new).exists()):
        raise ValueError("RUN_ID_EXISTS")
    bind(root, new, len(pool.order), seed, pair)
    pool.order.append(new)
    pool.record(ledger, now, "retry", game=new, reason=str(position))
    return new


def positions(pool):
    """How many run positions a pool plays: its queue less the redos at its back."""
    return len(pool.order) - sum(e.action == "retry" for e in pool.history)


def live_position(ledger, pool, name):
    """The run position a game of a live pool plays, numbered as the run shows it. A
    continuation plays the last of the first pool's positions."""
    retried = {e.game: int(e.reason) for e in pool.history if e.action == "retry"}
    if name in retried:
        return retried[name]
    first = pool
    while first.continuation_of:
        first = read(ledger, first.continuation_of)
    return positions(first) - positions(pool) + pool.order.index(name) + 1


def result_stands(ledger, pool, game, position):
    """Whether another attempt at the position already has a real result. The first result
    stands, so no redo there could ever be scored."""
    for name in pool.order:
        other = ledger.get_game(name)
        if (name != game.game_id and other and recorded(other)
                and live_position(ledger, pool, name) == position
                and (other.result == "succeeded"
                     or other.seeded_summary.outcome != "INFRASTRUCTURE_FAILURE")):
            return True
    return False


def requeue(ledger, settings, pool, queue, game, now):
    """Queue a redo of a game that failed in play, before its import, unless its position has
    had its redos. Only a one-agent run can grow its queue. The import decides later whether
    the failure stands or the redo replaces it. A failure whose launch terms differ from the
    live pool's, or can't be read, is refused on the record and the run plays on."""
    if not settings.max_dnf_redos_per_position or len(pool.variants) != 1:
        return None
    position = live_position(ledger, pool, game.game_id)
    if (sum(e.action == "retry" and e.reason == str(position)
            for e in pool.history) >= settings.max_dnf_redos_per_position
            or result_stands(ledger, pool, game, position)):
        return None
    try:
        # The pool's first game shows what the live pool runs with; the failure must match it.
        recorded_terms(pool, [ledger.get_game(pool.key), game])
        seed, pair = same_inputs(settings, ledger, pool, queue.harness, queue.certificate,
                                 game, position)
    except ValueError as refusal:
        pool.record(ledger, now, "requeue_refused", game=game.game_id, reason=str(refusal))
        return None
    return queue_redo(ledger, settings, pool, position, seed, pair, now)


def recorded_terms(pool, games):
    """The launch terms every one of the games recorded, which must be one set: the tool-
    history mode comes from their pool, everything else from each game. A game that lacks a
    term can't show what it ran with, so it refuses."""
    tool_history = pool.variants[0].tool_history
    terms = []
    for game in games:
        run = game and game.model_run
        if run is None or game.harness is None or game.certificate_used is None:
            raise ValueError("REDO_TERMS_UNKNOWN")
        terms.append(launch_terms(game.config, run.agent, run.provider, run.model,
                                  run.reasoning_effort, tool_history, game.harness,
                                  game.certificate_used))
    if any(other != terms[0] for other in terms):
        raise ValueError("REDO_CONFIG_DRIFT")
    return terms[0]


def unused_balance(ledger, view, games):
    """What the run has left: its model cap less every attempt's maximum charge, and its
    infrastructure cap less every settled machine. An unsettled charge refuses."""
    if view.infrastructure_cap_usd is None:
        raise ValueError("RETRY_QUEUE_UNAVAILABLE")
    family = [p for p in pools(ledger) if set(p.workers) <= set(view.workers)]
    if any(p.state not in ("stopped", "complete") for p in family):
        raise ValueError("RETRY_RUN_ACTIVE")
    workers = {name: ledger.get(name) for name in view.workers}
    # A void attempt was never started or charged, and a machine with no record was never
    # created: a pool of only void attempts spent nothing.
    spent = [p for p in family
             if not all(void(view, games, workers, name) for name in p.order)]
    model = cap_micro_usd(view.model_cap_usd)
    for game in (games.get(name) for p in spent for name in p.order):
        # A game that ended unstarted opened no proxy, so nothing could be charged to it.
        if game and game.model_run and (game.start_sent_at or game.model_spend or not game.ended):
            cost = closed_charge(game.model_spend)
            if cost is None:
                raise ValueError("RETRY_ATTEMPT_UNSETTLED")
            model -= cost
    infrastructure = Decimal(str(view.infrastructure_cap_usd))
    for worker in (workers[name] for p in family for name in p.workers
                   if p in spent or workers[name] is not None):
        if (not worker or worker.state != "torn_down" or not worker.verified_at
                or worker.settled_usd is None):
            raise ValueError("RETRY_ATTEMPT_UNSETTLED")
        infrastructure -= Decimal(str(worker.settled_usd))
    return model, infrastructure


def caps(settings, left, model_cap_usd, infrastructure_cap_usd):
    """The redo pool's caps: what the run has left unless the operator asks for less."""
    model_left, infrastructure_left = left
    model = model_left if model_cap_usd is None else cap_micro_usd(model_cap_usd)
    infrastructure = (infrastructure_left if infrastructure_cap_usd is None
                      else Decimal(str(infrastructure_cap_usd)))
    if not 0 < model <= model_left or infrastructure > infrastructure_left:
        raise ValueError("RETRY_OVER_BALANCE")
    if infrastructure < settings.worker_reservation(1):
        raise ValueError("INFRASTRUCTURE_BUDGET")
    return model, infrastructure


def redo_width(ledger, view, settings, infrastructure, positions):
    """Replacement machines and earlier redo pools never increase authorized parallelism."""
    original = read(ledger, view.key)
    replacements = sum(e.action == "worker" for e in original.history)
    authorized = len(original.workers) - replacements
    affordable = int(infrastructure // settings.worker_reservation(1))
    width = min(authorized, len(positions), settings.max_concurrent_workers, affordable)
    if width < 1:
        raise ValueError("INVALID_BENCHMARK_WIDTH")
    return width


def redo_terms(view, ids, model, infrastructure, certificate, width):
    """The redo pool's launch terms, all taken from the stopped run's own pool record."""
    variant = view.variants[0]
    return {"preset": {"name": view.queue}, "run_ids": ids, "request_id": view.request_id,
            "stake": view.stake, "certificate": certificate_terms(certificate),
            "infrastructure": {"budget_usd": float(infrastructure)},
            "benchmark": {"variants": [variant.model_dump(mode="json")
                                       | {"per_game_cap_usd": model / 1_000_000}],
                          "workers": width, "model_cap_usd": model / 1_000_000, "cap_scope": "run"}}


def redo_stopped(ledger, settings, view, games, workers, positions, *, check, start,
                 model_cap_usd=None, infrastructure_cap_usd=None):
    """Replay a stopped run's failures in a new pool, as the controller, to its teardown."""
    with ledger.lock(30):
        unpublished(ledger, view.key)
        sources = [games[last_attempt(view, games, workers, position)] for position in positions]
        inputs = [verified_input(ledger, settings, view, games, workers, source.game_id, position)
                  for source, position in zip(sources, positions, strict=True)]
        pinned = recorded_terms(view, sources)
        model, infrastructure = caps(settings, unused_balance(ledger, view, games),
                                     model_cap_usd, infrastructure_cap_usd)
        width = redo_width(ledger, view, settings, infrastructure, positions)
    summary = {"positions": positions, "stake": view.stake, "new_workers": width}
    if check:
        return summary | {"outcome": "eligible"}
    ids = ["r-" + secrets.token_hex(9) for _ in positions]
    terms = redo_terms(view, ids, model, infrastructure, sources[0].certificate_used, width)
    panel = Panel(settings, ledger, terms,
                  redo={"of": view.key, "positions": positions, "inputs": inputs,
                        "terms": pinned})
    controller = start()
    controller.recover()
    harness = sources[0].harness
    controller.checkout = PinnedCheckout(controller.checkout, {
        "commit": harness.commit, "native_fingerprint": harness.native_fingerprint})
    results = controller.launch_batch(ids, "play", panel.choices[0], workers=width, panel=panel)
    launched = sum(item["outcome"] == "launched" for item in results)
    if not launched:
        refusal = results[0]
        raise ValueError((refusal.get("reasons") or [refusal["outcome"].upper()])[0])
    # A later create can fail after a peer started. Always supervise the live subset.
    controller.supervise()
    return summary | {"outcome": "launched", "new_workers": launched}


def redo_live(ledger, settings, view, games, workers, positions, now, *, check):
    """Serialize with claim and stop. Never rewrite the first attempt or increase any cap.
    Every position is checked before anything is written, and all of them are queued in one
    write, so a request is queued whole or not at all."""
    pool = active_queue(ledger, view, workers)
    unpublished(ledger, view.key)
    root = private_root(settings, ledger.root)
    # The queue's first game shows what the live pool runs with; each redo must match it.
    first = games.get(pool.key)
    if first is None:
        raise ValueError("REDO_TERMS_UNKNOWN")
    running = recorded_terms(pool, [first])
    inputs = []
    for position in positions:
        name = last_attempt(view, games, workers, position)
        if name != view.order[position - 1]:
            raise ValueError("RETRY_ALREADY_RECORDED")
        if name in pool.order:
            raise ValueError("RETRY_REQUIRES_IMPORTED_DNF")
        if recorded_terms(view, [games.get(name)]) != running:
            raise ValueError("REDO_CONFIG_DRIFT")
        inputs.append(verified_input(ledger, settings, pool, games, workers, name, position))
    if check:
        return {"positions": positions, "stake": pool.stake, "outcome": "eligible",
                "ahead": len(pool.unclaimed()), "new_workers": 0}
    new = ["r-" + secrets.token_hex(9) for _ in positions]
    if len(set(new)) != len(new) or any(
            reserved(ledger, [name]) or name in games or ledger.get(name)
            or seeded_run(root, name) or spend_path(ledger.root, name).exists() for name in new):
        raise ValueError("RUN_ID_EXISTS")
    for slot, (name, (seed, pair)) in enumerate(zip(new, inputs, strict=True), len(pool.order)):
        bind(root, name, slot, seed, pair)
    pool.order += new
    pool.retry(ledger, now, zip(new, positions, strict=True))
    # The reply reads back what was written.
    queued = read(ledger, pool.key)
    redone = {e.game: int(e.reason) for e in queued.history if e.action == "retry"}
    return {"positions": [redone[name] for name in new], "stake": queued.stake,
            "outcome": "queued", "ahead": len(queued.unclaimed()) - len(new), "new_workers": 0}


def retry_dnf(ledger, settings, created_at, positions, now, *, check, start=None,
              model_cap_usd=None, infrastructure_cap_usd=None):
    """Redo each named position of the run that started at `created_at`, by its state."""
    if not positions or len(set(positions)) != len(positions):
        raise ValueError("RETRY_POSITION_INVALID")
    view, games, workers = run_view(ledger, ledger.read(), created_at)
    if view.state not in ("stopped", "complete"):
        # A live redo spends from the running pool's own cap, which nothing here changes.
        if (model_cap_usd, infrastructure_cap_usd) != (None, None):
            raise ValueError("RETRY_CAPS_FOR_STOPPED_RUNS")
        with ledger.lock(30):
            view, games, workers = run_view(ledger, ledger.read(), created_at)
            return redo_live(ledger, settings, view, games, workers, positions, now, check=check)
    caps_usd = {"model_cap_usd": model_cap_usd, "infrastructure_cap_usd": infrastructure_cap_usd}
    if check:
        return redo_stopped(ledger, settings, view, games, workers, positions, check=True, start=None,
                            **caps_usd)
    with ledger.controller_lock():
        view, games, workers = run_view(ledger, ledger.read(), created_at)
        return redo_stopped(ledger, settings, view, games, workers, positions, check=False, start=start,
                            **caps_usd)

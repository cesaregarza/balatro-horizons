"""Link a queue that already replayed a stopped run's failures to that run, once.

The queue was started on its own, so nothing ties it to the run. The link is recorded only
when every game passes the checks a new redo would: the attempt it replaces is a settled
infrastructure failure or ended with no result; the agent, harness, certificate, soul check, seed and pair are the
same; each position is replaced once; the queue's caps fit what the run has left; no
earlier queue that replayed the same inputs is still unlinked; and the linked queue joins the
run as every reader would join it. A queue may extend a chain an earlier link made. Any failed
check writes nothing and is named. Seeds and pairs are compared in process only.
"""

from decimal import Decimal

from .continuation import redone, replaced
from .ledger import LedgerDamaged
from .model_run import cap_micro_usd
from .pool import Event, closed_charge, pools
from .retry import last_attempt, run_view, unused_balance, verified_input
from .scores import ScoreArchive
from .seeded import private_root, run_start


def standalone(ledger, created_at):
    """The finished queue that started at `created_at`, linked to nothing yet."""
    every = pools(ledger)
    found = [p for p in every if p.history[0].at.isoformat() == created_at]
    if len(found) != 1:
        raise ValueError("LINK_QUEUE_NOT_FOUND")
    queue = found[0]
    if (queue.continuation_of or queue.redo_of or any(e.action == "retry" for e in queue.history)
            or any(p.continuation_of == queue.key for p in every)
            or queue.key in ScoreArchive.read(ledger.root).pools
            or queue.cap_scope != "run" or not queue.model_cap_usd
            or queue.infrastructure_cap_usd is None):
        raise ValueError("LINK_QUEUE_INVALID")
    if queue.state not in ("stopped", "complete"):
        raise ValueError("LINK_QUEUE_ACTIVE")
    return queue


def same_game(settings, ledger, view, source, game, expected):
    """A queued game played the failed attempt's agent and inputs, and its charge is closed."""
    if (not game or not game.start_sent_at or not game.ended or not game.model_run
            or closed_charge(game.model_spend) is None):
        raise ValueError("LINK_GAME_UNSETTLED")
    variant, run = view.variants[0], game.model_run
    if (run.agent, run.model, run.reasoning_effort) != (variant.agent, variant.model, variant.effort):
        raise ValueError("LINK_AGENT_CHANGED")
    if game.harness != source.harness:
        raise ValueError("LINK_HARNESS_CHANGED")
    if game.certificate_used != source.certificate_used:
        raise ValueError("LINK_CERTIFICATE_CHANGED")
    if game.soul_check != source.soul_check:
        raise ValueError("LINK_SOUL_CHECK_CHANGED")
    if run_start(settings, ledger.root, game.game_id) != expected:
        raise ValueError("LINK_SEED_CHANGED")


def fits(ledger, view, games, queue):
    model_left, infrastructure_left = unused_balance(ledger, view, games)
    if (cap_micro_usd(queue.model_cap_usd) > model_left
            or Decimal(str(queue.infrastructure_cap_usd)) > infrastructure_left):
        raise ValueError("LINK_OVER_BALANCE")


def joins(view, linked, games, workers):
    """The linked queue passes the same join every reader of the run applies, so a link
    that would break those reads is refused before it is written."""
    try:
        replaced(redone(view, linked), games, workers)
    except LedgerDamaged:
        raise ValueError("LINK_QUEUE_INVALID") from None


def in_order(settings, ledger, view, queue, expected):
    """No queue that replayed the same inputs between the run and this one is left unlinked:
    links apply in the order the queues ran, so each extends the chain the one before left."""
    started, ran = view.history[0].at, queue.history[0].at
    for other in pools(ledger):
        if (other.key == queue.key or other.redo_of or set(other.workers) <= set(view.workers)
                or not started < other.history[0].at < ran):
            continue
        for name in other.order:
            try:
                bound = run_start(settings, ledger.root, name)
            except ValueError:
                continue
            if bound in expected:
                raise ValueError("LINK_EARLIER_QUEUE_UNLINKED")


def link_redo(ledger, settings, created_at, queue_created_at, positions, now, *, check):
    """Check every game, then record the link in one write, or write nothing."""
    if not positions or len(set(positions)) != len(positions):
        raise ValueError("RETRY_POSITION_INVALID")
    root = private_root(settings, ledger.root)
    with ledger.lock(30):
        view, games, workers = run_view(ledger, ledger.read(), created_at)
        if view.state not in ("stopped", "complete"):
            raise ValueError("RETRY_RUN_ACTIVE")
        queue = standalone(ledger, queue_created_at)
        if len(queue.order) != len(positions):
            raise ValueError("LINK_POSITIONS_MISMATCH")
        expected = []
        for name, position in zip(queue.order, positions, strict=True):
            source = games[last_attempt(view, games, workers, position)]
            expected.append(verified_input(ledger, settings, root, view, games, workers,
                                           source.game_id, position))
            same_game(settings, ledger, view, source, games.get(name), expected[-1])
        in_order(settings, ledger, view, queue, expected)
        fits(ledger, view, games, queue)
        linked = queue.model_copy(update={"redo_of": view.key, "history": queue.history + [
            Event(at=now, action="retry", game=name, reason=str(position))
            for name, position in zip(queue.order, positions, strict=True)]})
        joins(view, linked, games, workers)
        if not check:
            linked.record(ledger, now, "redo_linked")
    return {"positions": positions, "stake": view.stake,
            "outcome": "eligible" if check else "linked"}

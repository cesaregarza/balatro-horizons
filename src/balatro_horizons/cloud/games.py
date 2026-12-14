"""A game's lifetime on its worker: assigned, started, playing, ended.

The worker's record owns the machine and the money; its game's record owns what the game
plays and what came home. Each is written on its own, so each step names its order and
what a reader makes of a crash between the two writes:

- admission writes the game, then the worker, then sends the create: a game still
  assigned whose worker record never came has no Droplet, and ends refused; any later
  game with no worker record is damage, and held;
- the start writes start_sent_at, under the worker's run lock, before the start is sent:
  from then on the game counts as started, sent or not;
- a game's end is written before its worker's teardown begins: a live worker whose game
  has ended is torn down as `game_ended`;
- a teardown the game did not cause ends the game after its worker settles, with the
  worker's reason: a game whose worker is torn down counts as ended until then.
"""

from datetime import timedelta

from .ledger import REFUSED, GameRecord, LedgerDamaged, never_admitted
from .played import judge_attempt


def assign(ledger, game_id, worker_id, now, **launch):
    """Record a game for its worker, before the worker's own record."""
    game = GameRecord(game_id=game_id, worker_id=worker_id, state="assigned", **launch)
    game.move("assigned", now)
    ledger.save_game(game)
    return game


def start(ledger, settings, worker, game, now):
    """Mark the game started, with its limit, before its start is sent. The caller holds
    the worker's run lock, which a stop takes too."""
    game.start_sent_at = now
    game.deadline = min(now + timedelta(hours=settings.max_run_hours), worker.deadline)
    game.move("started", now)
    ledger.save_game(game)


def playing(ledger, game, now):
    """The worker reported the game's play begun."""
    game.move("playing", now)
    ledger.save_game(game)


def end(ledger, game, result, now):
    """End the game with its result, once; an ended game keeps the result it has."""
    if game.ended:
        return game
    game.result = result
    game.move("ended", now, result)
    ledger.save_game(game)
    return game


def end_unended(ledger, worker, now):
    """End the torn-down worker's game, if it has one not yet ended, by the worker's
    teardown reason: the game went down with its worker. Returns the game, if any."""
    game = ledger.game_of(worker)
    if game is not None and not game.ended:
        end(ledger, game, worker.teardown_reason, now)
    return game


def ids(worker):
    """The IDs of the worker's games; a record in the shape before workers holds its one."""
    return [worker.run_id] if worker.games is None else list(worker.games)


def settle_games(ledger, now):
    """End every game left unended by a crash: one whose worker is torn down, by its
    worker's reason, and one whose admission never finished, as refused. None is judged
    here: its spend may not be sealed yet, and judge_settled judges after a seal. The
    caller holds the ledger lock, which every admission holds from a game's write to its
    worker's, so a game is never caught between the two. Any other game with no worker
    record is damage, which check_games holds: it is left as it is, for the operator."""
    for game in ledger.games():
        if game.ended:
            continue
        worker = ledger.get(game.worker_id)
        if never_admitted(game, worker):
            end(ledger, game, REFUSED, now)
        elif worker is None:
            continue
        elif worker.state == "torn_down" and game.game_id in ids(worker):
            end(ledger, game, worker.teardown_reason, now)


def judge_settled(ledger, settings, runs=None, models=None):
    """Judge each seeded game of a torn-down worker in `runs`, every run by default, that
    is still unjudged, as a crash, a judgment write that failed, or a spend file not yet
    final when its worker settled leaves it. Every seal calls it under its own locks with
    the runs and the model links (`models`) it was given, so the verdict is written whatever
    the sealed file says; a game a link in this process holds, which the seal skipped, is
    skipped too. A judged attempt is never judged again, and nothing here sends anything. A
    torn-down worker whose game file is gone holds nothing, so it is passed over, and so is
    a record in the shape before workers: an earlier release's judgment, or its absence,
    stands."""
    for worker in ledger.runs() if runs is None else runs:
        if worker.state != "torn_down" or worker.games is None:
            continue
        try:
            assigned = ledger.assigned(worker)
        except LedgerDamaged:
            continue
        for game in assigned:
            if models is None or not models.holds(game.game_id):
                judge_attempt(ledger.root, settings, game, sealed=True)

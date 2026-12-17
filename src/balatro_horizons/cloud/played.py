"""Whether a seeded run's attempt crossed the line after which its game is never re-run.

The boundary is the agent's first game action, or for a model run the first request its
proxy forwards upstream, whichever comes first. Each side marks it durably before crossing
it: the worker in a file whose mark every later status carries, the proxy in the spend
file. The attempt is judged once the run's Droplet is verified gone, so the worker is
fenced, and its proxy, if any, closed. A verdict that would rest on a spend file not yet
final waits for a seal, which judges the games it covered once it has sealed. It is
unplayed only on firm evidence: the start was never sent, or the worker's final status
lacks the mark and, for a model run, the proxy's final spend file for this run lacks it
too. Anything else is played: a status that isn't final, a spend file that is missing,
unreadable, not final or another run's. The judgment describes this attempt, never whether
its seed may be used again.

The same settle records what the worker's seed files count as gone on: its final status's
cleanup report when every item in it is deleted or absent, else the verified destruction
that settle follows. Billing is settled by the teardown alone, whatever the report says.
"""

from .ledger import CheckCleanup, LedgerBusy
from .model_spend import read_spend, spend_path
from .seeded import edit_finished, private_root, save_run, seeded_run


def judgment(game, run, spend):
    """This attempt's verdict and what it rests on."""
    if not run.start_sent and game.start_sent_at is not None:
        return "played", "start_evidence_disagrees"
    if not run.start_sent:
        return "unplayed", "start_never_sent"
    status = game.worker_status
    if status is None or status.state not in ("finished", "failed"):
        return "played", "worker_status_not_final"
    if status.boundary is not None:
        return "played", "worker_mark"
    if game.model_run is None:
        return "unplayed", "worker_mark_absent"
    if spend is None or not spend.final or spend.run_id != game.game_id:
        return "played", "spend_not_final"
    if spend.boundary:
        return "played", "proxy_mark"
    return "unplayed", "both_marks_absent"


def files_gone(game):
    """What the seed's files on the worker count as gone on, at a verified teardown. The
    report is the check's, typed: each of its five items is deleted, absent or failed."""
    status = game.worker_status
    if status is None or status.state not in ("finished", "failed"):
        return "destruction_verified"
    report = status.observed.get("check_cleanup")
    if not isinstance(report, CheckCleanup):
        return "destruction_verified"
    if any(value == "failed" for value in report.model_dump().values()):
        return "destruction_verified"
    return "worker_report"


def final_spend_of(ledger_root, game):
    """A model game's spend file, or None when there is none or it can't be read."""
    if game.model_run is None:
        return None
    try:
        return read_spend(spend_path(ledger_root, game.game_id))
    except (OSError, ValueError):
        return None


def judge_attempt(ledger_root, settings, game, sealed=False):
    """Write the verdict, and what the files count as gone on, on a seeded game's private
    record once its worker settled. A verdict resting on a spend file not yet final is
    written only `sealed`, by a seal that covered the game: before that, the seal may yet
    finalize the file into firmer evidence, so the game is left pending. Any fault
    leaves it unjudged too. Pending reads as played; it never fails the teardown that calls
    it."""
    if game is None or game.classification != "seeded":
        return
    try:
        root = private_root(settings, ledger_root)
        run = seeded_run(root, game.game_id)
        if run is None or run.attempt is not None:
            return
        verdict = judgment(game, run, final_spend_of(ledger_root, game))
        if verdict[1] == "spend_not_final" and not sealed:
            return
        with edit_finished(root, game.game_id) as current:
            if current is None or current.attempt is not None or current.seed_ref != run.seed_ref:
                return
            current.attempt, current.attempt_evidence = verdict
            current.files_gone = files_gone(game)
            save_run(root, current)
    except (LedgerBusy, OSError, ValueError):
        return

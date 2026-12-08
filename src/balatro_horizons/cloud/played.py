"""Whether a seeded run's attempt crossed the line after which its game is never re-run.

The boundary is the agent's first game action, or for a model run the first request its
proxy forwards upstream, whichever comes first. Each side marks it durably before crossing
it: the worker in a file whose mark every later status carries, the proxy in the spend
file. The attempt is judged once the run's Droplet is verified gone, so the worker is
fenced, and its proxy, if any, closed. It is unplayed only on firm evidence: the start was
never sent, or the worker's final status lacks the mark and, for a model run, the proxy's
final spend file for this run lacks it too. Anything else is played: a status that isn't
final, a spend file that is missing, unreadable, not final or another run's. The judgment
describes this attempt, never whether its seed may be used again.

The same settle records what the worker's seed files count as gone on: its final status's
cleanup report when every item in it is deleted or absent, else the verified destruction
that settle follows. Billing is settled by the teardown alone, whatever the report says.
"""

from .model_spend import read_spend, spend_path
from .seeded import private_root, save_run, seeded_run


def judgment(record, run, spend):
    """This attempt's verdict and what it rests on."""
    if not run.start_sent:
        return "unplayed", "start_never_sent"
    status = record.worker_status
    if status is None or status.state not in ("finished", "failed"):
        return "played", "worker_status_not_final"
    if status.boundary is not None:
        return "played", "worker_mark"
    if record.model_run is None:
        return "unplayed", "worker_mark_absent"
    if spend is None or not spend.final or spend.run_id != record.run_id:
        return "played", "spend_not_final"
    if spend.boundary:
        return "played", "proxy_mark"
    return "unplayed", "both_marks_absent"


# The cleanup report's items, as the worker names them.
CLEANUP_ITEMS = ("seed", "scratch", "ledger", "lovely_log", "saves")


def files_gone(record):
    """What the seed's files on the worker count as gone on, at a verified teardown."""
    status = record.worker_status
    report = None if status is None else status.observed.get("seed_cleanup")
    clean = (status is not None and status.state in ("finished", "failed")
             and isinstance(report, dict) and set(report) == set(CLEANUP_ITEMS)
             and all(report[item] in ("deleted", "absent") for item in CLEANUP_ITEMS))
    return "worker_report" if clean else "destruction_verified"


def final_spend_of(ledger_root, record):
    """A model run's spend file, or None when there is none or it can't be read."""
    if record.model_run is None:
        return None
    try:
        return read_spend(spend_path(ledger_root, record.run_id))
    except (OSError, ValueError):
        return None


def judge_attempt(ledger_root, settings, record):
    """Write the verdict, and what the files count as gone on, on a settled seeded run's
    private record. Any fault leaves it unjudged, which reads as played; it never fails the
    teardown that calls it."""
    if record.classification != "seeded":
        return
    try:
        root = private_root(settings, ledger_root)
        run = seeded_run(root, record.run_id)
        if run is None or run.attempt is not None:
            return
        run.attempt, run.attempt_evidence = judgment(record, run, final_spend_of(ledger_root,
                                                                                  record))
        run.files_gone = files_gone(record)
        save_run(root, run)
    except (OSError, ValueError):
        return

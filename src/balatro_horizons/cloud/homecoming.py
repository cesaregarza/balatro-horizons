"""What a run brings home: its archive or receipt before its teardown, and a play run's
store import after it.

Where an archive and a store go is read from the run's classification first. An ordinary
run's go under the ledger root. A seeded run's go only under the private root: its partial
and failed copies, the import's hidden directory and the store, which is marked private
before its commit. Its archive's size and SHA256 and its episode stay in its private record;
the ledger keeps only a typed summary, and the run's public facts go in a file of their own
beside it (run_facts). A run with no classification, or a seeded run whose
private root or record can't be read, copies and imports nothing, and nothing falls back to
the ledger root.
"""

from contextlib import ExitStack

from balatro_horizons.harness.opening_check import OUTCOMES
from balatro_horizons.harness.terminals import GAME_TERMINAL_OUTCOMES
from balatro_horizons.storage.journal import Store

from .certificates import store_certificate
from .ledger import LedgerBusy, SeededSummary
from .install import unbound
from .results import copy_evidence, copy_receipt, evidence_path
from .run_facts import record_facts
from .seed_checks import MISSING, store_receipt
from .seeded import bound_seed, private_root, save_run, seeded_run
from .stores import import_store, stores_path, terminal_code

# A finished play run's reason from its teardown until its import ends.
IMPORT_PENDING = "import_pending"
# The reconciler holds the ledger lock while it verifies cleanup, up to the cleanup
# bound for each run it tears down, so the controller waits rather than failing.
LOCK_WAIT_SECONDS = 1800
UNCLASSIFIED = "classification_unavailable"


def finished_reason(record):
    """How a run whose worker finished ends. It succeeds only with what it brought home in
    place: a certify run's checked certificate stored, or, once its import has ended, a play
    run's store imported with an episode that reached a game terminal. Otherwise the reason
    names what is missing, and the record's fields name why. A check run succeeds with a
    receipt stored, which is its outcome."""
    if record.kind == "check":
        return "succeeded" if record.receipt in OUTCOMES else "receipt_not_stored"
    if record.kind == "certify":
        if record.certificate == "stored":
            return "succeeded"
        # Selected, but a power loss may undo the selection: not a success.
        return ("certificate_selection_uncertain" if record.certificate == "selection_uncertain"
                else "certificate_not_stored")
    if record.store_import != "imported":
        return "store_not_imported"
    summary = record.seeded_summary if record.classification == "seeded" else (
        record.episode_summary)
    if summary.outcome not in GAME_TERMINAL_OUTCOMES:
        return "episode_incomplete"
    return "succeeded"


class Unclassified(Exception):
    """The run's artifacts have nowhere they may go."""


def typed_summary(store_root, episode):
    """A seeded run's summary as the ledger may keep it: the outcome and actions its terminal
    summary names, and the ante and round its last observation shows."""
    store = Store(store_root, private=True)
    summary = store.summary(episode) or {}
    progress = {}
    for event in reversed(store.events(episode)):
        if event["type"] == "observation":
            progress = (event["payload"].get("state") or {}).get("progress") or {}
            break

    def count(value):
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return SeededSummary(outcome=terminal_code(summary.get("outcome")),
                         ante=count(progress.get("ante")),
                         rounds=count(progress.get("round_number")),
                         actions=count(summary.get("committed_actions")))


class Homecoming:
    def __init__(self, ledger, link, settings, clock):
        self.ledger = ledger
        self.link = link
        self.settings = settings
        self.clock = clock

    def destination(self, record):
        """The root the run's archive and store go under, and a seeded run's private record.
        Raises Unclassified when the run has no classification, or its private side can't
        be read."""
        if record.classification == "ordinary":
            return self.ledger.root, None
        if record.classification != "seeded":
            raise Unclassified
        try:
            root = private_root(self.settings, self.ledger.root)
            run = seeded_run(root, record.run_id)
        except (OSError, ValueError):
            raise Unclassified from None
        if run is None:
            raise Unclassified
        return root, run

    def copy(self, record, status):
        """Before the teardown, a run brings its archive home once the worker packed it: a
        certify run's evidence, once its battery began, or a play run's episode, once it
        began. A passed battery's certificate is then stored. A copied episode is imported
        after the teardown, whether the worker finished or failed, once it matches the size
        and SHA256 the copy checked, which an ordinary run's record keeps in the worker's
        status and a seeded run's private record keeps. A check run has no archive: it
        brings home its receipt alone, whose outcome the record keeps."""
        if status is not None and record.kind == "check":
            return self.bring_receipt(record, status)
        if status is None or status.evidence_archive is None:
            return
        try:
            root, run = self.destination(record)
            if run is not None:
                # Before the copy, so the private record names what any partial copy is.
                run.archive = unbound(status).evidence_archive
                save_run(root, run)
        except (Unclassified, OSError):
            record.results_copy = UNCLASSIFIED
            return
        record.results_copy = copy_evidence(self.link, record, status.evidence_archive, root,
                                            self.clock)
        if record.results_copy != "copied" or record.kind == "play":
            return
        archive = evidence_path(self.ledger.root, record.run_id)
        if status.state == "finished":
            record.certificate = store_certificate(archive, record,
                                                   self.link.access.bundle.sha256,
                                                   self.ledger.root)

    def bring_receipt(self, record, status):
        """Copy the check's receipt when the worker's status says it wrote one, and keep its
        outcome: the receipt's own, or that it was refused or never came."""
        data = None
        if status.receipt is not None:
            data = copy_receipt(self.link, record, self.clock)
        record.receipt = MISSING if data is None else store_receipt(self.ledger.root, record,
                                                                    data)

    def import_stores(self):
        """Import each pending store outside the ledger lock, so local work never holds up a
        teardown or a run. An import starts only once its run is torn down, verified gone
        and settled, and no run is live: a run still cleaning up may still bill, so it holds
        every import back. One pass at a time imports a ledger's stores; a pass that finds
        another holding the import lock changes nothing."""
        with ExitStack() as held:
            try:
                held.enter_context(self.ledger.import_lock())
            except LedgerBusy:
                return
            # An import that ends directory_sync_failed stays pending, so one try a pass.
            tried = set()
            while (record := self.next_import(tried)) is not None:
                tried.add(record.run_id)
                self.import_run(record)

    def next_import(self, tried):
        """Read under the ledger lock: a torn-down run not yet tried whose import is pending,
        or None once there is none or while any run is live."""
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            runs = self.ledger.runs()
            if any(record.live for record in runs):
                return None
            return next((record for record in runs if record.state == "torn_down"
                         and record.import_pending and record.run_id not in tried), None)

    def import_run(self, record):
        """Import the run's copied archive once it matches the size and SHA256 its record
        keeps, then save how it went over the record as it reads now. An import_pending
        reason becomes the run's result, in a history entry of its own; any other reason
        stands."""
        try:
            fields = self.imported(record)
        except Unclassified:
            fields = {"store_import": UNCLASSIFIED}
        ended_at = self.clock()
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            record = self.ledger.get(record.run_id)
            for name, value in fields.items():
                setattr(record, name, value)
            if record.teardown_reason == IMPORT_PENDING and not record.import_pending:
                record.teardown_reason = finished_reason(record)
                record.move(record.state, ended_at, record.teardown_reason)
            self.ledger.save(record)

    def imported(self, record):
        """The import's outcome as the record's fields: an ordinary run's episode, or a
        seeded run's typed summary, its episode kept in its private record."""
        root, run = self.destination(record)
        synced_before = record.store_import == "directory_sync_failed"
        if run is None:
            kept = record.episode_summary if synced_before else None
            outcome = import_store(evidence_path(root, record.run_id), root, record.run_id,
                                   record.worker_status.evidence_archive, self.clock, kept)
            return dict(zip(("store_import", "episode_summary"), outcome, strict=True))
        if run.archive is None:
            raise Unclassified
        store_import, episode = import_store(
            evidence_path(root, record.run_id), root, record.run_id, run.archive, self.clock,
            run.episode if synced_before else None, private=True)
        if episode is None:
            return {"store_import": store_import}
        try:
            run.episode = episode
            save_run(root, run)
            summary = typed_summary(stores_path(root) / record.run_id, episode.episode_id)
        except Exception:
            # The store is in place, but what the run keeps of it isn't: import again.
            return {"store_import": "directory_sync_failed"}
        # The facts are screened for the run's seed, read from the binding the controller
        # made; a binding that can't be read leaves them unwritten.
        try:
            secrets = (bound_seed(root, run.seed_ref), run.seed_ref)
        except Exception:
            secrets = None
        requested = record.model_run.model if record.model_run is not None else None
        record_facts(self.ledger.root, stores_path(root) / record.run_id, episode.episode_id,
                     record.run_id, secrets, requested, record.soul_check)
        return {"store_import": store_import, "seeded_summary": summary}

"""What a game brings home: its archive or receipt, then a verified store for play.

Where an archive and a store go is read from the run's classification first. An ordinary
run's go under the ledger root. A seeded run's go only under the private root: its partial
and failed copies, the import's hidden directory and the store, which is marked private
before its commit. Its archive's size and SHA256 and its episode stay in its private record;
the ledger keeps only a typed summary, and the run's public facts go in a file of their own
beside it (run_facts). A run with no classification, or a seeded run whose
private root or record can't be read, copies and imports nothing, and nothing falls back to
the ledger root.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

from balatro_horizons.harness.opening_check import OUTCOMES
from balatro_horizons.harness.terminals import GAME_TERMINAL_OUTCOMES, VALID_GAME_OUTCOMES
from balatro_horizons.results.screen import leaks
from balatro_horizons.storage.journal import Store

from .certificates import store_certificate
from .install import unbound
from .ledger import LedgerBusy, SeededSummary
from .results import copy_evidence, copy_receipt, evidence_path
from .run_facts import record_facts
from .seed_checks import MISSING, store_receipt
from .seeded import bound_seed, edit_finished, private_root, save_run, seeded_run
from .stores import import_store, stores_path, terminal_code

# A finished play game's reason until its import ends.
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


class LiveImports:
    """One local verifier for the active pool. The ledger remains the durable queue."""

    def __init__(self, home, pool_id):
        self.home = home
        self.pool_id = pool_id
        self.submitted = set()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="score")

    def offer(self, workers, steps):
        for worker in workers:
            if worker.pool_id != self.pool_id or not worker.games or worker.run_id in steps:
                continue
            # An assignment handed off to its successor has closed its proxy and
            # finished its retry decision. The last one waits for verified teardown.
            ready = worker.games if worker.state == "torn_down" else worker.games[:-1]
            for name in ready:
                if name not in self.submitted:
                    self.submitted.add(name)
                    try:
                        self.executor.submit(self.verify, worker.run_id, name)
                    except RuntimeError:
                        # Thread exhaustion must not stop the active games.
                        logging.getLogger(__name__).warning("Live score verifier unavailable")

    def verify(self, worker_id, name):
        ledger = self.home.ledger
        try:
            with ledger.import_lock():
                game = ledger.get_game(name)
                if (game and game.worker_id == worker_id and game.batch_id == self.pool_id
                        and game.ended and game.classification == "seeded" and game.import_pending):
                    self.home.import_run(game)
        except LedgerBusy:
            pass  # The idle pass picks up any store another importer did not finish.
        except Exception:
            # Never expose archive contents in a traceback or interrupt paid work.
            logging.getLogger(__name__).warning("Live score verification deferred until idle")

    def close(self):
        self.executor.shutdown(wait=True)


def evidence(store, episode, game, seed):
    """A score must belong to the selected native agent, configuration and seed."""
    manifest = store.manifest(episode)
    return manifest_evidence(manifest, game.model_run,
                             lambda: store.manifest(episode, private=True).get("seed") == seed)


def manifest_evidence(manifest, model, seed_matches):
    """The same checks at import and when reading an import predating the evidence field."""
    if manifest.get("evidence_kind") == "SYNTHETIC_TEST":
        return "synthetic"
    agent = model.agent if model else "heuristic"
    if (manifest.get("evidence_kind") != "NATIVE" or manifest.get("agent") != agent
            or manifest.get("evaluation_eligible") is not True or manifest.get("assistance")
            or manifest.get("parent_episode_id") or manifest.get("synthetic_accounting_only")
            or not seed_matches()):
        return "excluded"
    if model:
        try:
            config = manifest["config"]["models"][agent]
            effort = config.get("settings", {}).get("reasoning_effort")
            if (config["model"] != model.model or effort != model.reasoning_effort
                    or config.get("provider", "openai") != model.provider):
                return "excluded"
        except (KeyError, TypeError, AttributeError):
            return "excluded"
    return "native"


# A string that happens to match the format of a terminal code can itself be a seed.
PUBLIC_OUTCOMES = VALID_GAME_OUTCOMES | {
    "INFRASTRUCTURE_FAILURE", "INVALID_EVALUATION", "OPERATOR_ABORT", "CAMPAIGN_INTERRUPTED",
    "SOUL_STOP", "SOUL_CHECK_UNREADABLE"}


def typed_summary(store_root, episode, *, benchmark_game=None, secrets=()):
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

    outcome = terminal_code(summary.get("outcome"))
    result = SeededSummary(outcome=outcome if outcome in PUBLIC_OUTCOMES else None,
                           ante=count(progress.get("ante")),
                           rounds=count(progress.get("round_number")),
                           actions=count(summary.get("committed_actions")))
    if benchmark_game is not None:
        result.evidence = evidence(store, episode, benchmark_game, secrets[0])
    if leaks({"summary": result.model_dump_json().encode()}, secrets):
        raise Unclassified
    return result


class Homecoming:
    def __init__(self, ledger, link, settings, clock):
        self.ledger = ledger
        self.link = link
        self.settings = settings
        self.clock = clock

    def destination(self, game):
        """The root the game's archive and store go under, and a seeded game's private
        record. Raises Unclassified when the game has no classification, or its private side
        can't be read."""
        if game.classification == "ordinary":
            return self.ledger.root, None
        if game.classification != "seeded":
            raise Unclassified
        try:
            root = private_root(self.settings, self.ledger.root)
            run = seeded_run(root, game.game_id)
        except (OSError, ValueError):
            raise Unclassified from None
        if run is None:
            raise Unclassified
        return root, run

    def copy(self, worker, game, status):
        """Before its end, a game brings its archive home from its worker once the worker
        packed it: a certify game's evidence, once its battery began, or a play game's
        episode, once it began. A passed battery's certificate is then stored. A copied
        episode is imported, whether the game finished or failed, once it matches
        the size and SHA256 the copy checked, which an ordinary
        game's record keeps in the worker's status and a seeded game's private record keeps.
        A check game has no archive: it brings home its receipt alone, whose outcome the
        game keeps."""
        if status is not None and game.kind == "check":
            return self.bring_receipt(worker, game, status)
        if status is None or status.evidence_archive is None:
            return
        try:
            root, run = self.destination(game)
            if run is not None:
                # Before the copy, so the private record names what any partial copy is.
                run.archive = unbound(status).evidence_archive
                save_run(root, run)
        except (Unclassified, OSError):
            game.results_copy = UNCLASSIFIED
            return
        game.results_copy = copy_evidence(self.link, worker, game, status.evidence_archive,
                                          root, self.clock)
        if game.results_copy != "copied" or game.kind == "play":
            return
        archive = evidence_path(self.ledger.root, game.game_id)
        if status.state == "finished":
            game.certificate = store_certificate(archive, game, self.link.access.bundle.sha256,
                                                 self.ledger.root)

    def bring_receipt(self, worker, game, status):
        """Copy the check's receipt when the worker's status says it wrote one, and keep its
        outcome: the receipt's own, or that it was refused or never came."""
        data = None
        if status.receipt is not None:
            data = copy_receipt(self.link, worker, game, self.clock)
        game.receipt = MISSING if data is None else store_receipt(self.ledger.root, game, data)

    def import_stores(self):
        """Idle catch-up for all runs. Only the supervising pool may import earlier.
        One pass at a time imports a ledger's stores, outside the ledger lock."""
        with ExitStack() as held:
            try:
                held.enter_context(self.ledger.import_lock())
            except LedgerBusy:
                return
            # An import that ends directory_sync_failed stays pending, so one try a pass.
            tried = set()
            while (game := self.next_import(tried)) is not None:
                tried.add(game.game_id)
                self.import_run(game)

    def next_import(self, tried):
        """Read under the ledger lock: a game not yet tried whose import is pending and whose
        worker is torn down, or None once there is none or while any worker is live."""
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            workers = {record.run_id: record for record in self.ledger.runs()}
            if any(record.live for record in workers.values()):
                return None
            return next((game for game in self.ledger.games()
                         if getattr(workers.get(game.worker_id), "state", None) == "torn_down"
                         and game.import_pending and game.game_id not in tried), None)

    def import_run(self, game):
        """Import the game's copied archive once it matches the size and SHA256 its record
        keeps, then save how it went over the game as it reads now. An import_pending result
        becomes the game's own, in a history entry of its own; any other result stands. The
        worker's record is not written: its teardown reason stays why the worker ended."""
        try:
            fields = self.imported(game)
        except Unclassified:
            fields = {"store_import": UNCLASSIFIED}
        ended_at = self.clock()
        with self.ledger.lock(LOCK_WAIT_SECONDS):
            game = self.ledger.reread(game)
            for name, value in fields.items():
                setattr(game, name, value)
            if game.result == IMPORT_PENDING and not game.import_pending:
                game.result = finished_reason(game)
                game.move(game.state, ended_at, game.result)
            self.ledger.save_game(game)

    def imported(self, game):
        """The import's outcome as the game's fields: an ordinary game's episode, or a
        seeded game's typed summary, its episode kept in its private record."""
        root, run = self.destination(game)
        synced_before = game.store_import == "directory_sync_failed"
        name = game.game_id
        if run is None:
            kept = game.episode_summary if synced_before else None
            outcome = import_store(evidence_path(root, name), root, name,
                                   game.worker_status.evidence_archive, self.clock, kept)
            return dict(zip(("store_import", "episode_summary"), outcome, strict=True))
        if run.archive is None:
            raise Unclassified
        store_import, episode = import_store(
            evidence_path(root, name), root, name, run.archive, self.clock,
            run.episode if synced_before else None, private=True)
        if episode is None:
            return {"store_import": store_import}
        try:
            with edit_finished(root, name) as current:
                if (current is None or current.run_id != name or current.seed_ref != run.seed_ref
                        or current.archive != run.archive):
                    raise Unclassified
                current.episode = episode
                save_run(root, current)
            try:
                secrets = (bound_seed(root, run.seed_ref), run.seed_ref)
            except ValueError:
                # The private import succeeded. Publish no values we cannot screen.
                secrets, summary = None, SeededSummary()
            else:
                worker = self.ledger.get(game.worker_id)
                summary = typed_summary(
                    stores_path(root) / name, episode.episode_id, secrets=secrets,
                    benchmark_game=game if worker and worker.pool_id else None)
        except Unclassified:
            return {"store_import": UNCLASSIFIED}
        except Exception:
            # The store is in place, but what the game keeps of it isn't: import again.
            return {"store_import": "directory_sync_failed"}
        requested = game.model_run.model if game.model_run is not None else None
        record_facts(self.ledger.root, stores_path(root) / name, episode.episode_id,
                     name, secrets, requested, game.soul_check)
        return {"store_import": store_import, "seeded_summary": summary}

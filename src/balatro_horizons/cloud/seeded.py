"""Seeded play runs: full games from the operator's private seeds, and the private root that
holds everything such a run leaves on the controller.

The root is named in the settings and lives outside the data directory and any repository,
owned by the controller's user and open to no one else. A seeded launch is refused as
SEEDED_ROOT_UNSAFE unless it holds. Its marker, written when it is first confirmed, is what
the store and the readers of a bare data directory look for, so it must never be deleted.

The operator's seed file is read once, at admission, before any run record is read. The
seeds are held in memory for the batch's creates and passed to nothing else: not the
choice, a record, a log or an error. Each run's create binds the seed at its position to a
fresh random `seed_ref` in the run's private record. The shared ledger keeps only that the
run is seeded; the ref, the slot, the archive's digest and the episode stay here.
"""

import json
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from balatro_horizons.storage.private import ROOT_MARKER

from .durable import durable_json, ensure_directory
from .ledger import Archive, EpisodeSummary, LaunchPair, exclusive
from .seed_checks import require_private

SEEDED_ROOT_UNSAFE = "SEEDED_ROOT_UNSAFE"


class SeededRun(BaseModel):
    """A seeded run's private record. `attempt` says whether this attempt crossed its
    boundary, once that is judged, and `attempt_evidence` what the judgment rests on."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    seed_ref: str = Field(pattern=r"^[0-9a-f]{32}$")
    slot: int = Field(ge=0)
    # The batch's deck and stake, beside the seed's binding, when the launch chose them.
    configuration: LaunchPair | None = None
    # Written before the worker's start is first sent, so a start whose reply was lost
    # still counts as sent.
    start_sent: bool = False
    attempt: Literal["unplayed", "played"] | None = None
    attempt_evidence: str | None = None
    # The archive the worker reported, kept before its copy, and the episode it imported.
    archive: Archive | None = None
    episode: EpisodeSummary | None = None
    # What the files the seed reached on the worker count as gone on, once settled: the
    # worker's own clean report, or its Droplet's verified destruction. Billing never
    # rests on either; it waits for the verified teardown.
    files_gone: Literal["worker_report", "destruction_verified"] | None = None


def is_seeded(kind, choice):
    return kind == "play" and choice.seed_file is not None


def arithmetic_refusals(settings, kind, choice, size):
    """What refuses a batch of `size` from the settings and the choice alone, before any run
    record is read, ID expanded, harness packed, tunnel opened or provider called: the count
    against the operator's setting and the batch's worst case against the ceiling."""
    reasons = []
    if size > settings.max_concurrent_workers:
        reasons.append("CONCURRENCY_LIMIT")
    if settings.worker_reservation(size) > settings.infrastructure_limit:
        reasons.append("INFRASTRUCTURE_BUDGET")
    return reasons


def seeded_refusals(settings, ledger_root, choice, size):
    """A seeded batch's own refusals, and its seeds when there are none: the private root,
    then the seed file, read here once. A refusal is a code and carries nothing of the file."""
    if choice.slot:
        # Each run takes the slot at its position in the batch.
        return ["SLOT_ONLY_FOR_CHECK"], None
    try:
        private_root(settings, ledger_root)
        seeds = read_seeds(choice.seed_file)
    except ValueError as refusal:
        return [str(refusal)], None
    if len(seeds) < size:
        return ["SEED_FILE_TOO_SHORT"], None
    if len(set(seeds)) < len(seeds):
        return ["SEED_FILE_REPEATS_A_SEED"], None
    return [], seeds[:size]


def read_seeds(file, *, expected=None):
    """The operator's seeds: a private regular file outside any repository, holding
    {"seeds": [...]} of non-empty strings."""
    require_private(file)
    if in_repository(Path(file)):
        raise ValueError("SEED_FILE_IN_REPOSITORY")
    try:
        import hashlib

        data = Path(file).read_bytes()
        if expected and hashlib.sha256(data).hexdigest() != expected:
            raise ValueError
        seeds = json.loads(data)["seeds"]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("SEED_FILE_MALFORMED") from None
    if not isinstance(seeds, list) or not all(isinstance(seed, str) and seed for seed in seeds):
        raise ValueError("SEED_FILE_MALFORMED")
    return seeds


def in_repository(path):
    resolved = path.resolve()
    return any((parent / ".git").exists() for parent in (resolved, *resolved.parents))


def private_root(settings, ledger_root):
    """The settings' private root, resolved to one canonical path and then checked, with its
    marker confirmed, written if it is missing. Raises SEEDED_ROOT_UNSAFE unless every check
    holds."""
    root = safe_root(settings, ledger_root)
    try:
        confirm_marker(root)
    except OSError:
        raise ValueError(SEEDED_ROOT_UNSAFE) from None
    return root


def marked_root(settings, ledger_root):
    """The private root for a reader that must never write: every check, and its marker
    already in place. Raises SEEDED_ROOT_UNSAFE otherwise."""
    root = safe_root(settings, ledger_root)
    if not (root / ROOT_MARKER).is_file():
        raise ValueError(SEEDED_ROOT_UNSAFE)
    return root


def safe_root(settings, ledger_root):
    """The settings' private root, resolved and checked, without reading or writing in it."""
    if settings.seeded_root is None or not settings.seeded_root.is_absolute():
        raise ValueError(SEEDED_ROOT_UNSAFE)
    try:
        root = settings.seeded_root.resolve(strict=True)
        data_dir = Path(ledger_root).resolve().parent
        found = os.lstat(root)
    except OSError:
        raise ValueError(SEEDED_ROOT_UNSAFE) from None
    # Overlap either way is refused: a data directory inside the root would read as private.
    overlaps = root.is_relative_to(data_dir) or data_dir.is_relative_to(root)
    if (overlaps or in_repository(root) or not stat.S_ISDIR(found.st_mode)
            or found.st_uid != os.getuid() or stat.S_IMODE(found.st_mode) != 0o700):
        raise ValueError(SEEDED_ROOT_UNSAFE)
    return root


def confirm_marker(root):
    marker = root / ROOT_MARKER
    if not marker.is_file():
        durable_json(marker, {"private": True}, private=True)


def private_dir(root, name):
    directory = root / name
    ensure_directory(directory)
    directory.chmod(0o700)
    return directory


def bind(root, run_id, slot, seed, configuration=None):
    """Bind the seed to a fresh random reference, owner-only, and write the run's private
    record naming it and the batch's pair, before the run's create is sent."""
    ref = secrets.token_hex(16)
    durable_json(private_dir(root, "refs") / f"{ref}.json", {"seed": seed}, private=True)
    save_run(root, SeededRun(run_id=run_id, seed_ref=ref, slot=slot,
                             configuration=configuration))
    return ref


def save_run(root, run):
    durable_json(private_dir(root, "runs") / f"{run.run_id}.json",
                 run.model_dump(mode="json"), private=True)


@contextmanager
def edit_finished(root, name):
    """Import and teardown can finish in either order. Serialize only their private
    read-modify-writes, never verification, network calls or the next game's step."""
    with exclusive(private_dir(root, "locks") / f"{name}.lock", 30, "RESULT_BUSY"):
        yield seeded_run(root, name)


def mark_start_sent(settings, ledger_root, run_id):
    """Record, before each send of the worker's start, that the start may have reached it."""
    root = private_root(settings, ledger_root)
    run = seeded_run(root, run_id)
    if run is None:
        raise ValueError("SEEDED_RUN_UNKNOWN")
    if not run.start_sent:
        run.start_sent = True
        save_run(root, run)


def run_seed(settings, ledger_root, run_id):
    """The seed bound to a seeded run, read through its private record."""
    return run_start(settings, ledger_root, run_id)[0]


def run_start(settings, ledger_root, run_id):
    """The seed bound to a seeded run and its pair, both read through its private record."""
    root = private_root(settings, ledger_root)
    run = seeded_run(root, run_id)
    if run is None:
        raise ValueError("SEEDED_RUN_UNKNOWN")
    return bound_seed(root, run.seed_ref), run.configuration


def seeded_run(root, run_id):
    """The run's private record, or None when it has none."""
    path = Path(root) / "runs" / f"{run_id}.json"
    if not path.exists():
        return None
    return SeededRun.model_validate_json(path.read_text())


def bound_seed(root, ref):
    """The seed bound to a reference. Fails closed, with a code and nothing of the file."""
    try:
        seed = json.loads((Path(root) / "refs" / f"{ref}.json").read_text())["seed"]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("SEED_REF_UNAVAILABLE") from None
    if not isinstance(seed, str) or not seed:
        raise ValueError("SEED_REF_UNAVAILABLE")
    return seed

"""Copying a run's archive to the controller host, in the tick that ends the run: a certify
run's evidence once its battery has begun, or a play run's episode once it has begun, and
the worker has finished or failed.

The archive streams to a file under the ledger's `results/` directory, capped at 1 GiB,
at 15 minutes and at the time left before the run deadline, and must match the size and
SHA256 in the worker's final status. It is copied only once the file is synced, renamed
into place and its directory synced; if any of those fails, it is `evidence_unsynced` and
the file stays where it got to. The run names how the copy went, and its teardown follows
either way, so a failed copy never delays it.
"""

import hashlib
import os
import uuid
from pathlib import Path

from .durable import ensure_directory, sync_directory, sync_file
from .install import CALL_SECONDS, game_directory, game_identity, identity_of

EVIDENCE_BYTES = 1 << 30
EVIDENCE_SECONDS = 900
# Where the worker packs a run's archive.
EVIDENCE_NAME = "evidence.tar.gz"
CHUNK_BYTES = 1 << 20
# A check run's receipt, which the worker caps at the same size.
RECEIPT_NAME = "receipt.json"
RECEIPT_BYTES = 64 * 1024


def evidence_path(ledger_root, run_id):
    return Path(ledger_root) / "results" / f"{run_id}.tar.gz"


def evidence_command(run_id):
    """The game's own archive. One byte past the cap shows the archive is too large without
    reading the rest. A missing file reads as nothing."""
    path = f"{game_directory(run_id)}/{EVIDENCE_NAME}"
    return f"head -c {EVIDENCE_BYTES + 1} {path} 2>/dev/null || true"


def copy_receipt(link, record, clock):
    """A check run's receipt, read capped, or None when it can't be read in the time left. It
    is only read here, never kept: the caller checks it first."""
    left = (record.deadline - clock()).total_seconds()
    if left <= 0:
        return None
    path = f"{game_directory(record.run_id)}/{RECEIPT_NAME}"
    command = f"head -c {RECEIPT_BYTES + 1} {path} 2>/dev/null || true"
    reply = link.call(record, command, timeout=min(CALL_SECONDS, left))
    return reply.stdout if reply.ok and reply.stdout else None


def copy_evidence(link, record, archive, ledger_root, clock):
    """Stream the run's archive to a file and check it against `archive`, the size and
    SHA256 the worker reported, keeping it owner-only; "copied" once it is durable, or the
    name of what went wrong. An archive packed for another game, assignment or worker is
    never copied as this one's."""
    if identity_of(archive) != game_identity(record.run_id):
        return "evidence_identity_mismatch"
    left = (record.deadline - clock()).total_seconds()
    if left <= 0:
        return "no_time_left"
    path = evidence_path(ledger_root, record.run_id)
    partial = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        ensure_directory(path.parent)
        os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        # A full disk, or a results directory that cannot be made, is named like any other
        # failed copy, so the teardown still follows in this tick.
        return "evidence_unwritable"
    outcome = "evidence_unwritable"
    try:
        reply = link.call(record, evidence_command(record.run_id), stdout=partial,
                          timeout=min(EVIDENCE_SECONDS, left))
        outcome = checked_copy(reply, partial, archive, record, clock)
        if outcome == "copied":
            outcome = made_durable(partial, path)
    except OSError:
        outcome = "evidence_unwritable"
    finally:
        # An unsynced copy stays where it got to; any other failure leaves nothing.
        if outcome != "evidence_unsynced":
            partial.unlink(missing_ok=True)
    return outcome


def made_durable(partial, path):
    """Sync the checked file, rename it into place, then sync its directory: only then is
    it "copied". If any of the three fails, it is "evidence_unsynced"."""
    try:
        sync_file(partial)
        os.replace(partial, path)
        sync_directory(path.parent)
    except OSError:
        return "evidence_unsynced"
    return "copied"


def checked_copy(reply, partial, archive, record, clock):
    """How a streamed copy went: the cap, then the size, then the SHA256 read in chunks."""
    if reply.outcome == "timed_out" and clock() >= record.deadline:
        # Cut off by its cap, the copy is named by the deadline.
        return "no_time_left"
    if not reply.ok:
        return f"ssh_{reply.outcome}"
    size = partial.stat().st_size
    if not size:
        return "evidence_missing"
    if size > EVIDENCE_BYTES:
        return "evidence_too_large"
    if size != archive.bytes:
        return "evidence_mismatch"
    digest = hashlib.sha256()
    with partial.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    return "copied" if digest.hexdigest() == archive.sha256 else "evidence_mismatch"

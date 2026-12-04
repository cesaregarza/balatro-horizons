"""Copying a game's results, or a certify run's evidence, to the controller host, in the
tick that ends the run, once the game has finished or play has failed, or once the
battery has begun and the worker has finished or failed.

Once a move has committed, the worker writes its results file before its final status.
The controller reads it with one SSH call, capped at 1 MiB and at the time left before
the run deadline, and keeps it under the ledger's `results/` directory. A certify run's
evidence archive streams to a file there instead, capped at 1 GiB, at 15 minutes and at
the time left, and must match the size and SHA256 in the worker's final status. The run
names how the copy went, and its teardown follows either way, so a failed copy never
delays it.
"""

import hashlib
import json
import os
import uuid
from pathlib import Path

from .durable import durable_json, ensure_directory, sync_directory
from .install import CALL_SECONDS, WORKER_DIR

RESULTS_BYTES = 1 << 20
# One byte past the cap shows the file is too large without reading the rest. A missing
# file reads as nothing.
RESULTS_COMMAND = f"head -c {RESULTS_BYTES + 1} {WORKER_DIR}/results.json 2>/dev/null || true"
EVIDENCE_BYTES = 1 << 30
EVIDENCE_SECONDS = 900
# Where the worker packs a certify run's evidence.
EVIDENCE_NAME = "evidence.tar.gz"
CHUNK_BYTES = 1 << 20


def results_path(ledger_root, run_id):
    return Path(ledger_root) / "results" / f"{run_id}.json"


def copy_results(link, record, ledger_root, clock):
    """Copy the run's results, owner-only; "copied", or the name of what went wrong."""
    left = (record.deadline - clock()).total_seconds()
    if left <= 0:
        return "no_time_left"
    reply = link.call(record, RESULTS_COMMAND, timeout=min(CALL_SECONDS, left))
    if reply.outcome == "timed_out" and clock() >= record.deadline:
        # Cut off by its cap, the copy is named by the deadline.
        return "no_time_left"
    if not reply.ok:
        return f"ssh_{reply.outcome}"
    if not reply.stdout:
        return "results_missing"
    if len(reply.stdout) > RESULTS_BYTES:
        return "results_too_large"
    try:
        results = json.loads(reply.stdout)
    except (ValueError, RecursionError):
        # A file nested deeper than the parser goes raises RecursionError, not ValueError.
        return "results_malformed"
    if not isinstance(results, dict):
        return "results_malformed"
    try:
        durable_json(results_path(ledger_root, record.run_id), results, private=True)
    except OSError:
        # A full disk, or a results directory that cannot be made, is named like any other
        # failed copy, so the teardown still follows in this tick.
        return "results_unwritable"
    return "copied"


def evidence_path(ledger_root, run_id):
    return Path(ledger_root) / "results" / f"{run_id}.tar.gz"


def evidence_command():
    """Like the results read, one byte past the cap at most; a missing file reads as nothing."""
    return f"head -c {EVIDENCE_BYTES + 1} {WORKER_DIR}/{EVIDENCE_NAME} 2>/dev/null || true"


def copy_evidence(link, record, archive, ledger_root, clock):
    """Stream a certify run's evidence archive to a file and check it against `archive`,
    the size and SHA256 the worker reported, keeping it owner-only; "copied", or the name
    of what went wrong."""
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
    try:
        reply = link.call(record, evidence_command(), stdout=partial,
                          timeout=min(EVIDENCE_SECONDS, left))
        outcome = checked_copy(reply, partial, archive, record, clock)
        if outcome == "copied":
            os.replace(partial, path)
            sync_directory(path.parent)
        return outcome
    except OSError:
        return "evidence_unwritable"
    finally:
        partial.unlink(missing_ok=True)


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

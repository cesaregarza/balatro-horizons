"""The controller's private side of a fixed-seed opening check.

`<data-dir>/seed-checks/` is owner-only and a sibling of the ledger root, never inside it, so
nothing the ledger copies, lists or reports can reach it. Its `refs/` hold, for each check
run, where the operator's seed file is and which slot is meant; its `receipts/` hold the
receipts brought home. The seed is read only to validate it, to push it and to check a
receipt against it, each time into memory alone. A run's record keeps its random `seed_ref`
and the receipt's outcome code, never the seed, its file's digest or the receipt.
"""

import json
import os
import secrets
import stat
from pathlib import Path

from balatro_horizons.harness.opening_check import validate_receipt

from .durable import durable_json

SEED_CHECKS = "seed-checks"
# The record's receipt outcomes beside opening_check.OUTCOMES: the receipt failed the
# controller's own checks, or the worker brought none.
REFUSED, MISSING = "receipt_refused", "receipt_missing"


def seed_checks_root(ledger_root):
    return Path(ledger_root).parent / SEED_CHECKS


def private_child(ledger_root, name):
    """`refs` or `receipts` under the private root, each owner-only."""
    root = seed_checks_root(ledger_root)
    for directory in (root, root / name):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    return root / name


def read_seed(file, slot):
    """The seed at `slot` of the operator's file, which must be a regular file no group or
    other can reach. A refusal is a code and carries nothing of the file."""
    try:
        found = os.stat(file)
    except OSError:
        raise ValueError("SEED_FILE_NOT_PRIVATE") from None
    if not stat.S_ISREG(found.st_mode) or found.st_mode & 0o077:
        raise ValueError("SEED_FILE_NOT_PRIVATE")
    try:
        seed = json.loads(Path(file).read_text())["seeds"][slot]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError("SEED_SLOT_MISSING") from None
    if not isinstance(seed, str) or not seed or slot < 0:
        raise ValueError("SEED_SLOT_MISSING")
    return seed


def make_ref(ledger_root, choice):
    """A fresh random reference to where the seed is, written owner-only. Nothing in it
    derives from the seed or the file, so a record or a log naming it names nothing else."""
    ref = secrets.token_hex(16)
    durable_json(private_child(ledger_root, "refs") / f"{ref}.json",
                 {"file": str(Path(choice.seed_file).absolute()), "slot": choice.slot},
                 private=True)
    return ref


def seed_of(ledger_root, ref):
    """The seed a reference stands for, read again from the operator's file."""
    where = json.loads((seed_checks_root(ledger_root) / "refs" / f"{ref}.json").read_text())
    return read_seed(where["file"], where["slot"])


def store_receipt(ledger_root, record, data):
    """Check the receipt the worker sent against the allowlist and the seed, and keep it
    owner-only under the private root. The outcome it states, or REFUSED when it fails any
    check or can't be kept, in which case nothing is stored."""
    try:
        receipt = validate_receipt(json.loads(data),
                                   seed=seed_of(ledger_root, record.seed_ref))
        durable_json(private_child(ledger_root, "receipts") / f"{record.run_id}.json",
                     receipt, private=True)
    except (ValueError, OSError, KeyError, TypeError):
        return REFUSED
    return receipt["outcome"]

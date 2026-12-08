"""The controller's private side of a fixed-seed opening check.

`<data-dir>/seed-checks/` is owner-only and a sibling of the ledger root, never inside it, so
nothing the ledger copies, lists or reports can reach it. Its `refs/` hold, for each check
run, the seed itself, bound at admission: the operator's file is read there, once, after the
launch's refusal gate, and never again, so editing or deleting it later changes nothing. Its
`receipts/` hold the receipts brought home. The bound seed is read to push it, on every
attempt, and to check a receipt against it. A run's record keeps its random `seed_ref` and
the receipt's outcome code, never the seed, a digest of it or the receipt.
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


def require_private(file):
    """Refuse unless the operator's file is a regular file no group or other can reach."""
    try:
        found = os.stat(file)
    except OSError:
        raise ValueError("SEED_FILE_NOT_PRIVATE") from None
    if not stat.S_ISREG(found.st_mode) or found.st_mode & 0o077:
        raise ValueError("SEED_FILE_NOT_PRIVATE")


def read_seed(file, slot):
    """The seed at `slot` of the operator's file, which must be a regular file no group or
    other can reach. A refusal is a code and carries nothing of the file."""
    require_private(file)
    try:
        seed = json.loads(Path(file).read_text())["seeds"][slot]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        raise ValueError("SEED_SLOT_MISSING") from None
    if not isinstance(seed, str) or not seed or slot < 0:
        raise ValueError("SEED_SLOT_MISSING")
    return seed


def make_ref(ledger_root, choice):
    """Bind the selected seed to a fresh random reference. The operator's file is read here,
    once, at the bind point after the launch's refusal gate (whose own read only validates
    it); the seed value is written owner-only into the reference, and nothing reads the
    operator's file again. Nothing in the reference's name derives from the seed or the
    file, so a record or a log naming it names nothing else. A seed that can no longer be
    read refuses with read_seed's code, before anything is written."""
    seed = read_seed(choice.seed_file, choice.slot)
    ref = secrets.token_hex(16)
    durable_json(private_child(ledger_root, "refs") / f"{ref}.json", {"seed": seed},
                 private=True)
    return ref


class SeedRefUnavailable(ValueError):
    """A run's bound seed is missing, unreadable or malformed."""

    def __init__(self):
        super().__init__("SEED_REF_UNAVAILABLE")


def bound_seed(ledger_root, ref):
    """The seed bound to a reference at admission, the only value a push or a receipt check
    ever uses. Fails closed, with a code and nothing of the file, on any fault."""
    try:
        seed = json.loads((seed_checks_root(ledger_root) / "refs" / f"{ref}.json")
                          .read_text())["seed"]
    except (OSError, ValueError, KeyError, TypeError):
        raise SeedRefUnavailable from None
    if not isinstance(seed, str) or not seed:
        raise SeedRefUnavailable
    return seed


def store_receipt(ledger_root, record, data):
    """Check the receipt the worker sent against the allowlist and the seed, and keep it
    owner-only under the private root. The outcome it states, or REFUSED when it fails any
    check or can't be kept, in which case nothing is stored."""
    try:
        receipt = validate_receipt(json.loads(data),
                                   seed=bound_seed(ledger_root, record.seed_ref))
        durable_json(private_child(ledger_root, "receipts") / f"{record.run_id}.json",
                     receipt, private=True)
    except (ValueError, OSError, KeyError, TypeError):
        return REFUSED
    return receipt["outcome"]

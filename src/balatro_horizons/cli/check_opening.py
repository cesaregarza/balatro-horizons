"""bh check-opening: drive one fixed seed to its first shop and write a private receipt."""

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from balatro_horizons.cli.batch import read_seed
from balatro_horizons.harness.opening_check import (
    check_opening,
    read_check_config,
    validate_receipt,
)

CODE = re.compile(r"[A-Z]+(_[A-Z]+)+")


def configure_parser(parser):
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--seed-file", type=Path)
    parser.add_argument("--slot", type=int, default=0)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    # Left to the top-level option: the check writes no store, so it never reads it.
    parser.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    parser.set_defaults(operation_handler=run)


def run(args):
    seed = None
    try:
        if args.seed_file is None:
            raise ValueError("SEED_CHECK_SEED_FILE_REQUIRED")
        config = read_check_config(args.config)
        seed = read_seed(args)
        receipt = check_opening(config, seed, offline=args.offline)
        write_receipt(args.receipt, validate_receipt(receipt, seed=seed))
        print(json.dumps({"outcome": receipt["outcome"]}))
        return 0
    except (ValueError, OSError, RuntimeError, LookupError) as error:
        # A seed is uppercase too, so only a code shaped like ours, without the seed, is shown.
        code = str(error)
        known = CODE.fullmatch(code) and not (seed and seed in code)
        print(json.dumps({"error": code if known else type(error).__name__}), file=sys.stderr)
        return 1


def write_receipt(path, receipt):
    """Write through a private temp file and a rename, so no partial receipt is ever visible."""
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".receipt-")
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(receipt, handle, sort_keys=True)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise

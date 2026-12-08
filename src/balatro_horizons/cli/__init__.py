"""Command-line entry point assembled from one module per command family."""

import json
import sys

from balatro_horizons.harness.launch_pair import EXIT_CODES as PAIR_EXITS
from balatro_horizons.harness.seeded import EXIT_CODES as SEEDED_EXITS

from .commands import dispatch
from .doctor import doctor
from .parser import build_parser

# `bh run`'s own exits, for a run stopped before play, apart from 0, 1 and the parser's 2.
EXIT_CODES = {**SEEDED_EXITS, **PAIR_EXITS}


def main(argv=None):
    args = build_parser().parse_args(argv)
    if hasattr(args, "operation_handler"):
        # These migrated commands own their text/JSON and nonzero exit codes.
        # Keep their original exception behavior outside the run API's envelope.
        return args.operation_handler(args)
    try:
        result = dispatch(args)
        if result is not None:
            print(json.dumps(result, indent=2))
        if args.command == "doctor":
            return 1 if result["blockers"] else 0
        if isinstance(result, dict) and result.get("reason") in EXIT_CODES:
            return EXIT_CODES[result["reason"]]
        return 0 if not failed_result(result) else 1
    except (ValueError, OSError, RuntimeError) as error:
        print(json.dumps(error_payload(error)), file=sys.stderr)
        return 1


def failed_result(result):
    return isinstance(result, dict) and result.get("outcome") in (
        "INFRASTRUCTURE_FAILURE",
        "INVALID_EVALUATION",
    )


def error_payload(error):
    code = str(error)
    return {"error": code if code.isupper() and len(code) < 100 else type(error).__name__}


__all__ = ["EXIT_CODES", "doctor", "main"]


if __name__ == "__main__":
    raise SystemExit(main())

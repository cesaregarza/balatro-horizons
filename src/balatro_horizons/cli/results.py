"""bh results: a precommitted results plan for seeded cloud runs."""

import json
import re
from pathlib import Path

from balatro_horizons.cloud.settings import DEFAULT_PATH, load_settings


def configure_parser(parser):
    operations = parser.add_subparsers(dest="results_operation", required=True)
    plan = operations.add_parser(
        "plan", help="Fix the conditions, seeds and replicates before any launch")
    plan.add_argument("--conditions", type=Path, required=True,
                      help="YAML file with a `conditions` list")
    seeds = plan.add_mutually_exclusive_group(required=True)
    seeds.add_argument("--panel", type=Path, help="private seed panel file")
    seeds.add_argument("--count", type=int, help="generate this many seeds privately")
    plan.add_argument("--replicates", type=int, required=True)
    plan.add_argument("--cloud-config", type=Path, default=DEFAULT_PATH)
    plan.set_defaults(operation_handler=run_plan)


def run_plan(args):
    from balatro_horizons.results.plan import make_plan, plan_path, read_conditions

    try:
        plan = make_plan(args.data_dir, load_settings(args.cloud_config),
                         read_conditions(args.conditions), args.replicates,
                         panel=args.panel, count=args.count)
    except (OSError, ValueError) as error:
        # A code names the refusal; any other message stays private.
        code = str(error) if re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", str(error)) else (
            "RESULTS_PLAN_FAILED")
        print(json.dumps({"error": code}))
        return 2
    print(json.dumps({"plan_id": plan["plan_id"],
                      "plan": str(plan_path(args.data_dir, plan["plan_id"]))}))
    return 0

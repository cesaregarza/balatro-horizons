"""bh results: a precommitted results plan for seeded cloud runs, and its public report."""

import json
import re
from pathlib import Path

from balatro_horizons.cloud.settings import DEFAULT_PATH, load_settings
from balatro_horizons.config import ROOT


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
    report = operations.add_parser("report", help="Write a plan's public results")
    report.add_argument("plan_id")
    report.add_argument("--output", type=Path,
                        help="default: reports/generated/results/<plan_id>/")
    report.add_argument("--cloud-config", type=Path, default=DEFAULT_PATH)
    report.set_defaults(operation_handler=run_report)
    view = operations.add_parser(
        "view", help="Replace a plan's study view, which the dashboard's Study tab reads")
    view.add_argument("plan_id")
    view.add_argument("--every", type=int, required=True, metavar="SECONDS",
                      help="how often the timer runs this; past twice that the tab says stale")
    view.add_argument("--cloud-config", type=Path, default=DEFAULT_PATH)
    view.set_defaults(operation_handler=run_view)


def refusal(error, fallback):
    """A code names the refusal; any other message stays private."""
    code = str(error) if re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", str(error)) else fallback
    print(json.dumps({"error": code}))
    return 2


def run_plan(args):
    from balatro_horizons.results.plan import make_plan, plan_path, read_conditions

    try:
        plan = make_plan(args.data_dir, load_settings(args.cloud_config),
                         read_conditions(args.conditions), args.replicates,
                         panel=args.panel, count=args.count)
    except (OSError, ValueError) as error:
        return refusal(error, "RESULTS_PLAN_FAILED")
    print(json.dumps({"plan_id": plan["plan_id"],
                      "plan": str(plan_path(args.data_dir, plan["plan_id"]))}))
    return 0


def run_report(args):
    from balatro_horizons.results.report import report
    from balatro_horizons.storage.journal import identifier

    try:
        plan_id = identifier(args.plan_id)
        output = args.output or ROOT / "reports/generated/results" / plan_id
        written = report(args.data_dir, load_settings(args.cloud_config), plan_id, output)
    except (OSError, ValueError) as error:
        return refusal(error, "RESULTS_REPORT_FAILED")
    print(json.dumps({"plan_id": plan_id, "output": str(written)}))
    return 0


def run_view(args):
    from datetime import UTC, datetime

    from balatro_horizons.cloud.durable import ReplacedNotSynced
    from balatro_horizons.results.report import view
    from balatro_horizons.storage.journal import identifier

    try:
        plan_id = identifier(args.plan_id)
        written = view(args.data_dir, load_settings(args.cloud_config), plan_id,
                       datetime.now(UTC), args.every)
    except ReplacedNotSynced:
        # The new view is in place and whole; only its durability is unconfirmed.
        print(json.dumps({"error": "RESULTS_VIEW_NOT_SYNCED"}))
        return 2
    except (OSError, ValueError) as error:
        return refusal(error, "RESULTS_VIEW_FAILED")
    print(json.dumps({"plan_id": plan_id, "view": str(written)}))
    return 0

"""bh cloud: launch, status, cancel and reconcile throwaway Droplet workers."""

import argparse
import json
from pathlib import Path

from balatro_horizons.cloud.access import load_access
from balatro_horizons.cloud.controller import Controller, seal_spend, utc_now
from balatro_horizons.cloud.digitalocean import client_from_environment
from balatro_horizons.cloud.ledger import Ledger, LedgerBusy
from balatro_horizons.cloud.model_run import (
    DEFAULT_AGENT,
    DEFAULT_CONFIG,
    EpisodeChoice,
    ModelLinks,
)
from balatro_horizons.cloud.reconcile import RECONCILE_LOCK_WAIT_SECONDS, reconcile
from balatro_horizons.cloud.settings import ACCESS_PATH, DEFAULT_PATH, load_settings
from balatro_horizons.cloud.ssh import OpenSsh
from balatro_horizons.cloud.status import status_report

PROVIDER_FLAG_HELP = "Required for any call that can reach DigitalOcean and cost money"


def configure_parser(parser):
    parser.description = (
        "Run each game on a throwaway Droplet that is always deleted and verified gone. "
        "Only status works without --allow-provider-calls; the token is read from "
        "DIGITALOCEAN_TOKEN and is never printed or stored. A model run's key is read "
        "from OPENAI_API_KEY, kept on this machine, and never printed or stored."
    )
    operations = parser.add_subparsers(dest="cloud_operation", required=True)
    launch = operations.add_parser("launch", help="Start the controller and launch a batch")
    launch.add_argument("run_ids", nargs="+", metavar="RUN_ID",
                        help="Each run of the batch, on a Droplet of its own; all take the "
                             "options below")
    launch.add_argument("--kind", choices=("play", "certify"), default="play",
                        help="Run one harness episode, or certify the Linux runtime")
    launch.add_argument("--agent", default=DEFAULT_AGENT,
                        help="The episode's agent; any but the heuristic makes a model run")
    launch.add_argument("--config", default=DEFAULT_CONFIG,
                        help="The episode's config, a path inside the harness")
    launch.add_argument("--allow-paid", action="store_true",
                        help="Required for a model run, with both caps")
    launch.add_argument("--max-episode-cost-usd", type=float,
                        help="A model run's episode cap, which its proxy holds it to")
    launch.add_argument("--max-batch-cost-usd", type=float,
                        help="A model batch's cap, at least the episode cap for every run")
    # Only launch reads the private values, so every teardown path works without them.
    launch.add_argument("--access-config", type=Path, default=ACCESS_PATH,
                        help="The private SSH key, firewall and bundle settings")
    operations.add_parser("status", help="Ledger, launch gate and alerts; no provider call")
    cancel = operations.add_parser("cancel", help="Request cancellation; tear down now with the flag")
    cancel.add_argument("run_id")
    operations.add_parser("reconcile", help="Tear down expired runs and orphans, then verify")
    for name, sub in operations.choices.items():
        sub.add_argument("--cloud-config", type=Path, default=DEFAULT_PATH)
        sub.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
        if name != "status":
            sub.add_argument("--allow-provider-calls", action="store_true",
                             help=PROVIDER_FLAG_HELP)
        sub.set_defaults(operation_handler=run, operation_parser=sub)


def run(args):
    try:
        settings = load_settings(args.cloud_config)
        ledger = Ledger(args.data_dir / "cloud")
        operation = args.cloud_operation
        if operation == "status":
            return show_status(ledger, settings)
        if operation == "cancel" and not args.allow_provider_calls:
            # Recording the request needs no provider; the controller acts on it.
            return emit(Controller(ledger, None, settings).cancel(args.run_id))
        if not args.allow_provider_calls:
            return emit({"error": "PROVIDER_CALLS_NOT_ALLOWED"}, 2)
        return OPERATIONS[operation](args, ledger, settings, client_from_environment())
    except (ValueError, OSError, LedgerBusy) as error:
        return emit({"error": error_code(error)}, 1)


def error_code(error):
    code = str(error)
    return code if code.isupper() and len(code) < 100 else type(error).__name__


def launch_command(args, ledger, settings, provider):
    access = load_access(args.access_config)
    transport = OpenSsh()
    controller = Controller(ledger, provider, settings, access=access, transport=transport,
                            models=ModelLinks(ledger.root, transport, access))
    choice = EpisodeChoice(args.agent, args.config, args.allow_paid,
                           args.max_episode_cost_usd, args.max_batch_cost_usd)
    with ledger.controller_lock():
        controller.recover()
        # Each run's line is printed once its outcome is known, before supervision begins.
        results = controller.launch_batch(args.run_ids, args.kind, choice, report=print_line)
        controller.supervise()
    # Any cleanup left unverified, or any other active alert, makes the launch a failure.
    status_code = show_status(ledger, settings)
    ok = all(result["outcome"] in ("launched", "duplicate") for result in results)
    return status_code or (0 if ok else 1)


def print_line(result):
    print(json.dumps(result, sort_keys=True), flush=True)


def cancel_command(args, ledger, settings, provider):
    result = Controller(ledger, provider, settings).cancel(args.run_id, now=True)
    return emit(result | {"model_spend": sealed_spend(ledger)})


def reconcile_command(args, ledger, settings, provider):
    result = reconcile(ledger, provider, settings)
    unverified = [run for run in result["runs"] + result["orphans"]
                  if run["state"] in ("cleanup_unverified", "create_unresolved")]
    present = [item for item in result["unmatched"] if item["state"] == "present"]
    failed = unverified or present or result["orphan_scan"] != "COMPLETE"
    return emit(result | {"model_spend": sealed_spend(ledger)}, 1 if failed else 0)


def sealed_spend(ledger):
    """After a command's own teardown and verification, seal the spend no proxy holds any
    more: take the controller lock without waiting, seal under the ledger lock, and let go.
    When it can't, it returns `skipped` with the error's code, and the run isn't sealed yet:
    its accounting is still pending. While another controller holds the lock, that
    controller's next tick seals it, unless the controller exits first; then, as after any
    other skip, the next reconcile, cancel with the provider flag, or launch's recovery
    does. The seal never fails the command."""
    try:
        with ledger.controller_lock(), ledger.lock(RECONCILE_LOCK_WAIT_SECONDS):
            return seal_spend(ledger, ledger.runs())
    except (ValueError, OSError, LedgerBusy) as error:
        return {"skipped": error_code(error)}


OPERATIONS = {"launch": launch_command, "cancel": cancel_command,
              "reconcile": reconcile_command}


def show_status(ledger, settings):
    report = status_report(ledger, settings, utc_now())
    return emit(report, 1 if report["alerts"] else 0)


def emit(payload, code=0):
    print(json.dumps(payload, indent=2, sort_keys=True))
    return code

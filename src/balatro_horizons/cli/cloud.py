"""bh cloud: launch, status, cancel and reconcile throwaway Droplet workers."""

import argparse
import json
import os
from pathlib import Path

from balatro_horizons.cloud import alert, pool
from balatro_horizons.cloud.access import load_access
from balatro_horizons.cloud.clearance import clear_unmatched
from balatro_horizons.cloud.controller import Controller, seal_spend, utc_now
from balatro_horizons.cloud.digitalocean import client_from_environment
from balatro_horizons.cloud.games import judge_settled
from balatro_horizons.cloud.launch.identity import ledger_refusal, load_deployment, mint_identity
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
        "Run games on bounded workers that are deleted and verified gone. "
        "Nothing calls DigitalOcean without --allow-provider-calls; the token is read from "
        "DIGITALOCEAN_TOKEN and is never printed or stored. A model run's key is read "
        "from OPENAI_API_KEY or ANTHROPIC_API_KEY and stays on this machine. The "
        "phone alert reads BH_ALERT_URL and BH_ALERT_TOKEN, and never prints either."
    )
    operations = parser.add_subparsers(dest="cloud_operation", required=True)
    launch = operations.add_parser("launch", help="Start the controller and launch a batch")
    launch.add_argument("run_ids", nargs="+", metavar="RUN_ID",
                        help="Each game in admission order, sharing the "
                             "options below")
    launch.add_argument("--workers", type=int, help="Reuse this many workers across an "
                        "ordered queue of seed-file games")
    launch.add_argument("--kind", choices=("play", "certify", "check"), default="play",
                        help="Run one harness episode, certify the Linux runtime, or check "
                             "a fixed seed's opening")
    launch.add_argument("--seed-file", type=Path,
                        help="Private seed file for play or check, mode 0600")
    launch.add_argument("--slot", type=int, default=0,
                        help="The seed of --seed-file to check")
    launch.add_argument("--agent", default=DEFAULT_AGENT,
                        help="The episode's agent; any but the heuristic makes a model run")
    launch.add_argument("--config", default=DEFAULT_CONFIG,
                        help="The episode's config, a path inside the harness")
    launch.add_argument("--deck",
                        help="A play batch's deck, from the catalog, in place of the config's")
    launch.add_argument("--stake",
                        help="A play batch's stake, from the catalog, in place of the config's")
    # No `choices`, so an unknown policy is refused by its own code with the batch's others.
    launch.add_argument("--soul-check", metavar="POLICY",
                        help="A seeded play batch's study policy: stop each game on The Soul")
    launch.add_argument("--allow-paid", action="store_true",
                        help="Required for a model run, with both caps")
    launch.add_argument("--max-episode-cost-usd", type=float,
                        help="A model run's episode cap, which its proxy holds it to")
    launch.add_argument("--max-batch-cost-usd", type=float,
                        help="A model batch's cap, at least the episode cap for every run")
    stage = operations.add_parser("stage", help="Cache this release's two archives in private NYC3 Spaces")
    for sub in (launch, stage):
        sub.add_argument("--access-config", type=Path, default=ACCESS_PATH,
                         help="The private SSH key, firewall and bundle settings")
    operations.add_parser("status", help="Ledger, launch gate and alerts; no provider call")
    publish = operations.add_parser("publish-comparison", help="Verify selected results for Scores")
    publish.add_argument("--selection", type=Path, required=True)
    retry = operations.add_parser("retry-dnf", help="Redo imported infrastructure failures in their "
                                  "own positions, within what the run has left")
    retry.add_argument("--ledger-id", required=True)
    retry.add_argument("--created-at", required=True, help="Original benchmark timestamp from status")
    retry.add_argument("--position", type=int, action="append", required=True, dest="positions",
                       help="One-based benchmark position; repeat for each")
    retry.add_argument("--model-cap-usd", type=float,
                       help="A stopped run's redo model cap; at most, and by default, what is left")
    retry.add_argument("--infrastructure-cap-usd", type=float,
                       help="A stopped run's redo machine cap; at most, and by default, what is left")
    retry.add_argument("--access-config", type=Path, default=ACCESS_PATH,
                       help="The private SSH key, firewall and bundle settings, for a stopped run")
    intent = retry.add_mutually_exclusive_group(required=True)
    intent.add_argument("--check", action="store_true")
    intent.add_argument("--allow-paid", action="store_true")
    link = operations.add_parser("link-redo", help="Record, once, that a finished queue replayed "
                                 "a stopped run's failures, if every game passes the redo checks")
    link.add_argument("--ledger-id", required=True)
    link.add_argument("--created-at", required=True, help="The stopped run's timestamp from status")
    link.add_argument("--queue-created-at", required=True, help="The queue's timestamp from status")
    link.add_argument("--position", type=int, action="append", required=True, dest="positions",
                      help="The run position each queued game replaced, in queue order")
    link_intent = link.add_mutually_exclusive_group(required=True)
    link_intent.add_argument("--check", action="store_true")
    link_intent.add_argument("--record", action="store_true")
    cancel = operations.add_parser("cancel", help="Request cancellation; tear down now with the flag")
    cancel.add_argument("run_id")
    reconciler = operations.add_parser(
        "reconcile", help="Tear down expired runs and orphans, then verify")
    reconciler.add_argument("--ledger-id",
                            help="Refuse unless the data directory's ledger has this ID")
    clearing = operations.add_parser(
        "clear-unmatched",
        help="Clear one unmatched watch on a completed destroy, a 404 and no owner-tag listing")
    clearing.add_argument("droplet_id", type=int, metavar="DROPLET_ID")
    clearing.add_argument("--reason", required=True,
                          help="Why the Droplet is known gone; kept in the clearance record")
    operations.add_parser("mint-identity",
                          help="Give the ledger its identity, once; prints its ledger ID")
    for name, sub in operations.choices.items():
        sub.add_argument("--cloud-config", type=Path, default=DEFAULT_PATH)
        sub.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
        if name not in ("status", "mint-identity", "link-redo", "publish-comparison"):
            sub.add_argument("--allow-provider-calls", action="store_true",
                             help=PROVIDER_FLAG_HELP)
        sub.set_defaults(operation_handler=run, operation_parser=sub)
    # These two read every path from the deployment file the deploy writes.
    launcher = operations.add_parser(
        "launcher", help="Act on the dashboard's launch requests; run by its user service")
    launcher.add_argument("--allow-provider-calls", action="store_true", help=PROVIDER_FLAG_HELP)
    launcher.add_argument("--check", action="store_true",
                          help="Check the ledger's identity only, and print its ledger ID")
    enroll = operations.add_parser(
        "owner-enroll", help="Enroll the owner's passkey, in person, with the dashboard stopped")
    for sub in (launcher, enroll):
        sub.add_argument("--deployment", type=Path, required=True)
        sub.set_defaults(operation_handler=run_deployed, operation_parser=sub)
    sender = operations.add_parser(
        "alert", help="Post the active alerts to the phone when they change; run by its timer")
    # No default: a pass without the controller's settings sends CLOUD_SETTINGS_UNBOUND
    # rather than reading the checked-in file.
    sender.add_argument("--cloud-config", type=Path)
    sender.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
    sender.add_argument("--ledger-id", required=True,
                        help="The ledger the alerts must come from; any other is an alert")
    sender.set_defaults(operation_handler=run_alert, operation_parser=sender)


def run(args):
    try:
        settings = load_settings(args.cloud_config)
        ledger = Ledger(args.data_dir / "cloud")
        operation = args.cloud_operation
        if operation == "status":
            return show_status(ledger, settings)
        if operation == "publish-comparison":
            from balatro_horizons.cloud.durable import durable_json
            from balatro_horizons.cloud.scores import prepare_comparison

            try:
                proof = prepare_comparison(ledger, settings, args.selection)
                durable_json(ledger.root / "score-comparison.json", proof.model_dump(), private=True)
            except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
                return emit({"error": "SCORE_COMPARISON_UNVERIFIED"}, 1)
            return emit({"columns": len(proof.columns), "positions": len(proof.columns[0])})
        if operation == "mint-identity":
            identity = mint_identity(ledger.root, settings.controller_id, utc_now())
            return emit({"ledger_id": identity.ledger_id})
        if operation == "cancel" and not args.allow_provider_calls:
            # Recording the request needs no provider; the controller acts on it.
            return emit(Controller(ledger, None, settings).cancel(args.run_id))
        if operation in ("reconcile", "retry-dnf", "link-redo") and args.ledger_id is not None:
            # Pointed at another ledger, or given another controller's settings, a reconcile
            # would read the runs it can't see as orphans and delete their Droplets. The check
            # reads only the identity file.
            refusal = ledger_refusal(ledger.root, args.ledger_id, settings.controller_id)
            if refusal:
                return emit({"error": refusal}, 2)
        if operation == "link-redo":
            from balatro_horizons.cloud.redo_link import link_redo

            return emit(link_redo(ledger, settings, args.created_at, args.queue_created_at,
                                  args.positions, utc_now(), check=args.check))
        if operation == "retry-dnf":
            from balatro_horizons.cloud.retry import retry_dnf

            if not args.check and not (args.allow_provider_calls and args.allow_paid):
                return emit({"error": "PROVIDER_CALLS_NOT_ALLOWED"}, 2)
            def start():
                return launch_controller(ledger, client_from_environment(), settings,
                                         load_access(args.access_config))

            return emit(retry_dnf(ledger, settings, args.created_at, args.positions, utc_now(),
                                  check=args.check, start=start, model_cap_usd=args.model_cap_usd,
                                  infrastructure_cap_usd=args.infrastructure_cap_usd))
        if not args.allow_provider_calls:
            return emit({"error": "PROVIDER_CALLS_NOT_ALLOWED"}, 2)
        if operation == "stage":
            from balatro_horizons.cloud import spaces

            if settings.region != spaces.REGION:
                return emit({"error": "SPACES_REGION_MISMATCH"}, 2)
            return emit(spaces.stage(load_access(args.access_config).bundle))
        return OPERATIONS[operation](args, ledger, settings, client_from_environment())
    except (ValueError, OSError, LedgerBusy) as error:
        return emit({"error": error_code(error)}, 1)


def error_code(error):
    code = str(error)
    return code if code.isupper() and len(code) < 100 else type(error).__name__


def run_deployed(args):
    """The launcher and the enrollment ceremony. Each reads the names in this module when it
    calls them, as `bh cloud launch` does, so both build what the command line builds."""
    from balatro_horizons.cloud.launch.enroll import enroll
    from balatro_horizons.cloud.launch.launcher import Launcher

    try:
        deployment = load_deployment(args.deployment)
    except ValueError as error:
        return emit({"error": error_code(error)}, 1)
    if args.cloud_operation == "owner-enroll":
        return enroll(deployment, clock=lambda: utc_now())
    launcher = Launcher(
        deployment, provider_calls=args.allow_provider_calls,
        client=lambda: client_from_environment(),
        controller=lambda *arguments: launch_controller(*arguments),
        load_access=lambda path: load_access(path), clock=lambda: utc_now())
    return launcher.check() if args.check else launcher.start()


def run_alert(args):
    """One pass of the phone alert. The URL and the token are read from the environment here
    and never printed; the pass makes no provider call."""
    url = os.environ.get(alert.URL_VARIABLE)
    token = os.environ.get(alert.TOKEN_VARIABLE)
    refusal = alert.input_refusal(url, token)
    if refusal:
        return emit({"error": refusal}, 2)
    result, code = alert.alert_pass(args.data_dir, args.cloud_config, args.ledger_id, url,
                                    token, utc_now())
    return emit(result, code)


def launch_controller(ledger, provider, settings, access):
    """The controller a batch runs with, from the command line or the launcher: SSH through
    OpenSSH, and the model runs' links held in this process."""
    transport = OpenSsh()
    return Controller(ledger, provider, settings, access=access, transport=transport,
                      models=ModelLinks(ledger.root, transport, access))


def launch_command(args, ledger, settings, provider):
    controller = launch_controller(ledger, provider, settings, load_access(args.access_config))
    choice = EpisodeChoice(args.agent, args.config, args.allow_paid,
                           args.max_episode_cost_usd, args.max_batch_cost_usd,
                           args.seed_file, args.slot, args.deck, args.stake, args.soul_check)
    with ledger.controller_lock():
        controller.recover()
        # Each run's line is printed once its outcome is known, before supervision begins.
        options = {} if args.workers is None else {"workers": args.workers}
        results = controller.launch_batch(args.run_ids, args.kind, choice,
                                          report=print_line, **options)
        controller.supervise()
    # Any cleanup left unverified, or any other active alert, makes the launch a failure.
    status_code = show_status(ledger, settings)
    ok = all(result["outcome"] in ("launched", "duplicate") for result in results)
    if ok and args.workers is not None:
        ok = pool.read(ledger, args.run_ids[0]).state == "complete"
    return status_code or (0 if ok else 1)


def print_line(result):
    print(json.dumps(result, sort_keys=True), flush=True)


def cancel_command(args, ledger, settings, provider):
    result = Controller(ledger, provider, settings).cancel(args.run_id, now=True)
    return emit(result | {"model_spend": sealed_spend(ledger, settings)})


def reconcile_command(args, ledger, settings, provider):
    result = reconcile(ledger, provider, settings)
    unverified = [run for run in result["runs"] + result["orphans"]
                  if run["state"] in ("cleanup_unverified", "create_unresolved")]
    present = [item for item in result["unmatched"] if item["state"] == "present"]
    failed = unverified or present or result["orphan_scan"] != "COMPLETE"
    return emit(result | {"model_spend": sealed_spend(ledger, settings)}, 1 if failed else 0)


def sealed_spend(ledger, settings):
    """After a command's own teardown and verification, seal the spend no proxy holds any
    more: take the controller lock without waiting, seal under the ledger lock, judge the
    settled games that seal covered, and let go. When it can't, it returns `skipped` with
    the error's code, and the run isn't sealed or judged yet: its accounting is still
    pending. While another controller holds the lock, that controller's next tick seals it,
    unless the controller exits first; then, as after any other skip, the next reconcile,
    cancel, or launch's recovery does. The seal never fails the command."""
    try:
        with ledger.controller_lock(), ledger.lock(RECONCILE_LOCK_WAIT_SECONDS):
            runs = ledger.runs()
            sealed = seal_spend(ledger, runs)
            judge_settled(ledger, settings, runs)
            return sealed
    except (ValueError, OSError, LedgerBusy) as error:
        return {"skipped": error_code(error)}


def clear_command(args, ledger, settings, provider):
    return emit(clear_unmatched(ledger, provider, settings, args.droplet_id, args.reason))


OPERATIONS = {"launch": launch_command, "cancel": cancel_command,
              "reconcile": reconcile_command, "clear-unmatched": clear_command}


def show_status(ledger, settings):
    report = status_report(ledger, settings, utc_now())
    return emit(report, 1 if report["alerts"] else 0)


def emit(payload, code=0):
    print(json.dumps(payload, indent=2, sort_keys=True))
    return code

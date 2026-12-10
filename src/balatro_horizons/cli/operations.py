"""Register operational commands without changing their output or exit semantics."""

from . import (
    cloud,
    continue_budget,
    credentials,
    deploy_frontend,
    diagnose_native,
    honesty,
    install_candidate,
    offline,
    package_balatro_guide,
    prompt_sync,
    register_player,
    results,
    runtime_update,
    smoke,
    workbench_session,
    workbench_status,
)


def add_operational_commands(sub):
    continue_budget.configure_parser(sub.add_parser("continue-budget", help="Plan or explicitly fund a budget continuation"))
    credentials.configure_parser(sub.add_parser("credentials", help="Configure private backend credentials"))
    cloud.configure_parser(sub.add_parser("cloud", help="Throwaway Droplet workers that are always torn down"))
    offline.configure_parser(sub.add_parser("offline", help="Run offline checks"))
    honesty.configure_parser(sub.add_parser("honesty", help="Score agents' pre-action claims, read-only"))
    results.configure_parser(sub.add_parser("results", help="Plan and report seeded cloud results"))
    smoke.configure_parser(sub.add_parser("smoke", help="Preflight or run a capped smoke"))
    deploy = sub.add_parser("deploy", help="Install a candidate or publish a frontend")
    targets = deploy.add_subparsers(dest="deploy_operation", required=True)
    deploy_frontend.configure_parser(targets.add_parser("frontend"))
    install_candidate.configure_parser(targets.add_parser("candidate"))
    runtime_update.configure_parser(targets.add_parser("runtime"))
    guide = sub.add_parser("guide", help="Validate and package the Balatro guide")
    package_balatro_guide.configure_parser(
        guide.add_subparsers(dest="guide_operation", required=True).add_parser("package")
    )
    prompt = sub.add_parser("prompt", help="Check or sync persistent prompt instructions")
    prompt_sync.configure_parser(
        prompt.add_subparsers(dest="prompt_operation", required=True).add_parser("sync")
    )
    register_player.configure_parser(
        sub.choices["human"].add_subparsers(dest="human_operation").add_parser("register")
    )
    review = sub.choices["review"].add_subparsers(dest="review_operation")
    workbench_session.configure_parser(review.add_parser("session"))
    workbench_status.configure_parser(review.add_parser("status"))
    native = sub.choices["native"].add_subparsers(dest="operation", required=True)
    for name in ("launch", "stop", "status"):
        native.add_parser(name)
    lock = native.add_parser("lock", help="Write a Linux runtime's lock from its files")
    lock.add_argument("--bundle-sha256", required=True, help="The SHA256 of the game bundle")
    diagnose_native.configure_parser(native.add_parser("diagnose"))

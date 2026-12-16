"""Run and batch command implementation."""

import json
import secrets

from balatro_horizons.config import apply_effort, load_config
from balatro_horizons.harness.context.freeze import validate_choice
from balatro_horizons.harness.launch_pair import config_pair
from balatro_horizons.operator_client import operator_request


def run_batch_command(args, store):
    config = load_config(args.config)
    apply_budget_flags(config, args)
    if args.command == "batch":
        return run_batch(args, store, config)
    return run_episode(args, store, config)


def apply_budget_flags(config, args):
    config.budgets.paid_calls_enabled = args.allow_paid
    if args.max_episode_cost_usd is not None:
        config.budgets.max_episode_cost_usd = args.max_episode_cost_usd
    if args.max_batch_cost_usd is not None:
        config.budgets.max_batch_cost_usd = args.max_batch_cost_usd


def run_episode(args, store, config):
    if getattr(args, "reasoning_effort", None) is not None:
        apply_effort(config, args.agent, args.reasoning_effort)
    service = make_service(store)
    seed = read_seed(args)
    given = {name: value for name, value in (("deck", args.deck), ("stake", args.stake))
             if value is not None}
    for name, value in given.items():
        validate_choice(value, name)
    # The expected pair is taken before the config's copy is changed, so a pair the copy
    # never received is caught at the first observation. The copy is changed before the
    # dry run returns, so its preview shows the pair the run would play.
    expected = config_pair(config) | given
    apply_pair(config, args.deck, args.stake)
    if args.dry_run:
        return {"dry_run": True, "agent": args.agent, "config": config.public(), "native_checks": {}, "paid_calls_made": 0}
    if args.agent == "human":
        if args.calibration:
            raise ValueError("CALIBRATION_REQUIRES_SCRIPTED_POLICY")
        # The server refuses a preset beside explicit names, and applies the names as it
        # applies the browser's; `pilot` changes nothing in the pair.
        return operator_request(
            "/runs", "POST",
            {"agent": "human", "seed": seed, "offline": args.offline, **(given or {"preset": "pilot"})}
        )
    if given:
        guard_pair(service, expected)
    if args.boundary_file is not None:
        if not args.seed_file:
            raise ValueError("BOUNDARY_NEEDS_SEED_FILE")
        guard_game(service, seed, args.boundary_file)
    if args.soul_check is not None:
        # Installed last, so outermost: the seed and pair checks run first, and a game they
        # stop never ends as a stop that is never retried.
        guard_soul(service, args.soul_check, args.soul_run_id)
    elif args.soul_run_id is not None:
        raise ValueError("SOUL_RUN_ID_NEEDS_CHECK")
    return service.execute(config, args.agent, seed, offline=args.offline, calibration=args.calibration)


def apply_pair(config, deck, stake):
    """Set the run's copy of its config to the given names; an omitted one keeps the
    config's."""
    if deck is not None:
        config.environment.deck = deck
    if stake is not None:
        config.environment.stake = stake


def guard_pair(service, expected):
    """Every game the service builds checks the config it was built from holds `expected`."""
    from balatro_horizons.harness.launch_pair import PairedGame

    create_game = service.create_game
    service.create_game = lambda config, *arguments, **options: PairedGame(
        create_game(config, *arguments, **options), expected, config_pair(config))


def guard_game(service, seed, boundary):
    """Every game the service builds checks the seed and marks the boundary."""
    from balatro_horizons.harness.seeded import SeededGame

    create_game = service.create_game

    def seeded(*arguments, **options):
        def start():
            return create_game(*arguments, **options)

        return SeededGame(start(), seed, boundary, start=start)

    service.create_game = seeded


def guard_soul(service, policy, run_id=None):
    """Every game the service builds stops on The Soul, or on an observation it can't read,
    under `policy`; with the controller's `run_id`, a game read clean to its end is attested."""
    from balatro_horizons.harness.soul import SoulGame

    create_game = service.create_game
    service.create_game = lambda *arguments, **options: SoulGame(
        create_game(*arguments, **options), policy, run_id)


def run_batch(args, store, config):
    if args.operation == "plan":
        if not args.seed_file:
            raise ValueError("SEED_FILE_REQUIRED")
        from balatro_horizons.evaluation.batches import plan_batch

        return plan_batch(store, config, json.loads(args.seed_file.read_text()), args.agents, args.replicates)
    if not args.plan:
        raise ValueError("BATCH_PLAN_REQUIRED")
    plan = json.loads(args.plan.read_text())
    return {"batch_id": make_service(store).run_batch(config, plan["batch_id"], offline=args.offline)}


def make_service(store):
    from balatro_horizons.review.service import ReviewService
    from balatro_horizons.service import RunService

    return RunService(store, ReviewService(store))


def read_seed(args):
    return (
        json.loads(args.seed_file.read_text())["seeds"][args.slot]
        if args.seed_file
        else "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    )

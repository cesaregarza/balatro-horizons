"""A results plan, fixed before any launch: the conditions to compare, how many seeds and
replicates, and a commitment to which private seed each public label stands for.

Each seed gets a label, S01 to Snn, in an order drawn from the system's random source, so
the labels say nothing of the seeds. The commitment is HMAC-SHA256 under a fresh 32-byte
salt, over the canonical JSON of the label-to-seed list sorted by label. The list and the
salt are written under the seeded private root, each created exclusively at 0600; only the
plan, which holds neither, goes in the data directory.

A condition's config digest is the digest of the public config a run freezes in its
manifest: the condition's config with its deck and stake applied, and a model run's paid
execution and caps, each as the worker's flags apply them. A condition the cloud would
refuse to launch is refused here, by the cloud's own checks, since a plan can't change once
made. A plan is made only from a clean checkout at the conditions' harness commit, so it
computes the digest those runs record.

A panel of inputs, each a seed with its own deck and a role, makes a v2 plan. The order of
the primaries, and of each deck's reserves, is the study's, so IDs follow it: S01 on for
primaries and R01 on for reserves, with no shuffle. The commitment covers each input's ID,
seed, deck and role, and the public plan lists each input's ID, deck and role. A condition
in a v2 plan names no deck: it takes each input's, with one config digest per deck. A panel
of seeds, or a count, still makes a v1 plan by the v1 path.

A v2 panel may declare the study's policy, `study_policy`, from a closed list. The plan
then names it, and the commitment covers the canonical JSON of {"inputs": the sorted list,
"study_policy": the policy}, so the policy can't be stripped or changed after the plan is
made. A v2 plan without one keeps the commitment over the list alone, byte for byte.
"""

import hashlib
import hmac
import json
import re
import secrets
import shutil
import uuid
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from balatro_horizons.cli.batch import apply_budget_flags, apply_pair
from balatro_horizons.cloud.harness import COMMIT, Checkout
from balatro_horizons.cloud.model_run import (
    CONFIG_PATH,
    DEFAULT_AGENT,
    EpisodeChoice,
    choice_refusal,
    episode_model,
)
from balatro_horizons.cloud.seeded import private_root
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.evaluation.batches import _write_private, seed_panel
from balatro_horizons.harness.soul import POLICY as NO_SOUL
from balatro_horizons.observations.projection import canonical_json
from balatro_horizons.run_configuration import OPTIONS
from balatro_horizons.storage.journal import atomic_json, digest

from .screen import leaks

SCHEMA = "results-plan-v1"
SCHEMA_INPUTS = "results-plan-v2"
# Each role's ID prefix, primaries first.
ROLES = {"primary": "S", "reserve": "R"}
INPUT_KEYS = {"seed", "deck", "role"}
# The policies a v2 plan may declare.
STUDY_POLICIES = frozenset({NO_SOUL})
# A seed as a panel holds it.
SEED = re.compile(r"[A-Za-z0-9]{1,64}")
SALT_BYTES = 32


class Condition(BaseModel):
    """One arm of the comparison, as the operator writes it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,47}$")
    agent: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    config: str = "configs/smoke.yaml"
    deck: str | None = Field(default=None, pattern=r"^[A-Z_]{1,32}$")
    stake: str | None = Field(default=None, pattern=r"^[A-Z_]{1,32}$")
    harness_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    # A model run's caps, as its launch passes them; a condition without a model has none.
    max_episode_cost_usd: float | None = Field(default=None, gt=0)
    max_batch_cost_usd: float | None = Field(default=None, gt=0)


def frozen(config, condition):
    """Apply to `config` what the condition's runs freeze, and return the agent's model and
    limits, or None for the heuristic. The condition is first admitted as the cloud admits
    a launch of one run, which makes every agent but the heuristic a paid model run with
    both caps, and refused with the cloud's code; then its deck and stake, and a model run's
    paid execution and caps, are applied as the worker's flags apply them."""
    choice = EpisodeChoice(agent=condition.agent, config=condition.config,
                           allow_paid=condition.agent != DEFAULT_AGENT,
                           max_episode_cost_usd=condition.max_episode_cost_usd,
                           max_batch_cost_usd=condition.max_batch_cost_usd,
                           deck=condition.deck, stake=condition.stake)
    refusal = choice_refusal(choice, "play")
    if refusal:
        raise ValueError(refusal)
    # The model and its limits, or none for the heuristic; a refusal is a ValueError.
    model = episode_model(config, choice)
    apply_pair(config, condition.deck, condition.stake)
    apply_budget_flags(config, Namespace(allow_paid=choice.allow_paid,
                                         max_episode_cost_usd=choice.max_episode_cost_usd,
                                         max_batch_cost_usd=choice.max_batch_cost_usd))
    return model


def fixed(condition, root=ROOT):
    """The condition as the plan fixes it: the model its agent names in its config, its
    deck and stake resolved against the config, and the digest and knowledge condition of
    the public config its runs freeze."""
    config = load_config(Path(root) / condition.config)
    model = frozen(config, condition)
    return {
        **condition.model_dump(),
        "model": None if model is None else model[0].model,
        "deck": config.environment.deck,
        "stake": config.environment.stake,
        "config_digest": digest(config.public()),
        "knowledge_condition": config.skills,
    }


def fixed_per_deck(condition, decks, root=ROOT):
    """A condition of a v2 plan as the plan fixes it, once for each deck its inputs hold.
    The config is loaded afresh for each deck, since frozen() changes the one it is given;
    each deck is admitted as its launch is, and gets the digest its runs freeze."""
    if condition.deck is not None:
        raise ValueError("RESULTS_CONDITION_DECK_SET_BY_INPUTS")
    found = {deck: fixed(condition.model_copy(update={"deck": deck}), root)
             for deck in sorted(decks)}
    # The model, stake and knowledge condition are the config's, the same on every deck.
    shared = {key: value for key, value in found[min(found)].items() if key != "config_digest"}
    return {**shared, "deck": None,
            "config_digests": {deck: item["config_digest"] for deck, item in found.items()}}


def labels(count, prefix="S"):
    width = max(2, len(str(count)))
    return [f"{prefix}{index:0{width}d}" for index in range(1, count + 1)]


def read_inputs(items):
    """A v2 panel's inputs, each given its ID by role and order: every primary, then every
    reserve, as the panel lists them. Each refusal has its code; the study's limits, such as
    how many reserves a deck has, are the panel's to hold, never checked here."""
    if not (isinstance(items, list) and items and all(
            isinstance(item, dict) and set(item) == INPUT_KEYS
            and isinstance(item["seed"], str) and SEED.fullmatch(item["seed"])
            and isinstance(item["deck"], str) and isinstance(item["role"], str)
            and item["role"] in ROLES for item in items)):
        raise ValueError("RESULTS_INPUTS_INVALID")
    if any(item["deck"] not in OPTIONS["decks"] for item in items):
        raise ValueError("RESULTS_INPUT_DECK_UNKNOWN")
    seeds = [item["seed"] for item in items]
    if len(set(seeds)) != len(seeds):
        raise ValueError("RESULTS_INPUT_SEED_REPEATED")
    by_role = {role: [item for item in items if item["role"] == role] for role in ROLES}
    if not by_role["primary"] or {item["deck"] for item in by_role["reserve"]} - {
            item["deck"] for item in by_role["primary"]}:
        raise ValueError("RESULTS_RESERVE_WITHOUT_PRIMARY")
    return [{"label": label, **item}
            for role, prefix in ROLES.items()
            for label, item in zip(labels(len(by_role[role]), prefix), by_role[role],
                                   strict=True)]


def public_inputs(mapping):
    return [{"id": entry["label"], "deck": entry["deck"], "role": entry["role"]}
            for entry in mapping]


def primaries(plan):
    """The labels whose slots a plan plans: every label in v1, the primaries in v2. A
    reserve fills a slot only by a substitution, as its own input."""
    if plan.get("schema") != SCHEMA_INPUTS:
        return plan["labels"]
    return [item["id"] for item in plan["inputs"] if item["role"] == "primary"]


def commitment(salt, mapping, policy=None):
    """HMAC-SHA256 under `salt` over the label-to-seed list, sorted by label, and with the
    study's policy beside it when the plan declares one."""
    ordered = sorted(mapping, key=lambda entry: entry["label"])
    committed = ordered if policy is None else {"inputs": ordered, "study_policy": policy}
    return hmac.new(salt, canonical_json(committed).encode(), hashlib.sha256).hexdigest()


def study_policy(value):
    """A declared policy, refused unless it is one the study knows."""
    if value not in STUDY_POLICIES:
        raise ValueError("RESULTS_STUDY_POLICY_UNKNOWN")
    return value


def canonical_configs(configs):
    """Under a policy, a run's condition is matched on the config path its launch recorded,
    so each condition must name its config in the one form a launch accepts and records."""
    if not all(isinstance(config, str) and CONFIG_PATH.fullmatch(config) for config in configs):
        raise ValueError("RESULTS_CONFIG_PATH_NOT_CANONICAL")


def read_conditions(path):
    data = yaml.safe_load(Path(path).read_text())
    conditions = [Condition.model_validate(item) for item in (data or {}).get("conditions", [])]
    names = [condition.name for condition in conditions]
    if not conditions or len(set(names)) != len(names):
        raise ValueError("RESULTS_CONDITIONS_INVALID")
    return conditions


def checked_out(checkout):
    """The checkout's HEAD commit, refused unless its tree is clean."""
    refusals = checkout.refusals()
    if refusals:
        raise ValueError(refusals[0])
    commit = checkout.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if not COMMIT.fullmatch(commit):
        raise ValueError("HARNESS_UNAVAILABLE")
    return commit


def make_plan(data_dir, settings, conditions, replicates, *, root=ROOT, panel=None, count=None,
              clock=lambda: datetime.now(UTC), checkout=None):
    """Write the plan's private files, then its public plan.json; return the public plan.
    The public bytes are screened for every seed and the salt before any file but a
    generated panel is written; a refusal removes the plan's private folder."""
    if replicates < 1 or (panel is None) == (count is None):
        raise ValueError("RESULTS_PLAN_INVALID")
    head = checked_out(checkout or Checkout(root))
    if any(condition.harness_commit != head for condition in conditions):
        raise ValueError("RESULTS_HARNESS_COMMIT_NOT_HEAD")
    inputs, policy = panel_inputs(panel)
    if policy is not None:
        canonical_configs([condition.config for condition in conditions])
    if inputs is None:
        fixed_conditions = [fixed(condition, root) for condition in conditions]
    else:
        decks = {entry["deck"] for entry in inputs}
        fixed_conditions = [fixed_per_deck(condition, decks, root) for condition in conditions]
    private = private_root(settings, Path(data_dir) / "cloud")
    plan_id = uuid.uuid4().hex
    folder = private / "results" / plan_id
    try:
        if inputs is not None:
            return published(data_dir, plan_id, folder, fixed_conditions, replicates, inputs,
                             clock, SCHEMA_INPUTS, policy)
        return planned(data_dir, plan_id, folder, fixed_conditions, replicates, panel, count,
                       clock)
    except BaseException:
        # The folder is this call's own: its ID is fresh.
        shutil.rmtree(folder, ignore_errors=True)
        raise


def panel_inputs(panel):
    """A v2 panel's checked inputs and its policy or None, or (None, None) for a count or a
    panel of seeds. A v2 panel is read before any condition is fixed, since its decks fix
    them; a v1 plan keeps its order, its conditions fixed before its panel's seeds are
    checked. A policy is a v2 panel's only."""
    if panel is None:
        return None, None
    try:
        document = json.loads(Path(panel).read_text())
    except (OSError, ValueError):
        # Read again, and refused at the same point as before, by the v1 path.
        return None, None
    if not isinstance(document, dict):
        return None, None
    if "inputs" not in document:
        if "study_policy" in document:
            raise ValueError("RESULTS_STUDY_POLICY_NEEDS_INPUTS")
        return None, None
    policy = document.get("study_policy")
    return read_inputs(document["inputs"]), None if policy is None else study_policy(policy)


def planned(data_dir, plan_id, folder, fixed_conditions, replicates, panel, count, clock):
    if panel is None:
        # The existing generator, writing its panel privately beside the map.
        seed_panel(folder / "panel.json", count)
        panel = folder / "panel.json"
    seeds = json.loads(Path(panel).read_text())["seeds"]
    if not seeds or len(set(seeds)) != len(seeds) or not all(
            isinstance(seed, str) and SEED.fullmatch(seed) for seed in seeds):
        raise ValueError("INVALID_SEED_PANEL")
    order = list(seeds)
    secrets.SystemRandom().shuffle(order)
    mapping = [{"label": label, "seed": seed}
               for label, seed in zip(labels(len(order)), order, strict=True)]
    return published(data_dir, plan_id, folder, fixed_conditions, replicates, mapping, clock,
                     SCHEMA)


def published(data_dir, plan_id, folder, fixed_conditions, replicates, mapping, clock,
              schema, policy=None):
    """Commit to `mapping`, and any policy, under a fresh salt, then write the list, the
    salt and the public plan. A v2 plan also lists each input's ID, deck and role, which
    hold no seed, and names its policy."""
    seeds = [entry["seed"] for entry in mapping]
    salt = secrets.token_bytes(SALT_BYTES)
    public = {
        "schema": schema,
        "plan_id": plan_id,
        "created_at": clock().isoformat(),
        "conditions": fixed_conditions,
        "labels": [entry["label"] for entry in mapping],
        "replicates": replicates,
        "commitment": {"algorithm": "HMAC-SHA256", "salt_bytes": SALT_BYTES,
                       "value": commitment(salt, mapping, policy)},
    }
    if schema == SCHEMA_INPUTS:
        public["inputs"] = public_inputs(mapping)
    if policy is not None:
        public["study_policy"] = policy
    # The bytes atomic_json writes, screened before anything private or public is.
    if leaks({"plan.json": (canonical_json(public) + "\n").encode()}, [*seeds, salt.hex()]):
        raise ValueError("RESULTS_PLAN_PRIVACY_SCAN_FAILED")
    _write_private(folder / "map.json", {"plan_id": plan_id, "labels": mapping})
    _write_private(folder / "salt.json", {"plan_id": plan_id, "salt": salt.hex()})
    atomic_json(plan_path(data_dir, plan_id), public, immutable=True)
    return public


def plan_path(data_dir, plan_id):
    return Path(data_dir) / "results" / plan_id / "plan.json"


def private_documents(settings, data_dir, plan_id):
    folder = private_root(settings, Path(data_dir) / "cloud") / "results" / plan_id
    return (json.loads((folder / "map.json").read_text()),
            json.loads((folder / "salt.json").read_text()))


def verified_files(settings, data_dir, plan):
    """The plan's label-to-seed list and salt, once they are shown to be the ones its
    commitment was made over: each field has its type, both name the plan, the salt has its
    length, the labels and seeds are each unique, the labels are the plan's, and the
    commitment recomputes. Each failure is refused with its code."""
    try:
        kept, salted = private_documents(settings, data_dir, plan["plan_id"])
    except (OSError, ValueError):
        raise ValueError("RESULTS_PLAN_FILES_UNREADABLE") from None
    mapping = kept.get("labels") if isinstance(kept, dict) else None
    hexed = salted.get("salt") if isinstance(salted, dict) else None
    inputs = plan.get("schema") == SCHEMA_INPUTS
    if not (isinstance(mapping, list) and isinstance(hexed, str) and all(
            isinstance(entry, dict) and isinstance(entry.get("label"), str)
            and isinstance(entry.get("seed"), str) and SEED.fullmatch(entry["seed"])
            for entry in mapping)):
        raise ValueError("RESULTS_PLAN_FILES_MALFORMED")
    # The schema isn't committed, but the entries are: a v1 plan's hold a label and a seed
    # only, so a v2 plan relabelled v1 can't skip the checks of its inputs, nor a v1 list
    # pass as a v2 plan's.
    plain = [set(entry) == {"label", "seed"} for entry in mapping]
    if all(plain) == inputs:
        raise ValueError("RESULTS_PLAN_SCHEMA_NOT_THE_MAP")
    if inputs and not all(typed_input(entry) for entry in mapping):
        raise ValueError("RESULTS_PLAN_FILES_MALFORMED")
    try:
        salt = bytes.fromhex(hexed)
    except ValueError:
        raise ValueError("RESULTS_PLAN_FILES_MALFORMED") from None
    names = [entry["label"] for entry in mapping]
    seeds = [entry["seed"] for entry in mapping]
    if kept.get("plan_id") != plan["plan_id"] or salted.get("plan_id") != plan["plan_id"]:
        raise ValueError("RESULTS_PLAN_FILES_OTHER_PLAN")
    if len(salt) != SALT_BYTES:
        raise ValueError("RESULTS_SALT_LENGTH_INVALID")
    if len(set(names)) != len(names):
        raise ValueError("RESULTS_MAP_LABELS_REPEATED")
    if len(set(seeds)) != len(seeds):
        raise ValueError("RESULTS_MAP_SEEDS_REPEATED")
    if names != plan["labels"]:
        raise ValueError("RESULTS_MAP_LABELS_NOT_THE_PLAN_S")
    claimed = plan.get("commitment")
    if not isinstance(claimed, dict) or (claimed.get("algorithm"), claimed.get(
            "salt_bytes")) != ("HMAC-SHA256", SALT_BYTES):
        raise ValueError("RESULTS_COMMITMENT_FORMAT_INVALID")
    value = claimed.get("value")
    # compare_digest takes only ASCII text, so the value's shape is checked first.
    if not (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)):
        raise ValueError("RESULTS_COMMITMENT_VALUE_INVALID")
    if "study_policy" in plan and not inputs:
        raise ValueError("RESULTS_STUDY_POLICY_NEEDS_INPUTS")
    policy = study_policy(plan["study_policy"]) if "study_policy" in plan else None
    if policy is not None:
        canonical_configs([condition.get("config") for condition in plan["conditions"]])
    if not hmac.compare_digest(commitment(salt, mapping, policy), value):
        raise ValueError("RESULTS_COMMITMENT_MISMATCH")
    # Only now is the private list the committed one, so the public decks and roles are
    # checked against it; the report takes every input's deck from the private list.
    if inputs and public_inputs(mapping) != plan.get("inputs"):
        raise ValueError("RESULTS_PLAN_INPUTS_NOT_THE_MAP")
    return mapping, salt


def typed_input(entry):
    """A v2 entry holds exactly its ID, seed, deck and role, each of its type."""
    return (set(entry) == {"label", *INPUT_KEYS} and isinstance(entry["deck"], str)
            and isinstance(entry["role"], str) and entry["role"] in ROLES)

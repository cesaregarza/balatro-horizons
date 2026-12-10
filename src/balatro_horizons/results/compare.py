"""Which pairs of conditions a report may compare, and how far each pair's games got.

A comparison is isolated when the two conditions differ in exactly one of the knowledge
condition, stake, deck and model, and every other resolved setting is shown equal. It is
confounded when one of the four differs but some other setting does too, or can't be shown
equal; those settings are named. Conditions that differ in none or in two or more of the
four are not compared. Equal means shown equal: a value that wasn't recorded, or a receipt
that reads mixed or unknown, is never evidence of a match.

The progress measures are secondary to the Ante 8 win measures: over pairs where both games
are valid, the difference in rounds and in ante reached, with an interval only from five
pairs up, a predeclared reporting convention.
"""

import tempfile
from collections import defaultdict

import yaml

from balatro_horizons.cloud.run_facts import DIFFERENT, UNKNOWN, trusted
from balatro_horizons.config import load_config
from balatro_horizons.evaluation.batches import cluster_diagnostic, cluster_interval
from balatro_horizons.storage.journal import digest

from .plan import Condition, frozen

AXES = ("knowledge_condition", "stake", "deck", "model")
OTHER_SETTINGS = ("model_snapshot", "reasoning_effort", "max_episode_cost_usd",
                  "max_batch_cost_usd", "protocol_version", "harness_commit",
                  "native_fingerprint")
# Below this many pairs a measure gives its difference and counts but no interval.
MINIMUM_PAIRS = 5


def number(value):
    """Floats to six places, so a rerun writes the same bytes."""
    # Adding zero turns a rounded -0.0 into 0.0.
    return None if value is None else round(float(value), 6) + 0.0


def interval(found):
    return None if found is None else [number(value) for value in found]


def reasoning_effort(condition, checkout):
    """The reasoning effort in the agent's model entry, read from the condition's own config
    at its pinned harness commit and frozen as its runs freeze it, once for each deck it has
    a digest for. It is trusted only when every deck's config digest is the condition's
    recorded one: the public config holds the full model entries, so the digest proves the
    effort, and every counted run matched its deck's digest. Bytes that can't be read, a
    digest that differs, or decks that give different efforts read unknown."""
    digests = condition.get("config_digests") or {
        condition.get("deck"): condition.get("config_digest")}
    try:
        data = checkout.git("show", f"{condition['harness_commit']}:{condition['config']}")
    except (OSError, ValueError, TypeError):
        return UNKNOWN
    return single(deck_effort(data, condition, deck, expected)
                  for deck, expected in digests.items())


def deck_effort(data, condition, deck, expected):
    """The effort the config's bytes give with `deck` applied, or unknown unless their
    digest is `expected`. Each deck loads the bytes afresh, since frozen() changes them."""
    try:
        # load_config reads a path, so the committed bytes go through a private temp file.
        with tempfile.NamedTemporaryFile(suffix=".yaml") as stream:
            stream.write(data)
            stream.flush()
            config = load_config(stream.name)
        model = frozen(config, Condition.model_validate(
            {key: condition.get(key) for key in Condition.model_fields} | {"deck": deck}))
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return UNKNOWN
    if digest(config.public()) != expected:
        return UNKNOWN
    return None if model is None else model[0].settings.get("reasoning_effort")


def single(values):
    """The one value all of `values` hold, else unknown: none, or several, show nothing."""
    found = set(values)
    return found.pop() if len(found) == 1 else UNKNOWN


def dated(name):
    """Whether `name` ends in a dated snapshot suffix whose date is real, by the facts' own
    rule: the name is the trusted dated form of itself without that suffix."""
    return any(len(name) > width and trusted(name[:-width], name) == name
               for width in (len("-YYYY-MM-DD"), len("-YYYYMMDD")))


def served_snapshot(requested, served):
    """The one dated snapshot every counted run's receipt names. An undated alias echoed
    back names no weights, since the provider may serve any snapshot under it; nor does a
    receipt of mixed, unknown, different or no response, except no response from a run
    that requested no model, which is the heuristic's."""
    snapshot = single(served)
    if snapshot == "none" and requested is None:
        return snapshot
    if snapshot in ("none", "mixed", DIFFERENT) or not dated(snapshot):
        return UNKNOWN
    return snapshot


def resolved(condition, attempts, effort):
    """The condition's settings as the comparison reads them: the plan's, the effort its
    config proves, and what its counted runs recorded."""
    records = [item.record for item in attempts]
    return {
        **{axis: condition[axis] for axis in AXES},
        "model_snapshot": served_snapshot(condition["model"],
                                          [item.facts.served_model for item in attempts]),
        "reasoning_effort": effort,
        "max_episode_cost_usd": condition["max_episode_cost_usd"],
        "max_batch_cost_usd": condition["max_batch_cost_usd"],
        "protocol_version": single(item.facts.protocol_version for item in attempts),
        "harness_commit": condition["harness_commit"],
        "native_fingerprint": single(
            record.harness.native_fingerprint if record.harness else UNKNOWN
            for record in records),
    }


def comparison(left, right):
    """The kind of comparison between two conditions' resolved settings. A harness commit
    difference confounds like any other: no check here shows two commits play alike, and
    one recorded elsewhere must stay visible, never be applied as a silent waiver. With the
    model as the axis, the served snapshot differs by design and is left out."""
    axes = [axis for axis in AXES if left[axis] != right[axis]]
    if len(axes) != 1:
        return {"kind": "not_compared", "axis": None, "differing_axes": axes,
                "also_differs": []}
    others = [setting for setting in OTHER_SETTINGS
              if not (setting == "model_snapshot" and axes == ["model"])
              and (left[setting] != right[setting] or left[setting] == UNKNOWN)]
    return {"kind": "confounded" if others else "isolated", "axis": axes[0],
            "differing_axes": axes, "also_differs": others}


def progress(left, right, planned_pairs, field):
    """How far the paired games got by `field`, left minus right, over the (label,
    replicate) pairs where both games are valid and both recorded it. A valid pair missing
    it is left out and counted; planned pairs without two valid games are counted missing."""
    pairs = sorted(set(left) & set(right))
    used = {key: (getattr(left[key], field), getattr(right[key], field)) for key in pairs}
    used = {key: values for key, values in used.items() if None not in values}
    differences = defaultdict(list)
    for (label, _), (mine, theirs) in sorted(used.items()):
        differences[label].append(mine - theirs)
    found = [value for values in differences.values() for value in values]
    measure = {
        "secondary": True,
        "matched_valid_pairs": len(used),
        "left_out": len(pairs) - len(used),
        "missing_pairs": planned_pairs - len(pairs),
        "left_higher": sum(value > 0 for value in found),
        "right_higher": sum(value < 0 for value in found),
        "ties": sum(value == 0 for value in found),
        "mean_difference": number(sum(found) / len(found)) if found else None,
        "seed_bootstrap_95": None,
        "seed_bootstrap_diagnostic": {"status": "fewer_than_minimum_pairs",
                                      "minimum_pairs": MINIMUM_PAIRS, "pairs": len(found)},
    }
    if len(found) >= MINIMUM_PAIRS:
        measure["seed_bootstrap_95"] = interval(cluster_interval(differences))
        measure["seed_bootstrap_diagnostic"] = cluster_diagnostic(differences)
    return measure

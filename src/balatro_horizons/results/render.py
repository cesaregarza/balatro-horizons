"""A report's public files, written whole into place or not at all.

Every file is rendered in memory, and every byte of every file is searched for each seed,
each seed reference and the salt, as stored and in lower case. A hit fails before anything
is created. Only then are the files written into a hidden directory beside the output,
created owner-only, which is opened to the ordinary mode and renamed into place. Keys are
sorted, floats have six places and the only time is the plan's own, so a rerun writes the
same bytes.
"""

import csv
import hashlib
import html
import io
import json
import os
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from .categories import SLOT_STATES
from .screen import leaks

# The page shows the same columns the CSV holds.
CONDITION_COLUMNS = ("name", "planned", "attempts", "valid", "wins", "win_rate",
                     "wilson_95_low", "wilson_95_high", "seed_bootstrap_95_low",
                     "seed_bootstrap_95_high", "seed_bootstrap_diagnostic", "coverage",
                     "missing_outcome_low", "missing_outcome_high", "cost_mean_usd",
                     "cost_median_usd", "cost_max_usd", "valid_game_cost_coverage",
                     "valid_game_model_spend_missing", "valid_game_model_spend_partial",
                     "valid_game_unsettled", "ante_reached", "surplus_attempts",
                     "measured_attempt_cost_usd", "attempt_cost_coverage",
                     "attempt_model_spend_missing", "attempt_model_spend_partial",
                     "attempt_unsettled", "secondary_rounds_reached",
                     "secondary_rounds_left_out", "secondary_ante_left_out")
# Under a study policy, the counts by slot state and the win-count range replace the valid
# games, their rate and the missing-outcome bounds; the covered games' rate keeps its name.
POLICY_CONDITION_COLUMNS = (
    "name", "planned", *SLOT_STATES, "attempts", "wins", "win_count_low", "win_count_high",
    "win_count_low_rate", "win_count_high_rate", "covered_games_win_rate",
    "covered_games_wilson_95_low", "covered_games_wilson_95_high", "seed_bootstrap_95_low",
    "seed_bootstrap_95_high", "seed_bootstrap_diagnostic", "coverage",
    *CONDITION_COLUMNS[CONDITION_COLUMNS.index("cost_mean_usd"):])
RANGE_COLUMNS = ("name", "planned", "win_count_low", "win_count_high", *SLOT_STATES)
UNRESOLVED_COLUMNS = ("condition", "label", "replicate", "state", "run_id", "reason",
                      "evidence", "cost_usd", "cost_status")
PAIRED_COLUMNS = ("left", "right", "comparison", "axis", "also_differs", "matched_pairs",
                  "left_only_wins", "right_only_wins", "difference", "seed_bootstrap_95_low",
                  "seed_bootstrap_95_high", "seed_bootstrap_diagnostic")
PROGRESS_COLUMNS = ("left", "right", "comparison", "measure", "matched_valid_pairs",
                    "left_out", "missing_pairs", "left_higher", "right_higher", "ties",
                    "mean_difference", "seed_bootstrap_95_low", "seed_bootstrap_95_high",
                    "seed_bootstrap_diagnostic")


def table(rows, columns):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue()


def ends(prefix, found):
    low, high = found or (None, None)
    return {f"{prefix}_low": low, f"{prefix}_high": high}


def flat(row, columns):
    """A row's own values for `columns`, with each interval split into its two ends and the
    bootstrap diagnostic given by its status."""
    return {**{column: row.get(column) for column in columns},
            **ends("seed_bootstrap_95", row["seed_bootstrap_95"]),
            "seed_bootstrap_diagnostic": row["seed_bootstrap_diagnostic"]["status"]}


def tally(counts):
    return "; ".join(f"{key}: {count}" for key, count in counts.items())


def under_policy(results):
    return "study_policy" in results["plan"]


def condition_columns(results):
    return POLICY_CONDITION_COLUMNS if under_policy(results) else CONDITION_COLUMNS


def counted_columns(row, policy):
    """A condition's headline counts: the slot states and the win-count range under a
    policy, else the Wilson interval and the missing-outcome bounds."""
    if not policy:
        return {**flat(row, CONDITION_COLUMNS), **ends("wilson_95", row["wilson_95"]),
                **ends("missing_outcome", row["missing_outcome_bounds"])}
    found = row["win_count_range"]
    return {**flat(row, POLICY_CONDITION_COLUMNS), **row["slots"],
            "win_count_low": found["low"], "win_count_high": found["high"],
            **dict(zip(("win_count_low_rate", "win_count_high_rate"), found["rates"],
                       strict=True)),
            **ends("covered_games_wilson_95", row["covered_games_wilson_95"])}


def condition_rows(results):
    policy = under_policy(results)
    return [{**counted_columns(row, policy),
             **{f"cost_{key}_usd": row["cost_per_valid_game_usd"][key]
                for key in ("mean", "median", "max")},
             **{f"{scope}_{status}": row[f"{scope}_cost_status"][status]
                for scope in ("valid_game", "attempt")
                for status in ("model_spend_missing", "model_spend_partial", "unsettled")},
             "ante_reached": tally(row["ante_reached"]),
             **{f"secondary_{key}": tally(value) if isinstance(value, dict) else value
                for key, value in row["secondary"].items()}}
            for row in results["conditions"]]


def compared(row):
    """The pair's comparison as the page names it: isolated, confounded or not compared."""
    found = row["comparison"]
    return {"left": row["left"], "right": row["right"],
            "comparison": found["kind"].replace("_", " "), "axis": found["axis"],
            "also_differs": ", ".join(found["also_differs"])}


def paired_columns(results):
    return (*PAIRED_COLUMNS, "left_unpaired", "right_unpaired") if under_policy(results) else (
        PAIRED_COLUMNS)


def paired_rows(results):
    return [{**flat(row, PAIRED_COLUMNS), **compared(row),
             **{f"{side}_unpaired": tally(counts)
                for side, counts in row.get("unpaired", {}).items()}}
            for row in results["paired_differences"]]


def progress_rows(results):
    """Each compared pair's secondary progress measures; a pair not compared has none."""
    return [{**flat(measure, PROGRESS_COLUMNS), **compared(row), "measure": name}
            for row in results["paired_differences"] if row["secondary"]
            for name, measure in row["secondary"].items()]


def cell(value):
    return "–" if value is None else html.escape(str(value))


def html_table(caption, rows, columns):
    head = "".join(f"<th>{cell(column)}</th>" for column in columns)
    body = "".join("<tr>" + "".join(f"<td>{cell(row.get(column))}</td>" for column in columns)
                   + "</tr>" for row in rows)
    return f"<table><caption>{cell(caption)}</caption><tr>{head}</tr>{body}</table>"


def seed_count(plan):
    """How many seeds a plan holds: a v2 plan's primaries, which are planned, and reserves,
    which are not, each counted."""
    if "inputs" not in plan:
        return f"{len(plan['labels'])} seeds"
    roles = Counter(item["role"] for item in plan["inputs"])
    return f"{roles['primary']} primary seeds and {roles['reserve']} reserves"


DECK_COLUMNS = ("condition", "deck", "planned", "attempts", "valid", "wins")


def panel_sections(results):
    """A v2 report's headline, screened deck mix and per-deck counts; none in v1."""
    panel = results.get("panel")
    if panel is None:
        return []
    mix = [{"deck": deck, **roles} for deck, roles in panel["screened_mix"].items()]
    decks = [{"condition": row["name"], "deck": deck, **counts}
             for row in results["conditions"] for deck, counts in row["decks"].items()]
    columns = DECK_COLUMNS
    if under_policy(results):
        # SLOT_STATES opens with covered, so it names the covered column too.
        columns = ("condition", "deck", "planned", "attempts", "wins", *SLOT_STATES)
    return [f"<p><strong>{cell(panel['headline'])}</strong></p>",
            *policy_sections(results),
            html_table("Screened deck mix", mix, ["deck", "primary", "reserve"]),
            html_table("Per-deck counts", decks, columns)]


def policy_sections(results):
    """Under a study policy, the headline: each condition's win-count range over the fixed
    panel, then every slot that is neither covered nor open, by the attempt that makes it so,
    and every attempt that can't be placed. None without one."""
    if not under_policy(results):
        return []
    ranges = [{**flat(row, RANGE_COLUMNS), **row["slots"],
               "win_count_low": row["win_count_range"]["low"],
               "win_count_high": row["win_count_range"]["high"]}
              for row in results["conditions"]]
    unresolved = [{"condition": row["name"], **slot} for row in results["conditions"]
                  for slot in row["unresolved_slots"]]
    return [
        f"<p>Study policy {cell(results['plan']['study_policy'])}. Only a covered game, one "
        "the Soul check read clean to a valid result, is an observed win or loss. The fixed "
        "panel's wins lie between the low count, every other slot a loss, and the high "
        "count, every slot not covered a win; neither end is a pass rate, and the covered "
        "games' own rate below is secondary. A stopped slot is never refilled; a slot an "
        "attempt that can't be placed could have closed is unresolved, never covered; and a "
        "published report is never rewritten.</p>",
        html_table("Fixed-panel win counts", ranges, RANGE_COLUMNS),
        html_table("Slots not covered", unresolved, UNRESOLVED_COLUMNS),
        html_table("Attempts that can't be placed", results["unassignable_attempts"],
                   ["run_id", "reason"])]


def intro(results):
    """What the conditions table counts. Under a policy its rate is the covered games' own,
    beside the slot counts and the win-count range the headline gives."""
    measured = ("Ante 8 wins over covered games, a secondary rate, with" if under_policy(results)
                else "Ante 8 wins over valid games, with")
    bounds = ("The win-count range is the fixed panel's wins if every slot not covered had "
              "lost or won." if under_policy(results) else
              "The missing-outcome bounds are the win rate if every missing slot had lost or "
              "won.")
    return (f"<p>{measured} a Wilson 95% interval and a seed-cluster bootstrap 95% interval. "
            "A bootstrap diagnostic of <code>degenerate</code> means every seed's mean was "
            f"the same, so a collapsed interval shows no certainty. {bounds} No score "
            "combines these numbers.</p>")


def page(results):
    """A static page: no scripts and nothing fetched."""
    plan = results["plan"]
    categories = [{"name": row["name"], **row["categories"]} for row in results["conditions"]]
    pinning = [{**row, "served_models": ", ".join(f"{k} ({v})" for k, v in
                                                  row["served_models"].items()),
                "protocol_versions": ", ".join(f"{k} ({v})" for k, v in
                                               row["protocol_versions"].items())}
               for row in results["pinning"]]
    differs = [row["condition"] for row in results["pinning"] if row["served_model_differs"]]
    sections = [
        f"<h1>Results for plan {cell(plan['plan_id'])}</h1>",
        f"<p>Plan made {cell(plan['created_at'])}: {seed_count(plan)}, "
        f"{cell(plan['replicates'])} replicates, commitment "
        f"{cell(plan['commitment']['algorithm'])} {cell(plan['commitment']['value'])}.</p>",
        intro(results),
        *panel_sections(results),
        html_table("Conditions", condition_rows(results), condition_columns(results)),
        html_table("Endings by category", categories, ["name", *results["conditions"][0][
            "categories"]] if results["conditions"] else ["name"]),
        html_table("Seed-paired differences", paired_rows(results), paired_columns(results)),
        "<p>Isolated: the two conditions differ in exactly one of knowledge condition, "
        "stake, deck and model, and every other setting is shown equal. Confounded: one of "
        "those differs, and so do the settings named, or they can't be shown equal. Not "
        "compared: they differ in none or in two or more; their win difference is shown but "
        "is no comparison.</p>",
        "<h2>Secondary: how far each game got</h2>",
        "<p>Secondary measures, below the Ante 8 win measures above. Over pairs where both "
        "games are valid, the mean of left minus right in rounds and in ante reached. A "
        "valid game that recorded no round, or no ante, is left out of that measure and "
        "counted. By a predeclared "
        "convention, an interval is given only from five matched valid pairs up.</p>",
        html_table("Secondary progress differences", progress_rows(results),
                   PROGRESS_COLUMNS),
        html_table("Pinning", pinning, ["condition", "requested_model", "served_models",
                                        "served_model_differs", "harness_commits",
                                        "certificate_generations", "protocol_versions"]),
    ]
    if differs:
        sections.append(f"<p><strong>Served model differs from the requested one:</strong> "
                        f"{cell(', '.join(differs))}.</p>")
    sections.append(html_table("Unplanned runs, counted nowhere", results["unplanned_runs"],
                               ["run_id", "reason"]))
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>Results {cell(plan['plan_id'])}</title><style>"
            "body{font-family:sans-serif;margin:16px;max-width:72rem}"
            "table{border-collapse:collapse;margin:1rem 0}td,th{border:1px solid #999;"
            "padding:2px 6px}</style></head><body>\n" + "\n".join(sections)
            + "\n</body></html>\n")


def rendered(results, outcomes):
    files = {
        "results.json": json.dumps(results, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        "conditions.csv": table(condition_rows(results), condition_columns(results)),
        "seeds.csv": table(outcomes, ("label", "condition", "replicate", "outcome")),
        "index.html": page(results),
    }
    data = {name: text.encode("utf8") for name, text in files.items()}
    data["SHA256SUMS"] = "".join(f"{hashlib.sha256(data[name]).hexdigest()}  {name}\n"
                                 for name in sorted(data)).encode()
    return data


def write_report(output, results, outcomes, secrets):
    output = Path(output)
    if output.exists():
        raise ValueError("RESULTS_OUTPUT_EXISTS")
    files = rendered(results, outcomes)
    if leaks(files, secrets):
        raise ValueError("RESULTS_PRIVACY_SCAN_FAILED")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", suffix=".tmp", dir=output.parent))
    try:
        for name, data in files.items():
            (staging / name).write_bytes(data)
        os.chmod(staging, 0o755)
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return output

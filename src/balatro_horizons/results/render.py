"""A report's public files, written whole into place or not at all.

Every file is rendered into a hidden directory beside the output, and every byte of every
file is searched for each seed, each seed reference and the salt, as stored and in lower
case. Any hit deletes the directory and fails; otherwise it is renamed into place. Keys are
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
import uuid
from pathlib import Path

CONDITION_COLUMNS = ("name", "planned", "attempts", "valid", "wins", "win_rate",
                     "wilson_95_low", "wilson_95_high", "coverage", "surplus_attempts",
                     "all_attempt_cost_usd")


def table(rows, columns):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue()


def condition_rows(results):
    return [{**{column: row.get(column) for column in CONDITION_COLUMNS},
             "wilson_95_low": row["wilson_95"][0], "wilson_95_high": row["wilson_95"][1]}
            for row in results["conditions"]]


def cell(value):
    return "–" if value is None else html.escape(str(value))


def html_table(caption, rows, columns):
    head = "".join(f"<th>{cell(column)}</th>" for column in columns)
    body = "".join("<tr>" + "".join(f"<td>{cell(row.get(column))}</td>" for column in columns)
                   + "</tr>" for row in rows)
    return f"<table><caption>{cell(caption)}</caption><tr>{head}</tr>{body}</table>"


def page(results):
    """A static page: no scripts and nothing fetched."""
    plan = results["plan"]
    categories = [{"name": row["name"], **row["categories"]} for row in results["conditions"]]
    pinning = [{**row, "served_models": ", ".join(f"{k} ({v})" for k, v in
                                                  row["served_models"].items()),
                "protocol_versions": ", ".join(f"{item['version']} ({item['source']})"
                                               for item in row["protocol_versions"])}
               for row in results["pinning"]]
    differs = [row["condition"] for row in results["pinning"] if row["served_model_differs"]]
    sections = [
        f"<h1>Results for plan {cell(plan['plan_id'])}</h1>",
        f"<p>Plan made {cell(plan['created_at'])}: {len(plan['labels'])} seeds, "
        f"{cell(plan['replicates'])} replicates, commitment "
        f"{cell(plan['commitment']['algorithm'])} {cell(plan['commitment']['value'])}.</p>",
        "<p>Ante 8 wins over valid games, with a Wilson 95% interval. No score combines "
        "these numbers.</p>",
        html_table("Conditions", condition_rows(results), CONDITION_COLUMNS),
        html_table("Endings by category", categories, ["name", *results["conditions"][0][
            "categories"]] if results["conditions"] else ["name"]),
        html_table("Seed-paired differences", results["paired_differences"],
                   ["left", "right", "matched_pairs", "left_only_wins", "right_only_wins",
                    "difference"]),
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
        "conditions.csv": table(condition_rows(results), CONDITION_COLUMNS),
        "seeds.csv": table(outcomes, ("label", "condition", "replicate", "outcome")),
        "index.html": page(results),
    }
    data = {name: text.encode("utf8") for name, text in files.items()}
    data["SHA256SUMS"] = "".join(f"{hashlib.sha256(data[name]).hexdigest()}  {name}\n"
                                 for name in sorted(data)).encode()
    return data


def leaks(data, secrets):
    """Whether any file holds any secret, as stored or in lower case."""
    return any(secret and (secret.encode() in found or secret.lower().encode() in found.lower())
               for found in data.values() for secret in secrets)


def write_report(output, results, outcomes, secrets):
    output = Path(output)
    if output.exists():
        raise ValueError("RESULTS_OUTPUT_EXISTS")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = output.parent / f".{output.name}.{uuid.uuid4().hex}.tmp"
    staging.mkdir()
    try:
        for name, data in rendered(results, outcomes).items():
            (staging / name).write_bytes(data)
        written = {path.name: path.read_bytes() for path in staging.iterdir()}
        if leaks(written, secrets):
            raise ValueError("RESULTS_PRIVACY_SCAN_FAILED")
        os.rename(staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return output

"""The report's public files: results.json, conditions.csv, seeds.csv, a static index.html
and SHA256SUMS, written whole into place. A seed, a seed reference or the salt in any byte,
as stored or in lower case, leaves nothing behind; a rerun writes the same bytes."""

import hashlib
import json
import os
import stat

import pytest
from results_support import COMMIT, CONDITIONS, MODEL, SEEDS, World
from test_launch_pair_run import bh

from balatro_horizons.results import render
from balatro_horizons.results.plan import Condition, verified_files
from balatro_horizons.results.render import (
    CONDITION_COLUMNS,
    PAIRED_COLUMNS,
    PROGRESS_COLUMNS,
    write_report,
)
from balatro_horizons.results.report import Report, report

FILES = ["SHA256SUMS", "conditions.csv", "index.html", "results.json", "seeds.csv"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    for index, seed in enumerate(SEEDS):
        world.run(seed, outcome="WIN" if index % 2 else "GAME_LOSS")
        world.run(seed, "heuristic", outcome="GAME_LOSS")
    return world


def written(path):
    return {name: (path / name).read_bytes() for name in sorted(os.listdir(path))}


def test_the_report_writes_its_five_files_and_a_rerun_writes_the_same_bytes(world, tmp_path):
    first = report(world.data, world.settings, world.plan["plan_id"], tmp_path / "one")
    second = report(world.data, world.settings, world.plan["plan_id"], tmp_path / "two")
    assert sorted(os.listdir(first)) == FILES
    assert written(first) == written(second)
    files = written(first)
    sums = {line.split("  ")[1]: line.split("  ")[0]
            for line in files["SHA256SUMS"].decode().splitlines()}
    assert sums == {name: hashlib.sha256(data).hexdigest() for name, data in files.items()
                    if name != "SHA256SUMS"}
    assert json.loads(files["results.json"])["schema"] == "public-results-v1"
    rows = files["seeds.csv"].decode().splitlines()
    assert rows[0] == "label,condition,replicate,outcome"
    assert len(rows) == 1 + len(SEEDS) * len(CONDITIONS)
    assert f"{world.label(SEEDS[1])},guide,1,win" in rows
    assert f"{world.label(SEEDS[0])},heuristic,1,game_loss" in rows
    assert files["conditions.csv"].decode().splitlines()[0].startswith("name,planned,")


def test_the_page_and_the_csv_show_every_metric_the_results_hold(world, tmp_path):
    files = written(report(world.data, world.settings, world.plan["plan_id"], tmp_path / "out"))
    found = json.loads(files["results.json"])
    page = files["index.html"].decode()

    def section(caption):
        return page.split(f"<caption>{caption}</caption>")[1].split("</table>")[0]

    conditions, pairs = section("Conditions"), section("Seed-paired differences")
    (guide, _), (paired,) = found["conditions"], found["paired_differences"]
    cost = guide["cost_per_valid_game_usd"]
    for table, columns, values in (
            (conditions, CONDITION_COLUMNS, [
                *guide["seed_bootstrap_95"], *guide["missing_outcome_bounds"], cost["mean"],
                cost["median"], cost["max"], f"8: {len(SEEDS)}",
                guide["seed_bootstrap_diagnostic"]["status"]]),
            (pairs, PAIRED_COLUMNS, [*paired["seed_bootstrap_95"],
                                     paired["seed_bootstrap_diagnostic"]["status"]])):
        assert [f"<th>{column}</th>" in table for column in columns] == [True] * len(columns)
        assert None not in values
        for value in values:
            assert f"<td>{value}</td>" in table
    header = files["conditions.csv"].decode().splitlines()[0]
    assert header == ",".join(CONDITION_COLUMNS)
    # Every column has a value in this world, the cost statuses and coverage among them.
    for row in render.condition_rows(found):
        assert [column for column in CONDITION_COLUMNS if row[column] is None] == []


def test_a_compared_pair_s_progress_shows_on_the_page_labelled_secondary(tmp_path, monkeypatch):
    study = [Condition(name=name, agent="player", config=f"configs/study1-{name}.yaml",
                       deck="RED", stake="WHITE", harness_commit=COMMIT,
                       max_episode_cost_usd=1.0, max_batch_cost_usd=2.0)
             for name in ("guide", "rules-only")]
    world = World(tmp_path, monkeypatch, study)
    for index, seed in enumerate(SEEDS):
        world.run(seed, "guide", outcome="GAME_LOSS", ante=3, rounds=6 + index,
                  served=f"{MODEL}-2000-01-01")
        world.run(seed, "rules-only", outcome="GAME_LOSS", ante=2, rounds=6,
                  served=f"{MODEL}-2000-01-01")
    files = written(report(world.data, world.settings, world.plan["plan_id"], tmp_path / "out"))
    page = files["index.html"].decode()
    progress = page.split("<caption>Secondary progress differences</caption>")[1].split(
        "</table>")[0]
    assert [f"<th>{column}</th>" in progress for column in PROGRESS_COLUMNS] == [True] * len(
        PROGRESS_COLUMNS)
    (paired,) = json.loads(files["results.json"])["paired_differences"]
    for name in ("rounds_reached", "ante_reached"):
        measure = paired["secondary"][name]
        assert measure["secondary"] is True
        for value in (name, measure["matched_valid_pairs"], measure["mean_difference"],
                      measure["seed_bootstrap_diagnostic"]["status"]):
            assert f"<td>{value}</td>" in progress
    assert "<td>isolated</td>" in page and "<h2>Secondary: how far each game got</h2>" in page


def test_a_pair_not_compared_is_marked_and_has_no_progress_rows(world, tmp_path):
    page = written(report(world.data, world.settings, world.plan["plan_id"],
                          tmp_path / "out"))["index.html"].decode()
    pairs = page.split("<caption>Seed-paired differences</caption>")[1].split("</table>")[0]
    assert "<td>not compared</td>" in pairs
    progress = page.split("<caption>Secondary progress differences</caption>")[1].split(
        "</table>")[0]
    assert "<td>" not in progress


def test_the_page_is_static_and_fetches_nothing(world, tmp_path):
    page = written(report(world.data, world.settings, world.plan["plan_id"],
                          tmp_path / "out"))["index.html"].decode().lower()
    assert page.startswith("<!doctype html>")
    for fetching in ("<script", "src=", "href=", "<link", "http://", "https://", "url(",
                     "@import"):
        assert fetching not in page


def staged(tmp_path):
    return [name for name in os.listdir(tmp_path) if name.startswith(".")]


@pytest.mark.parametrize("planted", ["seed", "seed-lower", "seed-ref", "salt", "salt-upper"])
def test_a_planted_secret_is_refused_before_any_file_or_directory_is_made(
        world, tmp_path, monkeypatch, planted):
    found = Report(world.data, world.settings, world.plan)
    mapping, salt = verified_files(world.settings, world.data, world.plan)
    secret = {"seed": SEEDS[0], "seed-lower": SEEDS[0].lower(), "seed-ref": world.refs[0],
              "salt": salt.hex(), "salt-upper": salt.hex().upper()}[planted]
    results = found.results()
    results["conditions"][0]["name"] = f"named {secret}"
    # A parent anyone could read a half-written file in.
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)

    def written(*arguments, **options):
        raise AssertionError("a write before the screen")

    for owner, name in ((render.tempfile, "mkdtemp"), (render.Path, "mkdir"),
                        (render.Path, "write_bytes"), (render.os, "rename"),
                        (render.os, "chmod")):
        monkeypatch.setattr(owner, name, written)
    with pytest.raises(ValueError, match="^RESULTS_PRIVACY_SCAN_FAILED$"):
        write_report(shared / "out", results, found.outcomes(), found.secrets)
    monkeypatch.undo()
    assert os.listdir(shared) == []


def test_the_staging_directory_is_owner_only_until_it_is_opened_and_renamed(
        world, tmp_path, monkeypatch):
    found = Report(world.data, world.settings, world.plan)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    modes, write_bytes, rename = [], render.Path.write_bytes, render.os.rename

    def mode(path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def writing(path, data):
        modes.append(("write", mode(path.parent)))
        return write_bytes(path, data)

    def renaming(source, target):
        modes.append(("rename", mode(source)))
        return rename(source, target)

    monkeypatch.setattr(render.Path, "write_bytes", writing)
    monkeypatch.setattr(render.os, "rename", renaming)
    output = write_report(shared / "out", found.results(), found.outcomes(), found.secrets)
    assert modes == [("write", 0o700)] * len(FILES) + [("rename", 0o755)]
    assert os.listdir(shared) == ["out"] and mode(output) == 0o755


def test_a_write_that_fails_once_staging_began_leaves_nothing(world, tmp_path, monkeypatch):
    found = Report(world.data, world.settings, world.plan)
    write_bytes = render.Path.write_bytes

    def failing(path, data):
        if path.name == "results.json":
            raise OSError("stand-in")
        return write_bytes(path, data)

    monkeypatch.setattr(render.Path, "write_bytes", failing)
    with pytest.raises(OSError):
        write_report(tmp_path / "out", found.results(), found.outcomes(), found.secrets)
    assert not (tmp_path / "out").exists() and staged(tmp_path) == []


def test_a_secret_reaching_the_report_through_a_run_fails_it_whole(tmp_path, monkeypatch):
    # Facts written straight to disk, as from before the import's screen or changed by
    # hand, naming a seed in lower case as the served model.
    world = World(tmp_path, monkeypatch)
    world.run(SEEDS[1], served=f"fixture-{SEEDS[0].lower()}")
    assert bh(["--data-dir", world.data, "results", "report", world.plan["plan_id"],
               "--output", tmp_path / "out", "--cloud-config", config(world, tmp_path)]) == 2
    assert not (tmp_path / "out").exists() and staged(tmp_path) == []


def config(world, tmp_path):
    import yaml

    path = tmp_path / "cloud.yaml"
    path.write_text(yaml.safe_dump(json.loads(world.settings.model_dump_json())))
    return path


def test_the_command_writes_the_report_once(world, tmp_path, capsys):
    arguments = ["--data-dir", world.data, "results", "report", world.plan["plan_id"],
                 "--output", tmp_path / "out", "--cloud-config", config(world, tmp_path)]
    assert bh(arguments) == 0
    assert json.loads(capsys.readouterr().out)["output"] == str(tmp_path / "out")
    before = written(tmp_path / "out")
    assert bh(arguments) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "RESULTS_OUTPUT_EXISTS"}
    assert written(tmp_path / "out") == before

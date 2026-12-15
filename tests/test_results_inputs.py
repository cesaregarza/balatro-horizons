"""A results plan over a panel of inputs, each a seed with its own deck and a role.

IDs follow role and order, with no shuffle. The commitment covers each input's ID, seed,
deck and role, and the public plan's list of IDs, decks and roles is checked against the
committed private list. A v1 plan, written by the v1 code before inputs existed, still
loads, verifies and reports byte for byte. Made-up seeds only; the fixture's salt is a
synthetic constant.
"""

import contextlib
import hashlib
import hmac
import json
import os
import shutil
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest
from results_support import COMMIT as COMMIT_AT
from results_support import CONDITIONS as V1_CONDITIONS
from results_support import Clean as CleanAtCommit
from results_support import Reversing, World, historical_configs
from seeded_support import private_root, settings_of

from balatro_horizons.results import compare
from balatro_horizons.results import plan as results_plan
from balatro_horizons.results import report as results_report
from balatro_horizons.results.plan import Condition, fixed, make_plan, verified_files
from balatro_horizons.results.render import write_report

SEEDS = [f"ZZINPUT{index:02d}" for index in range(8)]
COMMIT = "c0" * 20
# Primaries and reserves interleaved, to show IDs follow role and then panel order.
PANEL = [
    {"seed": SEEDS[0], "deck": "RED", "role": "primary"},
    {"seed": SEEDS[1], "deck": "RED", "role": "reserve"},
    {"seed": SEEDS[2], "deck": "GHOST", "role": "primary"},
    {"seed": SEEDS[3], "deck": "RED", "role": "primary"},
    {"seed": SEEDS[4], "deck": "GHOST", "role": "reserve"},
    {"seed": SEEDS[5], "deck": "RED", "role": "reserve"},
]
EXPECTED = [("S01", 0, "RED", "primary"), ("S02", 2, "GHOST", "primary"),
            ("S03", 3, "RED", "primary"), ("R01", 1, "RED", "reserve"),
            ("R02", 4, "GHOST", "reserve"), ("R03", 5, "RED", "reserve")]
CONDITIONS = [Condition(name="arm", agent="heuristic", stake="GOLD", harness_commit=COMMIT)]
FIXTURE = Path(__file__).parent / "fixtures" / "results-plan-v1"
V1_PLAN = "00000000000000000000000000005eed"
SYNTHETIC_SALT = b"SYNTHETIC-TEST-SALT-NOT-SECRET!!"


class Clean:
    def refusals(self):
        return []

    def git(self, *arguments):
        return COMMIT.encode() + b"\n"


@pytest.fixture
def setup(tmp_path):
    root = private_root(tmp_path)
    panel = tmp_path / "operator" / "panel.json"
    panel.parent.mkdir()
    panel.write_text(json.dumps({"inputs": PANEL}))
    return tmp_path / "data", settings_of(seeded_root=str(root)), root, panel


def planned(setup, conditions=CONDITIONS, inputs=None):
    data, settings, root, panel = setup
    if inputs is not None:
        panel.write_text(json.dumps({"inputs": inputs}))
    plan = make_plan(data, settings, conditions, 2, panel=panel, checkout=Clean())
    return plan, root / "results" / plan["plan_id"]


def test_ids_follow_role_and_order_and_the_commitment_covers_each_input(setup):
    plan, folder = planned(setup)
    mapping, _ = verified_files(setup[1], setup[0], plan)
    assert [(entry["label"], SEEDS.index(entry["seed"]), entry["deck"], entry["role"])
            for entry in mapping] == EXPECTED
    assert plan["schema"] == "results-plan-v2"
    assert plan["labels"] == [label for label, *_ in EXPECTED]
    assert plan["inputs"] == [{"id": label, "deck": deck, "role": role}
                              for label, _, deck, role in EXPECTED]
    assert results_plan.primaries(plan) == ["S01", "S02", "S03"]
    assert sorted(os.listdir(folder)) == ["map.json", "salt.json"]
    text = (setup[0] / "results" / plan["plan_id"] / "plan.json").read_text()
    assert not any(seed in text or seed.lower() in text.lower() for seed in SEEDS)


def test_each_deck_is_admitted_and_digested_once_with_the_digest_fixed_gives(
        setup, monkeypatch):
    admitted, refusal = [], results_plan.choice_refusal
    monkeypatch.setattr(results_plan, "choice_refusal", lambda choice, kind: admitted.append(
        choice.deck) or refusal(choice, kind))
    plan, _ = planned(setup)
    assert Counter(admitted) == {"RED": 1, "GHOST": 1}
    (condition,) = plan["conditions"]
    assert condition["deck"] is None and condition["stake"] == "GOLD"
    # One digest per deck, in place of a single one.
    assert "config_digest" not in condition
    assert condition["config_digests"] == {deck: fixed(CONDITIONS[0].model_copy(
        update={"deck": deck}))["config_digest"] for deck in ("GHOST", "RED")}
    assert condition["config_digests"]["RED"] != condition["config_digests"]["GHOST"]


def changed(panel, index, **fields):
    return [item | fields if position == index else item for position, item in enumerate(panel)]


@pytest.mark.parametrize(("inputs", "conditions", "code"), [
    (changed(PANEL, 2, deck="NOT_A_DECK"), CONDITIONS, "RESULTS_INPUT_DECK_UNKNOWN"),
    (changed(PANEL, 3, seed=SEEDS[0]), CONDITIONS, "RESULTS_INPUT_SEED_REPEATED"),
    (changed(PANEL, 4, deck="BLUE"), CONDITIONS, "RESULTS_RESERVE_WITHOUT_PRIMARY"),
    ([item | {"role": "reserve"} for item in PANEL], CONDITIONS,
     "RESULTS_RESERVE_WITHOUT_PRIMARY"),
    (changed(PANEL, 0, role="spare"), CONDITIONS, "RESULTS_INPUTS_INVALID"),
    (changed(PANEL, 0, role=[]), CONDITIONS, "RESULTS_INPUTS_INVALID"),
    (changed(PANEL, 0, label="S09"), CONDITIONS, "RESULTS_INPUTS_INVALID"),
    ([], CONDITIONS, "RESULTS_INPUTS_INVALID"),
    (PANEL, [CONDITIONS[0].model_copy(update={"deck": "RED"})],
     "RESULTS_CONDITION_DECK_SET_BY_INPUTS"),
], ids=["unknown-deck", "seed-twice", "reserve-without-primary", "no-primary", "bad-role",
        "role-not-text",
        "extra-key", "empty", "condition-deck"])
def test_an_input_list_that_can_t_hold_is_refused_with_its_code_and_writes_nothing(
        setup, inputs, conditions, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        planned(setup, conditions, inputs)
    assert not (setup[0] / "results").exists() and not (setup[2] / "results").exists()


def swap(mapping, first, second, field):
    left, right = (next(entry for entry in mapping if entry["label"] == label)
                   for label in (first, second))
    left[field], right[field] = right[field], left[field]


def moved(mapping):
    """R01 and R03, both RED reserves, exchange places in the list."""
    mapping[3], mapping[5] = mapping[5], mapping[3]


PRIVATE_TAMPERS = {
    "deck-changed": (lambda mapping: mapping[0].update(deck="GHOST"),
                     "RESULTS_COMMITMENT_MISMATCH"),
    "reserves-moved": (moved, "RESULTS_MAP_LABELS_NOT_THE_PLAN_S"),
    "reserves-exchanged": (lambda mapping: swap(mapping, "R01", "R03", "seed"),
                           "RESULTS_COMMITMENT_MISMATCH"),
    "primary-and-reserve-swapped": (lambda mapping: swap(mapping, "S01", "R01", "seed"),
                                    "RESULTS_COMMITMENT_MISMATCH"),
    "roles-swapped": (lambda mapping: swap(mapping, "S01", "R01", "role"),
                      "RESULTS_COMMITMENT_MISMATCH"),
    "seed-changed": (lambda mapping: mapping[1].update(seed="ZZINPUTXX"),
                     "RESULTS_COMMITMENT_MISMATCH"),
    "id-repeated": (lambda mapping: mapping[4].update(label="R01"),
                    "RESULTS_MAP_LABELS_REPEATED"),
    "deck-missing": (lambda mapping: mapping[0].pop("deck"), "RESULTS_PLAN_FILES_MALFORMED"),
    "deck-not-text": (lambda mapping: mapping[0].update(deck=7), "RESULTS_PLAN_FILES_MALFORMED"),
    "role-not-text": (lambda mapping: mapping[0].update(role={}),
                      "RESULTS_PLAN_FILES_MALFORMED"),
    "role-unknown": (lambda mapping: mapping[0].update(role="spare"),
                     "RESULTS_PLAN_FILES_MALFORMED"),
}


@pytest.mark.parametrize("case", PRIVATE_TAMPERS)
def test_a_changed_private_list_fails_verification_with_its_code(setup, case):
    plan, folder = planned(setup)
    tamper, code = PRIVATE_TAMPERS[case]
    kept = json.loads((folder / "map.json").read_text())
    tamper(kept["labels"])
    (folder / "map.json").write_text(json.dumps(kept))
    with pytest.raises(ValueError, match=f"^{code}$"):
        verified_files(setup[1], setup[0], plan)


def test_a_v2_plan_relabelled_v1_is_refused(setup):
    plan, _ = planned(setup)
    with pytest.raises(ValueError, match="^RESULTS_PLAN_SCHEMA_NOT_THE_MAP$"):
        verified_files(setup[1], setup[0], {**plan, "schema": "results-plan-v1"})


def test_a_v2_plan_over_a_v1_list_is_refused(setup):
    """Entries holding only a label and a seed, under a plan that claims v2."""
    plan, folder = planned(setup)
    kept = json.loads((folder / "map.json").read_text())
    for entry in kept["labels"]:
        del entry["deck"], entry["role"]
    (folder / "map.json").write_text(json.dumps(kept))
    with pytest.raises(ValueError, match="^RESULTS_PLAN_SCHEMA_NOT_THE_MAP$"):
        verified_files(setup[1], setup[0], plan)


PUBLIC_TAMPERS = {
    "deck-changed": lambda inputs: inputs[1].update(deck="RED"),
    "role-changed": lambda inputs: inputs[3].update(role="primary"),
    "id-repeated": lambda inputs: inputs[2].update(id="S01"),
    "reordered": lambda inputs: inputs.reverse(),
    "dropped": lambda inputs: inputs.pop(),
}


@pytest.mark.parametrize("case", PUBLIC_TAMPERS)
def test_a_changed_public_input_map_fails_against_the_committed_list(setup, case):
    plan, _ = planned(setup)
    PUBLIC_TAMPERS[case](plan["inputs"])
    with pytest.raises(ValueError, match="^RESULTS_PLAN_INPUTS_NOT_THE_MAP$"):
        verified_files(setup[1], setup[0], plan)


def test_the_command_prints_no_private_locator(setup, tmp_path, capsys, monkeypatch):
    import yaml
    from test_launch_pair_run import bh

    data, settings, root, panel = setup
    monkeypatch.setattr(results_plan, "Checkout", lambda root: Clean())
    conditions = tmp_path / "conditions.yaml"
    conditions.write_text(yaml.safe_dump({"conditions": [CONDITIONS[0].model_dump()]}))
    cloud = tmp_path / "cloud.yaml"
    cloud.write_text(yaml.safe_dump(json.loads(settings.model_dump_json())))
    assert bh(["--data-dir", data, "results", "plan", "--conditions", conditions, "--panel",
               panel, "--replicates", 2, "--cloud-config", cloud]) == 0
    out = capsys.readouterr().out
    assert str(root) not in out and str(panel) not in out and "map.json" not in out
    assert json.loads(out)["plan_id"]


class Fixed:
    @staticmethod
    def now(zone=None):
        return datetime(2000, 1, 1, tzinfo=UTC)


def test_the_v1_writer_still_writes_the_fixture_s_plan_byte_for_byte(tmp_path, monkeypatch):
    """The fixture's plan, made again by this code from the same seeds and pinned sources.
    Its conditions hold config digests, so a change to configs/smoke.yaml or
    configs/gpt6-luna-smoke.yaml, or to the shape of the public config, breaks this test and
    the report test below: the fixture is then made again from the code that wrote it."""
    monkeypatch.setattr(results_plan.secrets, "SystemRandom", Reversing)
    monkeypatch.setattr(results_plan, "datetime", Fixed)
    monkeypatch.setattr(results_plan.uuid, "uuid4", lambda: uuid.UUID(int=0x5EED))
    monkeypatch.setattr(results_plan.secrets, "token_bytes", lambda size: SYNTHETIC_SALT)
    root = private_root(tmp_path)
    panel = tmp_path / "panel.json"
    panel.write_text(json.dumps({"seeds": [f"ZZRESULT{index:02d}" for index in range(4)]}))
    data = tmp_path / "data"
    make_plan(data, settings_of(seeded_root=str(root)), V1_CONDITIONS, 2, panel=panel,
              root=historical_configs(tmp_path), checkout=CleanAtCommit())
    written = {"plan.json": data / "results" / V1_PLAN / "plan.json",
               **{name: root / "results" / V1_PLAN / name for name in ("map.json", "salt.json")}}
    fixture = {"plan.json": FIXTURE / "data-dir" / "results" / V1_PLAN / "plan.json",
               **{name: FIXTURE / "private-root" / "results" / V1_PLAN / name
                  for name in ("map.json", "salt.json")}}
    assert {name: path.read_bytes() for name, path in written.items()} == {
        name: path.read_bytes() for name, path in fixture.items()}


def copied_fixture(tmp_path):
    """The fixture's data directory and private root, the root made owner-only as the
    controller keeps it, since git records no modes. The folders are renamed in the
    repository, where data/ and private/ are ignored, and the root's marker, which the
    controller writes on first use, is left out of it."""
    shutil.copytree(FIXTURE / "data-dir", tmp_path / "data")
    root = tmp_path / "private"
    shutil.copytree(FIXTURE / "private-root", root)
    for path in [root, *root.rglob("*")]:
        path.chmod(0o700 if path.is_dir() else 0o600)
    return tmp_path / "data", settings_of(seeded_root=str(root))


def test_a_v1_plan_written_by_the_v1_code_reports_as_it_did(tmp_path, monkeypatch):
    monkeypatch.setattr(results_report, "Checkout", CleanAtCommit)
    data, settings = copied_fixture(tmp_path)
    plan = json.loads((data / "results" / V1_PLAN / "plan.json").read_text())
    assert plan["schema"] == "results-plan-v1"
    mapping, salt = verified_files(settings, data, plan)
    assert salt == SYNTHETIC_SALT and all(set(entry) == {"label", "seed"} for entry in mapping)
    written = results_report.report(data, settings, V1_PLAN, tmp_path / "report")
    names = sorted(path.name for path in (FIXTURE / "report").iterdir())
    assert sorted(path.name for path in written.iterdir()) == names
    for name in names:
        assert (written / name).read_bytes() == (FIXTURE / "report" / name).read_bytes(), name


STUDY_CONDITIONS = [
    Condition(name=name, agent="player", config=f"configs/study1-{name}.yaml", stake="GOLD",
              harness_commit=COMMIT_AT, max_episode_cost_usd=1.0, max_batch_cost_usd=2.0)
    for name in ("guide", "rules-only")]


def v2_world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch, conditions=STUDY_CONDITIONS, replicates=2,
                 inputs=PANEL)


def written_report(world, tmp_path):
    found = results_report.Report(world.data, world.settings, world.plan)
    out = write_report(tmp_path / "report", found.results(), found.outcomes(), found.secrets)
    return found, {path.name: path.read_bytes() for path in out.iterdir()}


def test_a_v2_report_counts_primaries_per_deck_and_names_its_panel(tmp_path, monkeypatch):
    world = v2_world(tmp_path, monkeypatch)
    world.run(SEEDS[0], "guide", outcome="WIN")
    world.run(SEEDS[2], "guide", outcome="GAME_LOSS")
    world.run(SEEDS[3], "rules-only", outcome="WIN")
    reserve = world.run(SEEDS[1], "guide", outcome="WIN")
    found, files = written_report(world, tmp_path)
    results = found.results()
    guide = results["conditions"][0]
    assert guide["planned"] == 3 * 2 and (guide["valid"], guide["wins"]) == (2, 1)
    assert guide["decks"] == {"GHOST": {"planned": 2, "attempts": 1, "valid": 1, "wins": 0},
                              "RED": {"planned": 4, "attempts": 1, "valid": 1, "wins": 1}}
    assert results["panel"] == {
        "screened_mix": {"GHOST": {"primary": 1, "reserve": 1},
                         "RED": {"primary": 2, "reserve": 2}},
        "headline": "A result for this screened, deck-weighted panel, not random Gold."}
    assert results["plan"]["inputs"] == world.plan["inputs"]
    assert {"run_id": reserve, "reason": "reserve_not_substituted"} in results["unplanned_runs"]
    # Slots are paired by input ID and replicate; a reserve has none.
    assert {row["label"] for row in found.outcomes()} == {"S01", "S02", "S03"}
    page = files["index.html"].decode()
    assert "not random Gold" in page and "Per-deck counts" in page
    private = [*SEEDS, *world.refs, SYNTHETIC_SALT.hex(), found.salt.hex(), str(world.root)]
    for name, data in files.items():
        text = data.decode().lower()
        assert not [item for item in private if item.lower() in text], name


@pytest.mark.parametrize(("pair", "deck", "matched"), [
    (("RED", "GOLD"), "RED", True), (None, "RED", True),
    (("GHOST", "GOLD"), "GHOST", False), (None, "GHOST", False),
    (("GHOST", "GOLD"), "RED", False)],
    ids=["right", "right-no-pair", "wrong", "wrong-no-pair", "wrong-pair-right-digest"])
def test_a_run_on_another_deck_than_its_input_s_doesn_t_match(
        tmp_path, monkeypatch, pair, deck, matched):
    world = v2_world(tmp_path, monkeypatch)
    digest = world.conditions["guide"]["config_digests"][deck]
    run_id = world.run(SEEDS[0], "guide", pair=pair, digest=digest)
    found = results_report.Report(world.data, world.settings, world.plan)
    unplanned = {item["run_id"]: item["reason"] for item in found.unplanned}
    assert (run_id not in unplanned) == matched
    if not matched:
        assert unplanned[run_id] == "condition_not_in_plan"


@pytest.mark.parametrize("tampered", ["GHOST", "RED"])
def test_a_per_input_condition_s_effort_needs_every_deck_s_digest(
        tmp_path, monkeypatch, tampered):
    world = v2_world(tmp_path, monkeypatch)
    found = results_report.Report(world.data, world.settings, world.plan)
    guide = world.conditions["guide"]
    effort = compare.reasoning_effort(guide, CleanAtCommit())
    assert effort not in (None, compare.UNKNOWN)
    assert compare.reasoning_effort(
        {**guide, "config_digests": {**guide["config_digests"], tampered: "0" * 64}},
        CleanAtCommit()) == compare.UNKNOWN
    settings = found.settings(guide)
    assert settings["deck"] == {label: deck for label, _, deck, _ in EXPECTED}
    kind = compare.comparison(settings, found.settings(world.conditions["rules-only"]))
    assert (kind["kind"], kind["axis"]) == ("confounded", "knowledge_condition")


def test_decks_that_give_different_efforts_read_unknown(tmp_path, monkeypatch):
    world = v2_world(tmp_path, monkeypatch)
    efforts = {"GHOST": "low", "RED": "high"}
    monkeypatch.setattr(compare, "deck_effort",
                        lambda data, condition, deck, expected: efforts[deck])
    assert compare.reasoning_effort(world.conditions["guide"], CleanAtCommit()) == (
        compare.UNKNOWN)
    efforts["GHOST"] = "high"
    assert compare.reasoning_effort(world.conditions["guide"], CleanAtCommit()) == "high"


def test_a_v2_page_counts_primaries_and_reserves_apart(tmp_path, monkeypatch):
    world = v2_world(tmp_path, monkeypatch)
    _, files = written_report(world, tmp_path)
    assert ": 3 primary seeds and 3 reserves, 2 replicates" in files["index.html"].decode()


@contextlib.contextmanager
def refused(code):
    """Expect a refusal naming `code`. Code from before the study policy accepts what it
    should refuse, and the test then fails by assertion rather than by pytest's own error."""
    try:
        yield
    except ValueError as error:
        assert code in str(error), f"refused {error}, not {code}"
    else:
        raise AssertionError(f"accepted where {code} was due")


def with_policy(setup, policy, inputs=PANEL):
    setup[3].write_text(json.dumps({"inputs": inputs, "study_policy": policy}))
    return make_plan(setup[0], setup[1], CONDITIONS, 2, panel=setup[3], checkout=Clean())


def rewritten(setup, plan, **fields):
    """The plan as its public file would read with `fields` over it, or removed for None."""
    found = {**plan, **fields}
    return {key: value for key, value in found.items() if value is not None}


def test_a_declared_policy_is_named_and_committed_beside_the_inputs(setup):
    plan = with_policy(setup, "no-soul-v1")
    assert plan.get("study_policy") == "no-soul-v1"
    mapping, salt = verified_files(setup[1], setup[0], plan)
    ordered = sorted(mapping, key=lambda entry: entry["label"])
    expected = hmac.new(salt, results_plan.canonical_json(
        {"inputs": ordered, "study_policy": "no-soul-v1"}).encode(), hashlib.sha256)
    assert plan["commitment"]["value"] == expected.hexdigest()


def test_a_policy_stripped_or_changed_after_the_plan_fails_its_commitment(setup, monkeypatch):
    plan = with_policy(setup, "no-soul-v1")
    with refused("RESULTS_COMMITMENT_MISMATCH"):
        verified_files(setup[1], setup[0], rewritten(setup, plan, study_policy=None))
    monkeypatch.setattr(results_plan, "STUDY_POLICIES", frozenset({"no-soul-v1", "other-v1"}))
    with refused("RESULTS_COMMITMENT_MISMATCH"):
        verified_files(setup[1], setup[0], rewritten(setup, plan, study_policy="other-v1"))


def test_an_unknown_policy_is_refused_when_the_plan_is_made_and_when_it_is_read(setup):
    with refused("RESULTS_STUDY_POLICY_UNKNOWN"):
        with_policy(setup, "no-soul-v2")
    plan = with_policy(setup, "no-soul-v1")
    with refused("RESULTS_STUDY_POLICY_UNKNOWN"):
        verified_files(setup[1], setup[0], rewritten(setup, plan, study_policy="no-soul-v2"))


def test_a_policy_is_a_v2_plan_s_only(setup, tmp_path, monkeypatch):
    setup[3].write_text(json.dumps({"seeds": SEEDS[:3], "study_policy": "no-soul-v1"}))
    with refused("RESULTS_STUDY_POLICY_NEEDS_INPUTS"):
        make_plan(setup[0], setup[1], CONDITIONS, 1, panel=setup[3], checkout=Clean())
    monkeypatch.setattr(results_report, "Checkout", CleanAtCommit)
    data, settings = copied_fixture(tmp_path / "v1")
    plan = json.loads((data / "results" / V1_PLAN / "plan.json").read_text())
    with refused("RESULTS_STUDY_POLICY_NEEDS_INPUTS"):
        verified_files(settings, data, {**plan, "study_policy": "no-soul-v1"})


def test_a_policy_plan_names_each_config_as_its_launch_records_it(setup):
    setup[3].write_text(json.dumps({"inputs": PANEL, "study_policy": "no-soul-v1"}))
    bent = [CONDITIONS[0].model_copy(update={"config": "configs/./smoke.yaml"})]
    with refused("RESULTS_CONFIG_PATH_NOT_CANONICAL"):
        make_plan(setup[0], setup[1], bent, 2, panel=setup[3], checkout=Clean())
    plan = with_policy(setup, "no-soul-v1")
    renamed = [{**plan["conditions"][0], "config": "./configs/smoke.yaml"}]
    with refused("RESULTS_CONFIG_PATH_NOT_CANONICAL"):
        verified_files(setup[1], setup[0], rewritten(setup, plan, conditions=renamed))


def test_a_v2_plan_without_a_policy_commits_to_its_list_alone(setup):
    plan, _ = planned(setup)
    assert "study_policy" not in plan
    mapping, salt = verified_files(setup[1], setup[0], plan)
    ordered = sorted(mapping, key=lambda entry: entry["label"])
    assert plan["commitment"]["value"] == hmac.new(
        salt, results_plan.canonical_json(ordered).encode(), hashlib.sha256).hexdigest()

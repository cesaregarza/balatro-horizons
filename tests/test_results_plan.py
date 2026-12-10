"""`bh results plan`: the conditions, seeds and replicates fixed before any launch.

Labels come from a random permutation, never from the seeds. The commitment verifies against
the private list and salt, which are created exclusively at 0600 under the private root, and
the public plan holds neither. A condition's config digest is the one its runs freeze.
"""

import hashlib
import hmac
import json
import os
import stat
from types import SimpleNamespace

import pytest
import yaml
from seeded_support import private_root, settings_of
from test_launch_pair_run import bh

from balatro_horizons.cli.batch import apply_pair
from balatro_horizons.cloud.worker.episode import KindStages
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.observations.projection import canonical_json
from balatro_horizons.results import plan as results_plan
from balatro_horizons.results.plan import Condition, commitment, make_plan, verified_files
from balatro_horizons.storage.journal import Store, digest

# Made-up seeds, never real ones.
SEEDS = [f"ZZPLAN{index:02d}" for index in range(12)]
COMMIT = "c0" * 20
CONDITIONS = [
    Condition(name="guide", agent="heuristic", deck="PLASMA", stake="GOLD", harness_commit=COMMIT),
    Condition(name="baseline", agent="heuristic", harness_commit=COMMIT),
]


@pytest.fixture(autouse=True)
def umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@pytest.fixture
def setup(tmp_path):
    root = private_root(tmp_path)
    panel = tmp_path / "operator" / "panel.json"
    panel.parent.mkdir()
    panel.write_text(json.dumps({"seeds": SEEDS}))
    return tmp_path / "data", settings_of(seeded_root=str(root)), root, panel


class Clean:
    """Stands in for the checkout: a clean tree, or a dirty one, at `commit`."""

    def __init__(self, commit=COMMIT, dirty=False):
        self.commit, self.dirty = commit, dirty

    def refusals(self):
        return ["HARNESS_TREE_DIRTY"] if self.dirty else []

    def git(self, *arguments):
        assert arguments == ("rev-parse", "--verify", "HEAD^{commit}")
        return self.commit.encode() + b"\n"


def planned(setup, conditions=CONDITIONS, **options):
    data, settings, root, panel = setup
    options = {"panel": panel} | options if "count" not in options else options
    plan = make_plan(data, settings, conditions, 2, checkout=Clean(), **options)
    return plan, root / "results" / plan["plan_id"]


class Reversing:
    """Stands in for the system's random source: its shuffle reverses."""

    def shuffle(self, items):
        items.reverse()


def test_the_labels_come_from_the_system_random_permutation(setup, monkeypatch):
    monkeypatch.setattr(results_plan.secrets, "SystemRandom", Reversing)
    plan, _ = planned(setup)
    mapping, _ = verified_files(setup[1], setup[0], plan)
    assert [entry["label"] for entry in mapping] == [f"S{index:02d}" for index in range(1, 13)]
    assert [entry["seed"] for entry in mapping] == SEEDS[::-1]
    assert plan["labels"] == [entry["label"] for entry in mapping]


def test_two_plans_of_the_same_seeds_label_them_differently(setup):
    orders = {tuple(entry["seed"] for entry in verified_files(
        setup[1], setup[0], planned(setup)[0])[0]) for _ in range(3)}
    assert len(orders) > 1


def test_the_commitment_verifies_against_the_private_files_and_needs_the_salt(setup):
    plan, folder = planned(setup)
    mapping, salt = verified_files(setup[1], setup[0], plan)
    assert len(salt) == 32 and sorted(entry["seed"] for entry in mapping) == sorted(SEEDS)
    ordered = canonical_json(sorted(mapping, key=lambda entry: entry["label"])).encode()
    expected = hmac.new(salt, ordered, hashlib.sha256).hexdigest()
    assert plan["commitment"] == {"algorithm": "HMAC-SHA256", "salt_bytes": 32,
                                  "value": expected}
    assert commitment(salt, mapping) == expected
    assert commitment(bytes(32), mapping) != expected
    assert hashlib.sha256(ordered).hexdigest() != expected


@pytest.fixture
def creations(monkeypatch):
    created, chmods, original = {}, [], os.open

    def opening(path, flags, *arguments, **options):
        descriptor = original(path, flags, *arguments, **options)
        if flags & os.O_CREAT:
            created[os.fspath(path)] = (flags, stat.S_IMODE(os.fstat(descriptor).st_mode))
        return descriptor

    monkeypatch.setattr(os, "open", opening)
    for name in ("chmod", "fchmod", "lchmod"):
        monkeypatch.setattr(os, name, lambda *arguments, name=name, **options:
                            chmods.append(name), raising=False)
    return created, chmods


@pytest.mark.parametrize("source", ["panel", "generated"])
def test_the_private_files_are_created_exclusively_at_0600(setup, creations, source):
    created, chmods = creations
    plan, folder = planned(setup, **({"count": 5} if source == "generated" else {}))
    names = ["map.json", "salt.json"] + (["panel.json"] if source == "generated" else [])
    exclusive = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    for name in names:
        path = os.fspath(folder / name)
        assert path in created, f"no creation observed for {name}"
        flags, mode = created[path]
        assert flags & exclusive == exclusive and mode == 0o600
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert sorted(os.listdir(folder)) == sorted(names)
    assert chmods == []


def test_generated_seeds_come_from_the_existing_generator(setup, monkeypatch):
    calls, generate = [], results_plan.seed_panel
    monkeypatch.setattr(results_plan, "seed_panel",
                        lambda path, count: calls.append(count) or generate(path, count))
    plan, folder = planned(setup, count=5)
    assert calls == [5] and plan["labels"] == ["S01", "S02", "S03", "S04", "S05"]
    generated = json.loads((folder / "panel.json").read_text())["seeds"]
    assert sorted(entry["seed"] for entry in verified_files(
        setup[1], setup[0], plan)[0]) == sorted(generated)


def test_the_public_plan_fixes_the_conditions_and_holds_nothing_private(setup):
    plan, _ = planned(setup)
    data, settings = setup[0], setup[1]
    path = data / "results" / plan["plan_id"] / "plan.json"
    assert json.loads(path.read_text()) == plan
    assert set(plan) == {"schema", "plan_id", "created_at", "conditions", "labels",
                         "replicates", "commitment"}
    assert (plan["schema"], plan["replicates"]) == ("results-plan-v1", 2)
    guide, baseline = plan["conditions"]
    config = load_config(ROOT / "configs/smoke.yaml")
    apply_pair(config, "PLASMA", "GOLD")
    assert guide == {"name": "guide", "agent": "heuristic", "model": None,
                     "config": "configs/smoke.yaml", "deck": "PLASMA", "stake": "GOLD",
                     "harness_commit": COMMIT, "max_episode_cost_usd": None,
                     "max_batch_cost_usd": None, "config_digest": digest(config.public()),
                     "knowledge_condition": config.skills}
    plain = load_config(ROOT / "configs/smoke.yaml")
    assert (baseline["deck"], baseline["stake"]) == (plain.environment.deck,
                                                     plain.environment.stake)
    mapping, salt = verified_files(settings, data, plan)
    text = path.read_text()
    for private in [entry["seed"] for entry in mapping] + [salt.hex()]:
        assert private not in text and private.lower() not in text.lower()


def test_a_condition_s_digest_is_the_one_its_runs_freeze(setup, tmp_path, capsys):
    """An offline run of the condition, as the worker runs it, records the same digest."""
    plan, _ = planned(setup)
    store = tmp_path / "store"
    assert bh(["--data-dir", store, "run", "--offline", "--agent", "heuristic", "--config",
               ROOT / "configs/smoke.yaml", "--deck", "PLASMA", "--stake", "GOLD"]) == 0
    (listed,) = Store(store).list_episodes()
    manifest = Store(store).manifest(listed["episode_id"])
    assert digest(manifest["config"]) == plan["conditions"][0]["config_digest"]


def test_a_paid_condition_s_digest_is_the_one_its_worker_s_flags_give(setup, tmp_path, capsys):
    """The worker's own `bh run` arguments for a model run, with its caps, give the config
    the plan fixed; a dry run prints that config without calling anything."""
    paid = Condition(name="luna", agent="luna6", config="configs/gpt6-luna-smoke.yaml",
                     deck="PLASMA", stake="GOLD", harness_commit=COMMIT,
                     max_episode_cost_usd=1.5, max_batch_cost_usd=4.0)
    plan, _ = planned(setup, conditions=[paid])
    (condition,) = plan["conditions"]
    assert condition["model"] == load_config(ROOT / paid.config).models["luna6"].model
    job = SimpleNamespace(config=paid.config, agent=paid.agent, max_episode_cost_usd=1.5,
                          max_batch_cost_usd=4.0)
    stages = SimpleNamespace(setup=SimpleNamespace(harness=ROOT), store=tmp_path / "store",
                             worker=SimpleNamespace(job=job, seeded=False), model_run=True,
                             token="stand-in", socket=tmp_path / "model.sock",
                             pair={"deck": "PLASMA", "stake": "GOLD"})
    arguments, _ = KindStages.arguments(stages)
    assert "--allow-paid" in arguments
    capsys.readouterr()
    assert bh([*arguments, "--dry-run"]) == 0
    config = json.loads(capsys.readouterr().out)["config"]
    assert config["budgets"]["paid_calls_enabled"] is True
    assert digest(config) == condition["config_digest"]


STUDY = {"guide": "balatro-guide-v1", "rules-only": "none"}


def study_file(name):
    return yaml.safe_load((ROOT / "configs" / f"study1-{name}.yaml").read_text())


def test_the_study_configs_differ_only_in_their_knowledge_condition():
    guide, rules_only = (study_file(name) for name in STUDY)
    assert (guide.pop("skills"), rules_only.pop("skills")) == tuple(STUDY.values())
    assert guide == rules_only


def test_the_study_model_entry_is_the_smoke_config_s_field_for_field():
    smoke = yaml.safe_load((ROOT / "configs" / "gpt6-luna-smoke.yaml").read_text())
    for name in STUDY:
        assert study_file(name)["models"] == {"player": smoke["models"]["luna6"]}


def test_both_study_conditions_admit_and_differ_only_in_knowledge_and_digest():
    found = {name: results_plan.fixed(Condition(
        name=name, agent="player", config=f"configs/study1-{name}.yaml", deck="RED",
        stake="WHITE", harness_commit=COMMIT, max_episode_cost_usd=1.0,
        max_batch_cost_usd=2.0)) for name in STUDY}
    assert {name: row["knowledge_condition"] for name, row in found.items()} == STUDY
    assert found["guide"]["model"] == found["rules-only"]["model"] == "gpt-6-luna"
    assert found["guide"]["config_digest"] != found["rules-only"]["config_digest"]


@pytest.mark.parametrize(("case", "code"), [
    ("model-without-caps", "MODEL_RUN_NOT_PAID"), ("heuristic-with-caps", "MODEL_RUN_NOT_PAID"),
    ("random-legal", "MODEL_AGENT_UNKNOWN"), ("unknown-deck", "UNKNOWN_DECK"),
    ("cap-below-reservation", "EPISODE_CAP_BELOW_RESERVATION")])
def test_a_condition_the_cloud_would_refuse_is_refused_with_its_code(setup, case, code):
    paid = {"config": "configs/gpt6-luna-smoke.yaml", "max_episode_cost_usd": 1.5,
            "max_batch_cost_usd": 4.0}
    condition = Condition(name="arm", harness_commit=COMMIT, **{
        "model-without-caps": paid | {"agent": "luna6", "max_batch_cost_usd": None},
        "heuristic-with-caps": paid | {"agent": "heuristic", "config": "configs/smoke.yaml"},
        "random-legal": paid | {"agent": "random_legal"},
        "unknown-deck": {"agent": "heuristic", "deck": "NOT_A_DECK"},
        "cap-below-reservation": paid | {"agent": "luna6", "max_episode_cost_usd": 0.25},
    }[case])
    with pytest.raises(ValueError, match=f"^{code}$"):
        planned(setup, conditions=[condition])
    assert not (setup[0] / "results").exists()


@pytest.mark.parametrize(("checkout", "code"), [
    (Clean("d1" * 20), "RESULTS_HARNESS_COMMIT_NOT_HEAD"),
    (Clean(dirty=True), "HARNESS_TREE_DIRTY")], ids=["other-commit", "dirty-tree"])
def test_a_plan_is_made_only_from_a_clean_checkout_at_its_conditions_commit(
        setup, checkout, code):
    data, settings, root, panel = setup
    with pytest.raises(ValueError, match=code):
        make_plan(data, settings, CONDITIONS, 2, panel=panel, checkout=checkout)
    assert not (data / "results").exists() and not (root / "results").exists()


def files_under(path):
    return sorted(str(item.relative_to(path)) for item in path.rglob("*") if item.is_file())


@pytest.mark.parametrize("source", ["panel", "count"])
def test_a_public_field_holding_a_seed_is_refused_before_any_file_is_left(
        setup, tmp_path, monkeypatch, source):
    data, settings, root, panel = setup
    writes, write_private = [], results_plan._write_private

    def recorded(path, value):
        writes.append(path.name)
        return write_private(path, value)

    monkeypatch.setattr(results_plan, "_write_private", recorded)
    if source == "count":
        # The generator's panel, with seeds the test knows.
        monkeypatch.setattr(results_plan, "seed_panel", lambda path, count: results_plan
                            ._write_private(path, {"seeds": SEEDS[:count]}))
    # The root's own marker is made on first use, as by any seeded command.
    results_plan.private_root(settings, data / "cloud")
    before = files_under(tmp_path)
    planted = Condition(name=SEEDS[1].lower(), agent="heuristic", harness_commit=COMMIT)
    options = {"panel": panel} if source == "panel" else {"count": 3}
    with pytest.raises(ValueError, match="^RESULTS_PLAN_PRIVACY_SCAN_FAILED$"):
        make_plan(data, settings, [planted], 2, checkout=Clean(), **options)
    # Only a generated panel is written before the screen, and the refusal removes it.
    assert writes == ([] if source == "panel" else ["panel.json"])
    assert files_under(tmp_path) == before
    assert not (data / "results").exists()


def test_the_screened_bytes_are_the_plan_s_and_the_replicates_have_no_upper_cap(setup):
    data, settings, root, panel = setup
    plan = make_plan(data, settings, CONDITIONS, 25, panel=panel, checkout=Clean())
    path = data / "results" / plan["plan_id"] / "plan.json"
    assert path.read_bytes() == (canonical_json(plan) + "\n").encode()
    assert plan["replicates"] == 25


@pytest.mark.parametrize("case", ["repeated-seed", "both-sources", "neither-source",
                                  "no-replicates"])
def test_a_plan_that_can_t_hold_is_refused_and_writes_nothing_public(setup, case):
    data, settings, root, panel = setup
    if case == "repeated-seed":
        panel.write_text(json.dumps({"seeds": SEEDS[:2] + SEEDS[:1]}))
    options = {"repeated-seed": {"panel": panel}, "both-sources": {"panel": panel, "count": 3},
               "neither-source": {}, "no-replicates": {"panel": panel}}[case]
    with pytest.raises(ValueError):
        make_plan(data, settings, CONDITIONS, 0 if case == "no-replicates" else 2,
                  checkout=Clean(), **options)
    assert not (data / "results").exists()


def test_the_command_writes_the_plan_and_prints_its_id(setup, tmp_path, capsys, monkeypatch):
    data, settings, root, panel = setup
    monkeypatch.setattr(results_plan, "Checkout", lambda root: Clean())
    conditions = tmp_path / "conditions.yaml"
    conditions.write_text(yaml.safe_dump(
        {"conditions": [condition.model_dump() for condition in CONDITIONS]}))
    cloud = tmp_path / "cloud.yaml"
    cloud.write_text(yaml.safe_dump(json.loads(settings.model_dump_json())))
    assert bh(["--data-dir", data, "results", "plan", "--conditions", conditions, "--panel",
               panel, "--replicates", 2, "--cloud-config", cloud]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert (data / "results" / printed["plan_id"] / "plan.json").exists()
    assert bh(["--data-dir", data, "results", "plan", "--conditions", conditions, "--count",
               3, "--replicates", 0, "--cloud-config", cloud]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "RESULTS_PLAN_INVALID"}

"""The machine file: where this machine's game runs, merged into every config's environment.
Each test writes its own files in a temporary directory, never in the checkout's private/."""

from unittest.mock import Mock

import pytest
import yaml

from balatro_horizons import config as config_module
from balatro_horizons import service
from balatro_horizons.config import ROOT, Config, load_config

MACHINE = {"platform": "linux", "runtime": "/srv/player/game", "launch_timeout_seconds": 180}


def write_yaml(path, value):
    path.write_text(yaml.safe_dump(value))
    return path


@pytest.fixture
def machine(tmp_path):
    return write_yaml(tmp_path / "machine.yaml", MACHINE)


def test_the_file_sets_every_configs_environment(machine):
    for name in ("pilot", "smoke"):
        environment = load_config(ROOT / f"configs/{name}.yaml", machine=machine).environment
        assert environment.platform == "linux"
        assert environment.runtime == "/srv/player/game"
        assert environment.launch_timeout_seconds == 180
    # The config's own environment fields stay as it sets them.
    assert load_config(ROOT / "configs/smoke.yaml", machine=machine).environment.stake == "WHITE"


def test_the_fixed_config_paths_read_the_checkouts_machine_file(machine, monkeypatch):
    assert config_module.MACHINE_FILE == ROOT / "private/machine.yaml"
    monkeypatch.setattr(config_module, "MACHINE_FILE", machine)
    assert load_config(ROOT / "configs/pilot.yaml").environment.platform == "linux"


def test_each_episode_records_the_merged_values(machine, store):
    config = load_config(ROOT / "configs/smoke.yaml", machine=machine)
    summary = service.RunService(store, Mock()).execute(config, "heuristic", "SEED", offline=True)
    recorded = store.manifest(summary["episode_id"], True)["config"]["environment"]
    assert {name: recorded[name] for name in MACHINE} == MACHINE


def test_with_no_file_nothing_changes(tmp_path):
    path = ROOT / "configs/smoke.yaml"
    absent = tmp_path / "machine.yaml"
    assert load_config(path, machine=absent) == Config.model_validate(
        yaml.safe_load(path.read_text())
    )
    assert load_config(path, machine=absent).environment.platform == "windows"


@pytest.mark.parametrize("field", ["stake", "colour"])
def test_an_unknown_field_is_refused(tmp_path, field):
    machine = write_yaml(tmp_path / "machine.yaml", {**MACHINE, field: "WHITE"})
    with pytest.raises(ValueError, match="^MACHINE_FILE_UNKNOWN_FIELD$"):
        load_config(ROOT / "configs/pilot.yaml", machine=machine)


@pytest.mark.parametrize("value", [None, ["platform"], "linux"])
def test_a_file_that_is_not_a_mapping_is_refused(tmp_path, value):
    machine = write_yaml(tmp_path / "machine.yaml", value)
    with pytest.raises(ValueError, match="^MACHINE_FILE_INVALID$"):
        load_config(ROOT / "configs/pilot.yaml", machine=machine)


@pytest.mark.parametrize("field,value", [
    ("platform", "linux"), ("runtime", "/srv/other"), ("launch_timeout_seconds", 60),
])
def test_a_config_that_sets_a_machine_field_itself_is_refused(tmp_path, machine, field, value):
    raw = yaml.safe_load((ROOT / "configs/smoke.yaml").read_text())
    raw["environment"] = {**raw.get("environment", {}), field: value}
    path = write_yaml(tmp_path / "config.yaml", raw)
    with pytest.raises(ValueError, match="^MACHINE_FILE_CONFLICT$"):
        load_config(path, machine=machine)
    # Without the file, the config's own value stands.
    assert getattr(load_config(path, machine=tmp_path / "absent.yaml").environment, field) == value

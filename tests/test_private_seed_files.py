"""Seed panels and a batch's private.json hold seeds in clear, so each is created at 0600:
exclusively, with the mode set as the file is created, never written wider and tightened
after. plan.json is public and keeps the default mode. Missing parents are created as
before, and no parent's mode changes.

The umask is pinned to 022, the common default, so a file left at the default mode reads
0644 on any machine.
"""

import json
import os
import stat

import pytest
from fastapi.testclient import TestClient

from balatro_horizons.api import create_app
from balatro_horizons.cli import main
from balatro_horizons.evaluation.batches import plan_batch, seed_panel
from balatro_horizons.storage.journal import atomic_json

PANEL = {"split": "development", "seeds": ["S0", "S1"]}


@pytest.fixture(autouse=True)
def umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def batch_files(store, config):
    plan = plan_batch(store, config, PANEL, ["heuristic"], replicates=1)
    folder = store.root / "batches" / plan["batch_id"]
    return folder / "plan.json", folder / "private.json"


def cli_panel(tmp_path, store, config, monkeypatch):
    path = tmp_path / "panels" / "cli.json"
    assert main(["--data-dir", str(store.root), "seeds", "--output", str(path),
                 "--count", "3"]) == 0
    return path


def api_panel(tmp_path, store, config, monkeypatch):
    import balatro_horizons.api as api_module

    monkeypatch.setattr(api_module, "ROOT", tmp_path)
    with TestClient(create_app(store.root, config)) as client:
        token = client.get("/api/bootstrap").json()["operator_token"]
        made = client.post("/api/panels", headers={"X-BH-Operator": token},
                           json={"count": 3})
    assert made.status_code == 200
    return store.root / "panels" / f"{made.json()['panel_id']}.json"


@pytest.mark.parametrize("make", [cli_panel, api_panel], ids=["cli", "api"])
def test_a_seed_panel_is_created_at_0600_from_the_cli_and_the_api(
        tmp_path, store, config, monkeypatch, capsys, make):
    path = make(tmp_path, store, config, monkeypatch)
    assert len(json.loads(path.read_text())["seeds"]) == 3
    assert mode(path) == 0o600


def test_a_batch_s_private_file_is_created_at_0600_and_its_plan_is_not(store, config):
    plan, private = batch_files(store, config)
    assert mode(private) == 0o600
    assert mode(plan) == 0o644


@pytest.fixture
def creations(monkeypatch):
    """Each file os.open creates, with its mode read from the new descriptor, and every
    chmod made by path or descriptor."""
    created, chmods, original = {}, [], os.open

    def opening(path, flags, *arguments, **options):
        descriptor = original(path, flags, *arguments, **options)
        if flags & os.O_CREAT:
            created[os.fspath(path)] = stat.S_IMODE(os.fstat(descriptor).st_mode)
        return descriptor

    monkeypatch.setattr(os, "open", opening)
    for name in ("chmod", "fchmod", "lchmod"):
        monkeypatch.setattr(os, name, lambda *arguments, name=name, **options:
                            chmods.append((name, arguments)), raising=False)
    return created, chmods


def test_the_mode_is_set_when_the_file_is_created_and_never_changed(
        tmp_path, store, config, creations):
    created, chmods = creations
    panel = tmp_path / "panel.json"
    seed_panel(panel, 2)
    _, private = batch_files(store, config)
    for path in (panel, private):
        assert os.fspath(path) in created, f"no creation observed for {path.name}"
        assert created[os.fspath(path)] == 0o600
    assert chmods == []


def test_a_second_write_to_a_panel_path_still_raises(tmp_path):
    path = tmp_path / "panel.json"
    seed_panel(path, 2)
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        seed_panel(path, 2)
    assert path.read_bytes() == before


def test_the_bytes_are_those_atomic_json_writes(tmp_path, store, config):
    panel = tmp_path / "panel.json"
    seed_panel(panel, 3)
    _, private = batch_files(store, config)
    for path in (panel, private):
        again = tmp_path / "again" / path.name
        atomic_json(again, json.loads(path.read_text()), immutable=True)
        assert path.read_bytes() == again.read_bytes()


def test_a_parent_directory_keeps_its_mode(tmp_path, store, config):
    existing = tmp_path / "shared"
    existing.mkdir(mode=0o755)
    seed_panel(existing / "panel.json", 2)
    seed_panel(tmp_path / "new" / "deeper" / "panel.json", 2)
    _, private = batch_files(store, config)
    assert mode(existing) == 0o755
    assert mode(tmp_path / "new") == mode(tmp_path / "new" / "deeper") == 0o755
    assert mode(private.parent) == mode(store.root / "batches") == 0o755

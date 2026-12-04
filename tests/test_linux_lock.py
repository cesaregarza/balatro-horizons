"""The Linux lock command, offline: the runtime and both locks are in a temporary directory,
and the effective user, the run user's account and file ownership are stand-ins. Nothing
here runs a command or the game, or writes in the checkout's private/."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from balatro_horizons import config as config_module
from balatro_horizons.cli import main
from balatro_horizons.game import linux_bridge
from balatro_horizons.game.contract import NativeFailure
from balatro_horizons.game.environment import GAME_EXECUTABLE, Environment

BUNDLE = "5f0c8e3a9d1b47e2a6c4f8091b3d5e7f2a4c6e8f0b1d3f5a7c9e1b3d5f7a9c0e"
RUN_ACCOUNT = SimpleNamespace(pw_uid=1001, pw_gid=1002)
BUNDLE_COPY = '{"platform": "windows"}\n'
LOCK_KEYS = {"schema_version", "platform", "identity", "game_sha256", "injector_sha256",
             "mods_sha256", "bundle_sha256"}


@pytest.fixture(autouse=True)
def no_commands(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("an offline test tried to run a command")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


@pytest.fixture
def runtime(tmp_path):
    root = tmp_path / "runtime"
    (root / "Mods" / "bot").mkdir(parents=True)
    (root / "Mods" / "bot" / "instrument.lua").write_text("-- instrument\n")
    (root / GAME_EXECUTABLE).write_bytes(b"game")
    (root / "version.dll").write_bytes(b"injector")
    # The bundle's own copy of a lock, which the command replaces.
    (root / "environment.lock.json").write_text(BUNDLE_COPY)
    return root


@pytest.fixture
def bridge(tmp_path, runtime):
    environment = Environment(
        platform="linux", runtime=str(runtime),
        resolved_manifest=str(tmp_path / "private" / "environment.lock.json"),
    )
    bridge = linux_bridge.LinuxBridge(environment)
    bridge.effective_user = lambda: 0
    bridge.account = {linux_bridge.RUN_USER: RUN_ACCOUNT}.__getitem__
    bridge.chowned = []
    bridge.chown = lambda descriptor, uid, gid: bridge.chowned.append(
        (os.fstat(descriptor).st_ino, uid, gid)
    )
    return bridge


def private_lock(bridge):
    return Path(bridge.env.resolved_manifest)


def test_a_fresh_lock_verifies_and_is_the_copy_the_game_loads(bridge, runtime):
    assert bridge.write_lock(BUNDLE) == {"locked": True}
    private = private_lock(bridge).read_text()
    copy = runtime / "environment.lock.json"
    assert copy.read_text() == private
    lock = json.loads(private)
    assert set(lock) == LOCK_KEYS
    assert (lock["platform"], lock["identity"], lock["bundle_sha256"]) == (
        "linux", "BalatroHorizons", BUNDLE)
    assert bridge.verify_files() == lock
    # The game, as the run user, owns its copy. The private lock is root's alone.
    assert bridge.chowned == [(copy.stat().st_ino, 1001, 1002)]
    assert stat.S_IMODE(private_lock(bridge).stat().st_mode) == 0o600
    assert sorted(path.name for path in runtime.iterdir()) == [
        GAME_EXECUTABLE, "Mods", "environment.lock.json", "version.dll"]


@pytest.mark.parametrize("name,code", [
    (GAME_EXECUTABLE, "ENVIRONMENT_FILE_MISMATCH"),
    ("version.dll", "ENVIRONMENT_FILE_MISMATCH"),
    ("Mods/bot/instrument.lua", "MOD_ENVIRONMENT_MISMATCH"),
])
def test_a_changed_file_fails_the_fresh_lock_with_the_existing_code(bridge, runtime, name, code):
    bridge.write_lock(BUNDLE)
    (runtime / name).write_bytes(b"changed")
    with pytest.raises(NativeFailure, match=f"^{code}$"):
        bridge.verify_files()


def test_an_existing_private_lock_is_refused_and_kept(bridge, runtime):
    path = private_lock(bridge)
    path.parent.mkdir()
    path.write_text("kept\n")
    with pytest.raises(NativeFailure, match="^LINUX_LOCK_EXISTS$"):
        bridge.write_lock(BUNDLE)
    assert path.read_text() == "kept\n"
    assert (runtime / "environment.lock.json").read_text() == BUNDLE_COPY
    assert bridge.chowned == []


def test_a_link_in_the_copys_place_is_replaced_not_followed(bridge, runtime, tmp_path):
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("untouched\n")
    (runtime / "environment.lock.json").unlink()
    (runtime / "environment.lock.json").symlink_to(elsewhere)
    bridge.write_lock(BUNDLE)
    assert elsewhere.read_text() == "untouched\n"
    copy = runtime / "environment.lock.json"
    assert not copy.is_symlink()
    assert copy.read_text() == private_lock(bridge).read_text()


def refusal(bridge, runtime, case):
    if case == "not_root":
        bridge.effective_user = lambda: 1000
    elif case == "bundle":
        return "A" * 64
    elif case == "no_executable":
        (runtime / GAME_EXECUTABLE).unlink()
    elif case == "linked_injector":
        (runtime / "version.dll").unlink()
        (runtime / "version.dll").symlink_to(runtime / GAME_EXECUTABLE)
    elif case == "no_mods":
        shutil.rmtree(runtime / "Mods")
    elif case == "no_run_user":
        bridge.account = {}.__getitem__
    return BUNDLE


@pytest.mark.parametrize("case,code", [
    ("not_root", "LINUX_BRIDGE_REQUIRES_ROOT"),
    ("bundle", "LINUX_LOCK_BUNDLE_INVALID"),
    ("no_executable", "LINUX_LOCK_RUNTIME_INCOMPLETE"),
    ("linked_injector", "LINUX_LOCK_RUNTIME_INCOMPLETE"),
    ("no_mods", "LINUX_LOCK_RUNTIME_INCOMPLETE"),
    ("no_run_user", "LINUX_RUN_USER_MISSING"),
])
def test_a_refusal_writes_neither_lock(bridge, runtime, case, code):
    bundle = refusal(bridge, runtime, case)
    with pytest.raises(NativeFailure, match=f"^{code}$"):
        bridge.write_lock(bundle)
    assert not private_lock(bridge).exists()
    assert (runtime / "environment.lock.json").read_text() == BUNDLE_COPY


@pytest.fixture
def machine_file(tmp_path, monkeypatch):
    def write(values):
        path = tmp_path / "machine.yaml"
        path.write_text(yaml.safe_dump(values))
        monkeypatch.setattr(config_module, "MACHINE_FILE", path)
    monkeypatch.setattr(config_module, "MACHINE_FILE", tmp_path / "absent.yaml")
    return write


def test_windows_refuses_the_command(machine_file, monkeypatch, capsys):
    write = Mock(side_effect=AssertionError("a Windows lock was written"))
    monkeypatch.setattr(linux_bridge.LinuxBridge, "write_lock", write)
    assert main(["native", "lock", "--bundle-sha256", BUNDLE]) == 1
    assert json.loads(capsys.readouterr().err) == {"error": "NATIVE_LOCK_REQUIRES_LINUX"}
    write.assert_not_called()


def test_linux_runs_the_command_through_the_bridge(machine_file, monkeypatch, capsys, tmp_path):
    machine_file({"platform": "linux", "runtime": str(tmp_path / "runtime")})
    write = Mock(return_value={"locked": True})
    monkeypatch.setattr(linux_bridge.LinuxBridge, "write_lock", write)
    assert main(["native", "lock", "--bundle-sha256", BUNDLE]) == 0
    assert json.loads(capsys.readouterr().out) == {"locked": True}
    write.assert_called_once_with(BUNDLE)

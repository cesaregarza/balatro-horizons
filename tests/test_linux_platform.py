"""The platform choice around the bridge: which bridge a game gets, the run gate, the
Windows-only session checks on the run path, checkpoints and the native commands."""

import base64
import json
from argparse import Namespace
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from balatro_horizons import config as configuration
from balatro_horizons import run_configuration, service
from balatro_horizons.cli import diagnose_native, native
from balatro_horizons.cli.doctor import doctor
from balatro_horizons.evidence import certification, lock, provenance
from balatro_horizons.game import linux_bridge, session, windows_context
from balatro_horizons.storage.journal import digest
from balatro_horizons.workbench import budget_continuation

RUNTIME = "/srv/game/runtime"
LINUX = configuration.Environment(platform="linux", runtime=RUNTIME)
EXPIRED = "WINDOWS_SESSION_EXPIRED"


def linux_config():
    config = configuration.Config()
    config.environment = LINUX.model_copy()
    return config


@pytest.fixture
def linux_bridges(monkeypatch):
    """Fake Linux bridges for each choice; a Windows bridge on Linux fails the test."""
    state = {"state": "SELECTING_HAND",
             "bh": {"ready": True, "busy": False, "identity": "test", "profile": {}}}
    created = []

    def factory(environment):
        bridge = Mock(instance_id=None, calibration=False, env=environment,
                      root=Path(environment.runtime))
        bridge.verify_files.return_value = {"platform": "linux", "game_version": "test"}
        bridge.rpc.side_effect = lambda *args, **kwargs: deepcopy(state)
        bridge.read_checkpoint.return_value = b"saved"
        bridge.stop.return_value = {"stopped": True}

        def launch():
            bridge.instance_id = "a" * 32
            return deepcopy(state)

        bridge.launch.side_effect = launch
        created.append(bridge)
        return bridge

    monkeypatch.setattr(linux_bridge, "LinuxBridge", factory)
    monkeypatch.setattr(session, "WindowsBridge", Mock(side_effect=AssertionError("Windows")))
    return created


def test_each_platform_gets_its_own_bridge(monkeypatch):
    assert type(session.make_bridge(configuration.Environment())) is session.WindowsBridge
    assert type(session.make_bridge(LINUX)) is linux_bridge.LinuxBridge
    # The choice looks the Windows bridge up when it runs, as existing tests replace it.
    replacement = Mock()
    monkeypatch.setattr(session, "WindowsBridge", replacement)
    assert session.make_bridge(configuration.Environment()) is replacement.return_value


def test_a_linux_session_launches_once_and_leases_through_linux_bridges(linux_bridges):
    with session.NativeSession(LINUX) as owner:
        owner.new_game(LINUX, "SEED").close()
    launcher, lease = linux_bridges
    launcher.launch.assert_called_once()
    launcher.stop.assert_called_once()
    assert lease.instance_id == launcher.instance_id
    lease.launch.assert_not_called()


def test_linux_checkpoints_use_the_wine_path_and_go_to_the_run_user_before_load(linux_bridges):
    game = session.NativeGame(LINUX, "SEED", calibration=True)
    bridge = linux_bridges[0]
    record = game.checkpoint()
    method, params = bridge.rpc.call_args.args
    name = Path(params["path"]).name
    assert (method, params) == ("save", {"path": f"Z:{RUNTIME}/checkpoints/{name}"})
    bridge.read_checkpoint.assert_called_once_with(Path(RUNTIME, "checkpoints", name))
    assert base64.b64decode(record["blob"]) == b"saved"
    bridge.reset_mock()
    game.restore(record)
    path, data = bridge.write_checkpoint.call_args.args
    assert (path.parent, data) == (Path(RUNTIME, "checkpoints"), b"saved")
    calls = [call[1][0] if call[0] == "rpc" else call[0] for call in bridge.method_calls]
    assert calls.index("write_checkpoint") < calls.index("load")
    load = next(call for call in bridge.rpc.call_args_list if call.args[0] == "load")
    assert load.args[1] == {"path": f"Z:{RUNTIME}/checkpoints/{path.name}"}


GATE_LOCK = {"platform": "linux", "fixture": "native-shaped-synthetic-only"}


@pytest.fixture
def linux_certificate(tmp_path, monkeypatch):
    monkeypatch.setattr(certification, "ROOT", tmp_path)
    certificate = {
        "status": "passed", "platform": "linux", "environment_hash": digest(GATE_LOCK),
        "native_implementation_hash": provenance.native_implementation_fingerprint(),
        "configurations": [["RED", "GOLD"]],
    }
    path = tmp_path / "private" / "capability-certificate.json"
    path.parent.mkdir()
    path.write_text(json.dumps(certificate))
    assert certification.require_environment_certificate(GATE_LOCK, LINUX) == certificate
    return path, certificate


@pytest.mark.parametrize("case,code", [
    ("no_certificate", "NATIVE_CAPABILITY_CERTIFICATION_REQUIRED"),
    ("windows_certificate", "NATIVE_CAPABILITY_CERTIFICATE_PLATFORM_MISMATCH"),
    ("unmarked_certificate", "NATIVE_CAPABILITY_CERTIFICATE_PLATFORM_MISMATCH"),
    ("file_lock", "NATIVE_CAPABILITY_CERTIFICATE_MISMATCH"),
    ("native_fingerprint", "NATIVE_CAPABILITY_CERTIFICATE_MISMATCH"),
])
def test_the_run_gate_refuses_a_linux_run(linux_certificate, case, code):
    path, certificate = linux_certificate
    current = GATE_LOCK
    if case == "no_certificate":
        path.unlink()
    elif case == "windows_certificate":
        path.write_text(json.dumps({**certificate, "platform": "windows"}))
    elif case == "unmarked_certificate":
        path.write_text(json.dumps({k: v for k, v in certificate.items() if k != "platform"}))
    elif case == "file_lock":
        current = {**GATE_LOCK, "mods_sha256": "changed"}
    else:
        path.write_text(json.dumps({**certificate, "native_implementation_hash": "0" * 64}))
    with pytest.raises(session.NativeFailure, match=f"^{code}$"):
        certification.require_environment_certificate(current, LINUX)


def test_a_linux_certificate_admits_no_windows_run(linux_certificate):
    code = "^NATIVE_CAPABILITY_CERTIFICATE_PLATFORM_MISMATCH$"
    with pytest.raises(session.NativeFailure, match=code):
        certification.require_environment_certificate(GATE_LOCK, configuration.Environment())


@pytest.mark.parametrize("platform,checked", [("windows", True), ("linux", False)])
def test_the_run_paths_session_check_applies_on_windows_only(monkeypatch, platform, checked):
    check = Mock()
    monkeypatch.setattr(service, "load_session", check)
    service.require_session(platform)
    assert check.called is checked


@pytest.fixture
def expired(monkeypatch):
    monkeypatch.setattr(service, "load_session", Mock(side_effect=ValueError(EXPIRED)))


def test_a_linux_start_needs_no_windows_session(store, expired, monkeypatch):
    runs = service.RunService(store, Mock())
    monkeypatch.setattr(runs, "_launch", Mock())
    eid = runs.start(linux_config(), "heuristic", "MOCK")
    assert store.manifest(eid, True)["config"]["environment"]["platform"] == "linux"
    runs._launch.assert_called_once()


def test_a_linux_branch_needs_no_windows_session(store, expired, monkeypatch):
    parent = store.create({"evidence_kind": "NATIVE", "agent": "heuristic"}, {"seed": "MOCK"})
    monkeypatch.setattr(service, "prepare_branch", Mock(side_effect=ValueError("PREPARED")))
    with pytest.raises(ValueError, match="^PREPARED$"):
        service.RunService(store, Mock()).branch(linux_config(), parent, 0, "human_takeover")


@pytest.mark.parametrize("platform,code", [("linux", "PREPARED"), ("windows", EXPIRED),
                                           (None, EXPIRED)])
def test_a_budget_continuation_checks_the_session_for_the_parents_platform(
    store, expired, monkeypatch, platform, code,
):
    recorded = linux_config().model_dump()
    if platform is None:
        del recorded["environment"]["platform"]
    else:
        recorded["environment"]["platform"] = platform
    parent = store.create({"evidence_kind": "NATIVE", "agent": "heuristic"},
                          {"seed": "MOCK", "config": recorded})
    prepare = Mock(side_effect=ValueError("PREPARED"))
    monkeypatch.setattr(budget_continuation, "prepare_budget_continuation", prepare)
    with pytest.raises(ValueError, match=f"^{code}$"):
        service.RunService(store, Mock()).continue_budget(parent, 20, expected_head="head")


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_a_batch_preflight_checks_the_session_on_windows_only(store, expired, platform):
    config = linux_config()
    config.environment.platform = platform
    runs = service.RunService(store, Mock())
    runs._freeze_batch = Mock()
    if platform == "windows":
        with pytest.raises(ValueError, match=f"^{EXPIRED}$"):
            runs.preflight_batch(config, "b" * 32)
    else:
        runs.preflight_batch(config, "b" * 32)


@pytest.mark.parametrize("platform,checked", [("windows", True), ("linux", False)])
def test_native_selection_checks_the_session_on_windows_only(monkeypatch, platform, checked):
    check = Mock()
    monkeypatch.setattr(windows_context, "load_session", check)
    monkeypatch.setattr(lock, "read_lock", lambda: {"test": "environment"})
    monkeypatch.setattr(certification, "require_environment_certificate", Mock())
    run_configuration.require_native_selection(configuration.Environment(platform=platform))
    assert check.called is checked


def test_doctor_on_linux_checks_the_game_without_a_windows_connection(linux_bridges, monkeypatch):
    # The doctor's module holds its own name for the Windows connection check.
    windows = Mock(side_effect=AssertionError("Windows"))
    monkeypatch.setitem(doctor.__globals__, "connection_status", windows)
    monkeypatch.setattr(certification, "require_environment_certificate", lambda *args: {})
    result = doctor(linux_config(), live=True)
    assert "windows_connection" not in result
    assert result["native_handshake"] == "passed" and result["blockers"] == []
    linux_bridges[0].verify_identity.assert_called_once()


@pytest.mark.parametrize("operation,method", [
    ("launch", "launch"), ("status", "rpc"), ("stop", "stop"),
])
def test_native_command_on_linux_uses_the_linux_bridge(linux_bridges, monkeypatch, operation,
                                                       method):
    monkeypatch.setattr(configuration, "load_config", linux_config)
    native.run_native_command(Namespace(operation=operation))
    getattr(linux_bridges[0], method).assert_called_once()


def test_native_diagnosis_on_linux_probes_through_the_linux_bridge(
    linux_bridges, monkeypatch, tmp_path, capsys,
):
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(diagnose_native, "ROOT", tmp_path)
    monkeypatch.setattr(diagnose_native, "load_config", lambda path: linux_config())
    monkeypatch.setattr(diagnose_native, "WindowsBridge", Mock(side_effect=AssertionError("Windows")))
    arguments = Namespace(connection=False, report=None, workbench=False, restart=False, config=None)
    assert diagnose_native.run(arguments) == 0
    assert json.loads(capsys.readouterr().out.strip().split("\n")[-1])["status"] == "passed"
    linux_bridges[0].verify_identity.assert_called_once()

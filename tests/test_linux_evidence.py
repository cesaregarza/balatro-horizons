"""The evidence battery's Linux differences, each on its own and offline. No fake can play
the battery's games, so its collectors keep their own tests; these pin what differs on
Linux. Every file is in a temporary directory, and nothing launches a game."""

import hashlib
import importlib
import json
from unittest.mock import Mock

import pytest
import yaml
from cloud_support import PAIRS_LOCK, PAIRS_NATIVE, good_audit, three_process_audit

from balatro_horizons import config as config_module
from balatro_horizons import service
from balatro_horizons.cli import main
from balatro_horizons.config import ROOT
from balatro_horizons.evidence import certification, publish
from balatro_horizons.evidence.profile_pairs import PAIRS_ARTIFACT, validate_pair_audit
from balatro_horizons.evidence.publish import LINUX_NOT_APPLICABLE
from balatro_horizons.game.environment import GAME_EXECUTABLE, VISIBLE_GAME_SPEED, instrument_hash
from balatro_horizons.game.session import make_bridge
from balatro_horizons.storage.journal import atomic_json, digest

BUNDLE = "5f0c8e3a9d1b47e2a6c4f8091b3d5e7f2a4c6e8f0b1d3f5a7c9e1b3d5f7a9c0e"
# The export's keys before platforms existed, which a Windows export keeps.
WINDOWS_PROVENANCE = (
    "game_version", "game_sha256", "lovely_version", "injector_sha256", "balatrobot_commit",
    "steamodded_release", "steamodded_commit", "mods_sha256", "bridge_sha256",
)


@pytest.fixture
def machine_file(tmp_path, monkeypatch):
    """No machine file unless a test writes one."""
    def write(values):
        path = tmp_path / "machine.yaml"
        path.write_text(yaml.safe_dump(values))
        monkeypatch.setattr(config_module, "MACHINE_FILE", path)
    monkeypatch.setattr(config_module, "MACHINE_FILE", tmp_path / "absent.yaml")
    return write


@pytest.mark.parametrize("platform,reads", [("linux", 0), ("windows", 4)])
def test_checkpoint_replay_reads_the_interop_session_on_windows_only(
    store, config, episode, monkeypatch, tmp_path, platform, reads,
):
    checkpoint = certification.read_checkpoint(store, episode, 0)
    checkpoint["game"] = {"kind": "native", "seed": "MOCK", "environment": {}}
    atomic_json(store.episode_path(episode, True) / "checkpoint-0.json", checkpoint)
    monkeypatch.setattr(certification, "ROOT", tmp_path)
    session = Mock(return_value={})
    monkeypatch.setattr(certification, "load_session", session)
    monkeypatch.setattr(service, "load_session", Mock(side_effect=AssertionError("read")))
    monkeypatch.setattr(certification, "_replay_once", Mock(return_value=None))
    config.environment.platform = platform
    result = certification.verify_checkpoint(store, config, episode, 0)
    assert result["status"] == "passed"
    # On Windows: once at admission and once before each of the three repetitions.
    assert session.call_count == reads


def release_root(tmp_path, platform, machine_file):
    """A checkout with a runtime, its lock for the platform, and a pilot config that names
    the lock. A Linux checkout gets its platform and runtime from the machine file."""
    root, runtime = tmp_path / "root", tmp_path / "runtime"
    (runtime / "Mods" / "bot").mkdir(parents=True)
    (runtime / "Mods" / "bot" / "instrument.lua").write_text("-- instrument\n")
    (runtime / GAME_EXECUTABLE).write_bytes(b"game")
    (runtime / "version.dll").write_bytes(b"injector")
    lock = {"schema_version": 1, "platform": platform, "identity": "BalatroHorizons",
            "game_sha256": hashlib.sha256(b"game").hexdigest(),
            "injector_sha256": hashlib.sha256(b"injector").hexdigest(),
            "mods_sha256": instrument_hash(runtime / "Mods")}
    environment = {"resolved_manifest": str(root / "private/environment.lock.json")}
    if platform == "linux":
        lock["bundle_sha256"] = BUNDLE
        machine_file({"platform": "linux", "runtime": str(runtime)})
    else:
        (runtime / "bridge.ps1").write_bytes(b"bridge")
        lock |= {"game_version": "1.0.1o-FULL", "lovely_version": "0.9.0",
                 "balatrobot_commit": "pinned bot", "steamodded_release": "26.829.0",
                 "steamodded_commit": "pinned loader",
                 "bridge_sha256": hashlib.sha256(b"bridge").hexdigest()}
        environment["runtime"] = str(runtime)
    raw = yaml.safe_load((ROOT / "configs/pilot.yaml").read_text())
    (root / "configs").mkdir(parents=True)
    (root / "configs/pilot.yaml").write_text(yaml.safe_dump({**raw, "environment": environment}))
    (root / "private").mkdir()
    (root / "private/environment.lock.json").write_text(json.dumps(lock))
    atomic_json(root / "reports/verification/native-release.json",
                {"ordinary_runs": {}, "branch": {}})
    return root, lock


@pytest.fixture
def published(tmp_path, monkeypatch, machine_file):
    """Publish with the evidence validators and the run export as stand-ins, so only the
    lock check, the certificate and the provenance export run as they are."""
    monkeypatch.setattr(publish, "_validate_release", Mock())
    monkeypatch.setattr(publish, "_validate_functional",
                        Mock(return_value={"RED/WHITE": "white", "RED/GOLD": "gold"}))
    monkeypatch.setattr(publish, "validate_pair_audit",
                        lambda audit, *_: validate_pair_audit(audit, digest(PAIRS_LOCK), PAIRS_NATIVE))
    monkeypatch.setattr(publish, "_validate_certificates",
                        Mock(return_value=("gold", "child", {"SELECTING_HAND"})))
    monkeypatch.setattr(publish, "Store", Mock())
    monkeypatch.setattr(publish, "episode_export", Mock(return_value={}))
    monkeypatch.setattr(publish, "scan", Mock())
    bridges = []

    def recording(environment):
        bridges.append(make_bridge(environment))
        return bridges[-1]

    monkeypatch.setattr(publish, "make_bridge", recording)

    def run(platform, audit=..., absent=False):
        root, lock = release_root(tmp_path, platform, machine_file)
        if platform == "linux" and not absent:
            atomic_json(root / PAIRS_ARTIFACT, good_audit() if audit is ... else audit)
        assert publish.publish(root)["native_capability"] == "passed"
        certificate = json.loads((root / "private/capability-certificate.json").read_text())
        record = root / "private" / f"capability-record-{certificate['certificate_id']}.json"
        assert json.loads(record.read_text()) == certificate
        public = json.loads(
            (root / "reports/verification/public-native-diagnostic.json").read_text())
        return certificate, public["provenance"], lock, [type(b).__name__ for b in bridges]

    return run


def test_publish_on_linux_certifies_linux_with_what_does_not_apply(published):
    certificate, provenance, lock, bridges = published("linux")
    assert bridges == ["LinuxBridge"]
    assert certificate["platform"] == "linux"
    assert certificate["not_applicable"] == LINUX_NOT_APPLICABLE
    assert set(LINUX_NOT_APPLICABLE) == {"interop_session", "bridge_script"}
    assert (certificate["headless"], certificate["fast"], certificate["gamespeed"]) == (
        False, False, VISIBLE_GAME_SPEED)
    assert provenance == {key: lock[key] for key in ("game_sha256", "injector_sha256",
                                                     "mods_sha256")}


def test_publish_on_windows_certifies_windows_and_keeps_the_export(published, tmp_path):
    certificate, provenance, lock, bridges = published("windows")
    assert bridges == ["WindowsBridge"]
    assert certificate["platform"] == "windows"
    assert "not_applicable" not in certificate
    assert provenance == {key: lock[key] for key in WINDOWS_PROVENANCE}
    # A Windows packet as it was before the pairs: Red's profiles alone, no pairs block.
    assert certificate["profile_hashes"] == {"RED/WHITE": "white", "RED/GOLD": "gold"}
    assert "profile_only_pairs" not in certificate
    evidence = json.loads((tmp_path / "root/reports/verification/native-evidence.json").read_text())
    assert "profile_only_pairs" not in evidence


def test_publish_certifies_the_profile_only_pair_without_adding_it_to_configurations(published, tmp_path):
    certificate, *_ = published("linux")
    assert certificate["configurations"] == [["RED", "WHITE"], ["RED", "GOLD"]]
    assert certificate["profile_only_pairs"] == {
        "pairs": [["BLUE", "GOLD"]], "artifact": PAIRS_ARTIFACT, "report_hash": digest(good_audit()),
        "scope": "initial_configuration_and_profile", "restoration_certified": False}
    assert set(certificate["profile_hashes"]) == {"RED/WHITE", "RED/GOLD", "BLUE/GOLD"}
    evidence = json.loads((tmp_path / "root/reports/verification/native-evidence.json").read_text())
    assert evidence["profile_only_pairs"] == {
        "status": "passed", "evidence_kind": "NATIVE", "artifacts": [PAIRS_ARTIFACT],
        "scope": "initial_configuration_and_profile", "restoration_certified": False}
    assert evidence["AT-04"]["artifacts"] == [
        f"reports/verification/{name}.json" for name in (
            "native-release", "native-fixtures-final", "native-reorder", "native-settlement",
            "native-invalid", "native-faults", "runtime-audit-WHITE", "runtime-audit-GOLD")]


@pytest.mark.parametrize(("audit", "absent", "raised", "code"), [
    (..., True, FileNotFoundError, None), (None, False, ValueError, "PROFILE_PAIRS_MISMATCH")],
    ids=["missing", "null"])
def test_publish_on_linux_requires_the_pairs_audit(published, tmp_path, audit, absent, raised, code):
    with pytest.raises(raised, match=code):
        published("linux", audit, absent=absent)
    assert not (tmp_path / "root/private/capability-certificate.json").exists()


def test_publish_refuses_a_pairs_audit_from_three_processes(published, tmp_path):
    with pytest.raises(ValueError, match="PROFILE_DRIFT"):
        published("linux", three_process_audit())
    assert not (tmp_path / "root/private/capability-certificate.json").exists()


@pytest.mark.parametrize("pairs", [[["BLUE", "GOLD"], ["RED", "WHITE"]], [], [["RED", "GOLD"]]],
                         ids=["extra", "missing", "wrong"])
def test_publish_refuses_a_pairs_audit_that_is_not_the_listed_pairs(published, tmp_path, pairs):
    with pytest.raises(ValueError, match="PROFILE_PAIRS_MISMATCH"):
        published("linux", {**good_audit(), "pairs": pairs})
    assert not (tmp_path / "root/private/capability-certificate.json").exists()


def test_the_evidence_doc_shows_the_not_applicable_table():
    text = (ROOT / "docs/evidence.md").read_text()
    for name, reason in LINUX_NOT_APPLICABLE.items():
        assert f"| `{name}` | {reason} |" in text


COLLECTORS = [
    ("balatro_horizons.evidence.collect.configurations",
     ["--configurations-only", "--baseline-root", "baseline", "--offline-report", "offline",
      "--report", "report"]),
    ("balatro_horizons.evidence.collect.session_expiry",
     ["--session-expiry-only", "--fixture-report", "fixture", "--report", "report"]),
    ("balatro_horizons.evidence.collect.continuation", ["--continuation-only", "--report", "r"]),
    ("balatro_horizons.evidence.collect.interruption", ["--interruption-only", "--report", "r"]),
]


@pytest.mark.parametrize("module,options", COLLECTORS)
def test_each_collector_refuses_on_linux_before_any_launch(
    module, options, machine_file, monkeypatch, capsys,
):
    machine_file({"platform": "linux", "runtime": "/srv/player/game"})
    collect = Mock(side_effect=AssertionError("a diagnostic ran on Linux"))
    monkeypatch.setattr(importlib.import_module(module), "collect", collect)
    assert main(["evidence", "collect", *options]) == 1
    assert json.loads(capsys.readouterr().err) == {"error": "DIAGNOSTIC_WINDOWS_ONLY"}
    collect.assert_not_called()


@pytest.mark.parametrize("module,options", COLLECTORS)
def test_each_collector_still_runs_on_windows(module, options, machine_file, monkeypatch):
    collect = Mock(return_value={"status": "passed"})
    monkeypatch.setattr(importlib.import_module(module), "collect", collect)
    assert main(["evidence", "collect", *options]) == 0
    collect.assert_called_once()


def test_the_connection_diagnostic_refuses_on_linux_before_any_launch(
    machine_file, monkeypatch, capsys, tmp_path,
):
    from balatro_horizons.evidence.collect import connection

    machine_file({"platform": "linux", "runtime": "/srv/player/game"})
    collect = Mock(side_effect=AssertionError("a diagnostic ran on Linux"))
    monkeypatch.setattr(connection, "collect", collect)
    report = tmp_path / "report.json"
    assert main(["native", "diagnose", "--connection", "--report", str(report)]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed", "reason": "DIAGNOSTIC_WINDOWS_ONLY"}
    collect.assert_not_called()
    assert not report.exists()

"""Publish native capability only from current completed evidence artifacts."""

import html
import json
import uuid
from pathlib import Path

from balatro_horizons.config import ROOT, load_config
from balatro_horizons.evaluation.reports import episode_export, scan
from balatro_horizons.evidence.certification import require_checkpoint_certificate
from balatro_horizons.evidence.lock import read_with_digest
from balatro_horizons.evidence.profile_pairs import PAIRS_ARTIFACT, PAIRS_SCOPE, validate_pair_audit
from balatro_horizons.evidence.provenance import (
    implementation_fingerprint,
    native_implementation_fingerprint,
)
from balatro_horizons.evidence.stages import BASE_PAIRS, PROFILE_ONLY_PAIRS
from balatro_horizons.evidence.validation import require
from balatro_horizons.game.environment import VISIBLE_GAME_SPEED
from balatro_horizons.game.session import make_bridge
from balatro_horizons.storage.journal import Store, atomic_json, digest, now

PROVENANCE_KEYS = (
    "game_version", "game_sha256", "lovely_version", "injector_sha256",
    "balatrobot_commit", "steamodded_release", "steamodded_commit",
    "mods_sha256", "bridge_sha256",
)
# The Windows-only checks a Linux certificate records as not applicable, each with its
# reason. docs/evidence.md shows the same table.
LINUX_NOT_APPLICABLE = {
    "interop_session": (
        "No interop session: the harness and the game run on one machine, and the bridge "
        "reaches the game on its loopback port."
    ),
    "bridge_script": (
        "No bridge script: the Linux bridge is harness code, and the native fingerprint "
        "covers it."
    ),
}


def _read(root: Path, name: str) -> dict:
    return json.loads((root / "reports/verification" / name).read_text())


def _environment(root: Path):
    config_path = root / "configs/pilot.yaml"
    return load_config(config_path if config_path.is_file() else None).environment


def _verified_lock(root: Path, environment):
    lock, lock_hash = read_with_digest(root)
    verified = make_bridge(environment).verify_files()
    require(digest(verified) == lock_hash, "NATIVE_ENVIRONMENT_LOCK_CHANGED")
    return lock, lock_hash


def _validate_release(root: Path, release: dict, lock_hash: str, source: str):
    require(release["environment_hash"] == lock_hash, "STALE_NATIVE_ENVIRONMENT")
    require(release["implementation_hash"] == source, "STALE_NATIVE_SOURCE")
    settlement = _read(root, "native-settlement.json")
    require(settlement["status"] == "passed", "MISSING_SETTLEMENT_EVIDENCE")
    require(settlement["implementation_hash"] == source, "STALE_SETTLEMENT_SOURCE")
    require(settlement["environment_hash"] == lock_hash, "STALE_SETTLEMENT_ENVIRONMENT")
    reorder = _read(root, "native-reorder.json")
    require(reorder.get("status") == "passed", "MISSING_REORDER_REGRESSION")
    require(reorder.get("implementation_hash") == source, "STALE_REORDER_SOURCE")
    require(reorder.get("environment_hash") == lock_hash, "STALE_REORDER_ENVIRONMENT")
    required = {
        "BLIND_SELECT:jokers", "BLIND_SELECT:consumables", "ROUND_EVAL:jokers",
        "ROUND_EVAL:consumables", "duplicate_request_unchanged",
    }
    require(required <= set(reorder["checks"]), "INCOMPLETE_REORDER_REGRESSION")
    return reorder


def _validate_functional(root: Path, store, release: dict, lock_hash: str):
    required_actions = {
        "select_blind", "skip_blind", "play_hand", "discard", "reorder", "buy", "sell",
        "use_consumable", "reroll_shop", "reroll_boss", "choose_pack", "skip_pack",
        "cash_out", "leave_shop",
    }
    require(required_actions <= set(release["fixture"]["actions"]), "INCOMPLETE_ACTION_EVIDENCE")
    require(release["win_fixture"]["outcome"] == "WIN", "MISSING_NATIVE_WIN_FIXTURE")
    require(_read(root, "native-invalid.json")["unchanged"], "INVALID_ACTION_MUTATED_STATE")
    faults = _read(root, "native-faults.json")["tests"]
    require(len(faults) == 2 and all(row["duplicate_had_no_effect"] for row in faults),
            "MISSING_TIMEOUT_EVIDENCE")
    require({row["outcome"] for row in faults} == {"GAME_LOSS", "INFRASTRUCTURE_FAILURE"},
            "TIMEOUT_OUTCOMES_INVALID")
    profiles = {}
    for preset, stake in (("smoke", "WHITE"), ("pilot", "GOLD")):
        audit = _read(root, f"runtime-audit-{stake}.json")
        require(audit["profile_stable"] and audit["fresh_processes"] >= 2, "PROFILE_DRIFT")
        require(audit["environment_hash"] == lock_hash, "STALE_PROFILE_EVIDENCE")
        summary = release["ordinary_runs"][preset]
        require(summary["outcome"] in ("WIN", "GAME_LOSS") and summary["provider_calls"] == 0,
                "INCOMPLETE_ORDINARY_RUN")
        eid = summary["episode_id"]
        require(store.summary(eid)["journal_head"] == summary["journal_head"], "RUN_JOURNAL_CHANGED")
        raw = json.loads((store.episode_path(eid, True) / "raw-0.json").read_text())
        profiles["RED/" + stake] = digest(raw["raw_engine"]["bh"]["profile"])
        require(profiles["RED/" + stake] == audit["profile_hashes"][0], "INITIAL_PROFILE_MISMATCH")
    return profiles


def _validate_certificates(store, release: dict):
    gold = release["parent_episode_id"]
    require_checkpoint_certificate(store, gold, 0)
    phases = set()
    fixture = release["fixture"]
    for phase, decision in fixture["checkpoints"].items():
        if phase == "SELECTING_HAND":
            continue
        _, certificate = require_checkpoint_certificate(store, fixture["episode_id"], decision)
        require(certificate["mode"] == "seed_prefix", "WRONG_RESTORATION_EVIDENCE")
        phases.add(phase)
    _, hand = require_checkpoint_certificate(store, gold, 1)
    phases.add(hand["phase"])
    child = release["branch"]["episode_id"]
    require(release["parent_unchanged"] and store.manifest(child)["parent_episode_id"] == gold,
            "BRANCH_ANCESTRY_INVALID")
    require(not store.manifest(child)["evaluation_eligible"], "ASSISTED_BRANCH_SCORED")
    require(store.summary(child)["outcome"] in ("WIN", "GAME_LOSS"), "BRANCH_NOT_COMPLETE")
    return gold, child, phases


def _certificate(lock_hash: str, source: str, native_hash: str, profiles: dict, phases: set,
                 platform: str = "windows", pair_audit: dict | None = None):
    certificate = {
        "schema_version": 2, "certificate_id": uuid.uuid4().hex, "status": "passed",
        "created_at": now(), "environment_hash": lock_hash, "implementation_hash": source,
        "accepted_implementation_hash": source, "native_implementation_hash": native_hash,
        "validation_kind": "native_suite", "configurations": [list(pair) for pair in BASE_PAIRS],
        "profile_hashes": profiles, "phases": sorted(phases), "headless": False,
        "accelerated": True, "gamespeed": VISIBLE_GAME_SPEED, "fast": False,
        "paid_provider_validation": False,
        "evidence": "reports/verification/native-release.json",
        "platform": platform,
    }
    if pair_audit is not None:
        certificate["profile_only_pairs"] = {
            "pairs": [list(pair) for pair in PROFILE_ONLY_PAIRS], "artifact": PAIRS_ARTIFACT,
            "report_hash": digest(pair_audit), "scope": PAIRS_SCOPE, "restoration_certified": False,
        }
    if platform == "linux":
        certificate["not_applicable"] = dict(LINUX_NOT_APPLICABLE)
    return certificate


def _provenance(lock: dict, platform: str) -> dict:
    """The lock's pins for the public export. A Linux lock pins fewer files and has no
    bridge script, so its export holds only the keys the lock has."""
    if platform == "linux":
        return {key: lock[key] for key in PROVENANCE_KEYS if key in lock}
    return {key: lock[key] for key in PROVENANCE_KEYS}


def _public(store, lock: dict, gold: str, child: str, platform: str):
    provenance = _provenance(lock, platform)
    result = {
        "provenance": provenance,
        "interpretation": "Native calibration and assisted diagnostic evidence, not a model comparison or an estimate of win probability.",
        "run": episode_export(store, gold),
        "branch": episode_export(store, child),
    }
    scan(result, [store.manifest(gold, True).get("seed"), store.manifest(child, True).get("seed")])
    return result


def publish(root: Path | None = None):
    """Validate reports and publish the capability selection last."""
    root = Path(ROOT if root is None else root).resolve()
    store = Store(root / "data")
    release = _read(root, "native-release.json")
    environment = _environment(root)
    lock, lock_hash = _verified_lock(root, environment)
    source = implementation_fingerprint()
    _validate_release(root, release, lock_hash, source)
    native_hash = native_implementation_fingerprint()
    profiles = _validate_functional(root, store, release, lock_hash)
    # Only the Linux battery measures the profile-only pairs; Windows certifies Red alone.
    # Linux must have the audit, whatever the file holds; a missing file fails at _read.
    linux = environment.platform == "linux"
    pair_audit = _read(root, "runtime-audit-pairs.json") if linux else None
    if linux:
        profiles = {**profiles, **validate_pair_audit(pair_audit, lock_hash, native_hash)}
    gold, child, phases = _validate_certificates(store, release)
    certificate = _certificate(
        lock_hash, source, native_hash, profiles, phases, environment.platform, pair_audit=pair_audit
    )
    evidence = {
        "environment_hash": lock_hash, "implementation_hash": source,
        "accepted_implementation_hash": source, "native_implementation_hash": native_hash,
    }
    artifacts = [
        "reports/verification/native-release.json", "reports/verification/native-fixtures-final.json",
        "reports/verification/native-reorder.json", "reports/verification/native-settlement.json",
        "reports/verification/native-invalid.json", "reports/verification/native-faults.json",
        "reports/verification/runtime-audit-WHITE.json", "reports/verification/runtime-audit-GOLD.json",
    ]
    for key in ("AT-04", "AT-05", "AT-07", "AT-08", "AT-09", "AT-10", "AT-11", "AT-12", "AT-23"):
        evidence[key] = {"status": "passed", "evidence_kind": "NATIVE", "artifacts": artifacts}
    if linux:
        evidence["profile_only_pairs"] = {
            "status": "passed", "evidence_kind": "NATIVE", "artifacts": [PAIRS_ARTIFACT],
            "scope": PAIRS_SCOPE, "restoration_certified": False,
        }
    public = _public(store, lock, gold, child, environment.platform)
    atomic_json(root / "reports/verification/public-native-diagnostic.json", public)
    summary = {
        "ordinary_runs": release["ordinary_runs"], "branch": release["branch"],
        "certified_phases": sorted(phases),
        "restoration": "seed-prefix; direct saves only where individually certified",
        "paid_calls": 0, "evidence_kind": "NATIVE_CALIBRATION", "evaluation_eligible": False,
    }
    template = (Path(__file__).parent / "templates/native-diagnostic.html").read_text()
    html_report = template.replace("{{SUMMARY_JSON}}", html.escape(json.dumps(summary, indent=2)))
    (root / "reports/verification/native-diagnostic-report.html").write_text(html_report)
    atomic_json(root / "reports/verification/native-diagnostic-report.json", summary)
    _publish_gate(root, certificate, evidence)
    return {"native_capability": "passed", "configurations": certificate["configurations"],
            "phases": sorted(phases), "paid_calls": 0}


def _publish_gate(root: Path, certificate: dict, evidence: dict):
    """Write immutable evidence before changing the mutable selection pointer."""
    atomic_json(root / "private" / ("capability-record-" + certificate["certificate_id"] + ".json"),
                certificate, immutable=True)
    atomic_json(root / "reports/verification/native-evidence.json", evidence)
    atomic_json(root / "private/capability-certificate.json", certificate)

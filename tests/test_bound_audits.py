"""Publish binds the runtime audits it validated into the certificate by digest; the store
checks them as publish did before it writes a generation, keeps them in the generation, and
admission checks them again from there."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cloud_support import (
    BUNDLE_SHA256,
    CERTIFICATE_ID,
    LOCK,
    NATIVE_FINGERPRINT,
    packed,
    seed_certificate,
    snapshot,
)

from balatro_horizons.cloud import certificates
from balatro_horizons.storage.journal import digest

PROFILE = "a" * 64
WHITE = "reports/verification/runtime-audit-WHITE.json"
GOLD = "reports/verification/runtime-audit-GOLD.json"
REFUSED = "CERTIFICATE_PROFILE_EVIDENCE_MISMATCH"


def audit(**changes):
    return {"fresh_processes": 2, "launch_profile_hashes": [PROFILE] * 2,
            "environment_hash": digest(LOCK)} | changes


def members(certificate=(), white=(), bound=(), drop=()):
    """A battery's evidence archive members: the lock, the certificate and its record, and
    both stakes' audits, which the certificate binds by sha256 unless `bound` changes it."""
    audits = {WHITE: json.dumps(audit(**dict(white))).encode(), GOLD: json.dumps(audit()).encode()}
    binding = {name: hashlib.sha256(data).hexdigest() for name, data in audits.items()}
    issued = {"status": "passed", "platform": "linux", "certificate_id": CERTIFICATE_ID,
              "environment_hash": digest(LOCK), "native_implementation_hash": NATIVE_FINGERPRINT,
              "profile_hash": PROFILE, "runtime_audits": binding | dict(bound)} | dict(certificate)
    data = json.dumps({key: value for key, value in issued.items() if value is not None}).encode()
    files = {"private/environment.lock.json": json.dumps(LOCK).encode(),
             "private/capability-certificate.json": data,
             f"private/capability-record-{CERTIFICATE_ID}.json": data, **audits}
    return {name: value for name, value in files.items() if name not in drop}


RECORD = SimpleNamespace(game_id="r1",
                         harness=SimpleNamespace(native_fingerprint=NATIVE_FINGERPRINT))


def store(tmp_path, files):
    """Store `files` over an existing selection; the outcome and the store before and after."""
    ledger = tmp_path / "ledger"
    seed_certificate(ledger)
    before = snapshot(ledger / "certified")
    archive = tmp_path / "evidence.tar.gz"
    archive.write_bytes(packed(files))
    outcome = certificates.store_certificate(archive, RECORD, BUNDLE_SHA256, ledger)
    return outcome, before, snapshot(ledger / "certified")


def test_the_store_keeps_the_bound_audits_in_the_generation_it_selects(tmp_path):
    files = members()
    outcome, before, after = store(tmp_path, files)
    assert outcome == "stored"
    added = {Path(path).name: value for path, value in after.items() if path not in before}
    assert added.get("runtime-audit-WHITE.json") == ("file", files[WHITE])
    assert added.get("runtime-audit-GOLD.json") == ("file", files[GOLD])


STORE_REFUSALS = {
    "wrong_lock": members(white={"environment_hash": "0" * 64}),
    "one_declared_two_listed": members(white={"fresh_processes": 1}),
    "three_declared_two_listed": members(white={"fresh_processes": 3}),
    "one_process": members(white={"fresh_processes": 1, "launch_profile_hashes": [PROFILE]}),
    "another_profile": members(white={"launch_profile_hashes": ["b" * 64] * 2}),
    "bytes_not_bound": members(bound={WHITE: "c" * 64}),
    "audit_missing": members(drop={GOLD}),
    "no_binding": members(certificate={"runtime_audits": None}),
    "extra_binding": members(bound={"reports/verification/other.json": "c" * 64}),
}


@pytest.mark.parametrize("files", STORE_REFUSALS.values(), ids=STORE_REFUSALS)
def test_the_store_refuses_audits_publish_would_refuse_and_keeps_the_selection(tmp_path, files):
    outcome, before, after = store(tmp_path, files)
    assert outcome == "profile_evidence_mismatch"
    assert after == before


HARNESS = SimpleNamespace(native_fingerprint=NATIVE_FINGERPRINT)


def admitted(tmp_path, files):
    """Seed `files` as the selected generation, by basename, and read it as a launch does."""
    seed_certificate(tmp_path, {Path(name).name: data for name, data in files.items()})
    try:
        certificates.selected_certificate(tmp_path, BUNDLE_SHA256, HARNESS, ("RED", "WHITE"))
    except certificates.CertificateRefused as refusal:
        return str(refusal)
    return None


def test_admission_takes_a_generation_whose_audits_back_its_profile(tmp_path):
    assert admitted(tmp_path, members()) is None


def test_admission_refuses_a_generation_an_older_store_wrote_without_the_audits(tmp_path):
    assert admitted(tmp_path, members(drop={WHITE, GOLD})) == REFUSED


def test_admission_refuses_a_generation_whose_audit_bytes_are_not_the_bound_ones(tmp_path):
    files = members()
    files[WHITE] = json.dumps(audit(), indent=1).encode()
    assert admitted(tmp_path, files) == REFUSED


def test_admission_refuses_a_generation_whose_certificate_binds_nothing(tmp_path):
    assert admitted(tmp_path, members(certificate={"runtime_audits": None})) == REFUSED


def test_a_stored_generation_is_admitted(tmp_path):
    ledger = tmp_path / "ledger"
    archive = tmp_path / "evidence.tar.gz"
    archive.write_bytes(packed(members()))
    assert certificates.store_certificate(archive, RECORD, BUNDLE_SHA256, ledger) == "stored"
    used = certificates.selected_certificate(ledger, BUNDLE_SHA256, HARNESS, ("PLASMA", "GOLD"))
    assert used.bytes == len(members()["private/capability-certificate.json"])

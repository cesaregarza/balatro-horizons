"""A play run's launch and install, offline: the harness archive it packs, the selected
certificate it reads and checks before anything is recorded, and the certificate's push
and descriptor. The fake provider, transport and git stand in, so nothing connects.
"""

import hashlib
import json
import shlex

import pytest
from cloud_support import (
    BUNDLE_SHA256,
    CERTIFICATE_ID,
    COMMIT,
    GENERATION,
    HEAD_ARCHIVE,
    NATIVE_FINGERPRINT,
    Cloud,
    certificate_files,
    described,
    game_arguments,
    seed_certificate,
    snapshot,
)

from balatro_horizons.cloud.install import KIND_FILES, WORKER_FILES, WORKER_SOURCE
from balatro_horizons.cloud.ledger import CertificateUsed, Harness
from balatro_horizons.cloud.worker import worker

CERTIFICATE = "capability-certificate.json"
RECORD = f"capability-record-{CERTIFICATE_ID}.json"
LOCK = "environment.lock.json"
CERTIFIED = certificate_files()[CERTIFICATE]


@pytest.fixture
def cloud(tmp_path):
    return Cloud(tmp_path / "cloud")


def calls_for(cloud, step):
    return [call for call in cloud.transport.calls if call[0] == step]


def folder(cloud):
    return cloud.root / "certified" / BUNDLE_SHA256


def test_a_play_launch_packs_the_harness_and_records_the_certificate_it_read(cloud):
    controller = cloud.controller()
    stored = snapshot(cloud.root / "certified")
    assert controller.launch("r1")["outcome"] == "launched"
    game = cloud.game("r1")
    assert (game.kind, game.harness) == ("play", Harness(
        commit=COMMIT, **described(HEAD_ARCHIVE), native_fingerprint=NATIVE_FINGERPRINT))
    assert game.certificate_used == CertificateUsed(generation=GENERATION,
                                                    **described(CERTIFIED))
    assert (cloud.root / "harness" / "r1.tar.gz").read_bytes() == HEAD_ARCHIVE
    assert cloud.git.commands == [["status", "--porcelain"],
                                  ["rev-parse", "--verify", "HEAD^{commit}"],
                                  ["archive", "--format=tar.gz", COMMIT]]
    # The launch only reads the store.
    assert snapshot(cloud.root / "certified") == stored
    saved = json.loads((cloud.root / "runs" / "r1.json").read_text())
    kept = json.loads((cloud.root / "games" / "r1.json").read_text())
    assert "kind" not in saved and "certificate_used" not in saved
    assert kept["certificate_used"]["generation"] == GENERATION


def test_a_dirty_checkout_refuses_a_play_launch_before_the_certificate_is_read(cloud):
    cloud.git.changes = b" M pyproject.toml\n"
    assert cloud.controller().launch("r1") == {
        "outcome": "refused", "run_id": "r1", "reasons": ["HARNESS_TREE_DIRTY"]}
    assert cloud.ledger.get("r1") is None and cloud.creates() == []
    assert not (cloud.root / "harness").exists()


def seeded(files):
    return lambda cloud: seed_certificate(cloud.root, files)


def without(name):
    return seeded({found: data for found, data in certificate_files().items() if found != name})


def pointer(data):
    def arrange(cloud):
        seed_certificate(cloud.root)
        (folder(cloud) / "selected.json").write_bytes(data)

    return arrange


def linked_pointer(cloud):
    seed_certificate(cloud.root)
    (folder(cloud) / "selected.json").rename(cloud.root / "selected.json")
    (folder(cloud) / "selected.json").symlink_to(cloud.root / "selected.json")


def nothing(cloud):
    pass


# The record's bytes with one byte changed.
RECORD_OFF = certificate_files()[RECORD][:-1] + bytes([certificate_files()[RECORD][-1] ^ 1])
REFUSALS = {
    "nothing-stored": (nothing, "CERTIFICATE_NOT_SELECTED"),
    "garbled-pointer": (pointer(b"{not json"), "CERTIFICATE_UNREADABLE"),
    "pointer-escapes": (pointer(b'{"generation": "../elsewhere"}'), "CERTIFICATE_UNREADABLE"),
    "no-generation": (pointer(b'{"generation": "r9.missing0"}'), "CERTIFICATE_UNREADABLE"),
    "linked-pointer": (linked_pointer, "CERTIFICATE_UNREADABLE"),
    "no-certificate": (without(CERTIFICATE), "CERTIFICATE_UNREADABLE"),
    "no-record": (without(RECORD), "CERTIFICATE_UNREADABLE"),
    "no-lock": (without(LOCK), "CERTIFICATE_UNREADABLE"),
    "no-certificate-id": (seeded(certificate_files({"certificate_id": None})),
                          "CERTIFICATE_UNREADABLE"),
    "record-one-byte-off": (seeded(certificate_files() | {RECORD: RECORD_OFF}),
                            "CERTIFICATE_RECORD_MISMATCH"),
    "not-passed": (seeded(certificate_files({"status": "failed"})),
                   "CERTIFICATE_NOT_PASSED_ON_LINUX"),
    "not-linux": (seeded(certificate_files({"platform": "windows"})),
                  "CERTIFICATE_NOT_PASSED_ON_LINUX"),
    "environment": (seeded(certificate_files({"environment_hash": "0" * 64})),
                    "CERTIFICATE_LOCK_MISMATCH"),
    "bundle": (seeded(certificate_files(lock={"bundle_sha256": "f" * 64})),
               "CERTIFICATE_LOCK_MISMATCH"),
    "native": (seeded(certificate_files({"native_implementation_hash": "e" * 64})),
               "CERTIFICATE_HARNESS_MISMATCH"),
    "no-profile": (seeded(certificate_files({"profile_hash": None})),
                   "CERTIFICATE_PROFILE_MISSING"),
    "bad-profile": (seeded(certificate_files({"profile_hash": "not a hash"})),
                    "CERTIFICATE_PROFILE_MISSING"),
    "old-schema": (seeded(certificate_files({"profile_hash": None, "configurations": [
        ["RED", "WHITE"]], "profile_hashes": {"RED/WHITE": "a" * 64}})),
                   "CERTIFICATE_PROFILE_MISSING"),
}


@pytest.mark.parametrize(("arrange", "code"), REFUSALS.values(), ids=REFUSALS)
def test_a_certificate_the_launch_cannot_use_is_refused_with_nothing_recorded_or_left(
        cloud, arrange, code):
    cloud.seeded = True
    arrange(cloud)
    controller = cloud.controller()
    stored = snapshot(cloud.root / "certified")
    assert controller.launch("r1") == {"outcome": "refused", "run_id": "r1", "reasons": [code]}
    assert cloud.ledger.get("r1") is None and cloud.creates() == []
    # The harness it packed is gone, no host key was pinned and the store is untouched.
    assert {path.name for path in cloud.root.rglob("*") if path.is_file()
            and "certified" not in path.parts and path.name != "selected.json"} == {
        "inventory.json", "ledger.lock"}
    assert snapshot(cloud.root / "certified") == stored


def test_the_install_pushes_the_certificate_after_the_harness_and_starts_with_both_descriptors(
        cloud):
    controller = cloud.controller()
    controller.launch("r1")
    controller.tick()
    assert cloud.transport.steps() == cloud.install_steps()
    pushes = calls_for(cloud, "push_worker")
    names = [shlex.split(call[1][-1])[-1].rsplit("/", 1)[-1] for call in pushes]
    assert names == [*WORKER_FILES, KIND_FILES["play"]] == [
        "worker.py", "reset.py", "diagnostics.py", "capture.py", "harness_setup.py",
        "pins.toml", "episode.py"]
    for name, (_, _, stdin, _) in zip(names, pushes, strict=True):
        assert stdin == (WORKER_SOURCE / name).read_bytes()
    (push,) = calls_for(cloud, "push_certificate")
    assert push[2] == folder(cloud) / "generations" / GENERATION / CERTIFICATE
    assert shlex.split(push[1][-1])[-1] == "/var/lib/bh-worker/games/r1/certificate.json"
    (start,) = calls_for(cloud, "start")
    command = game_arguments(start[1][-1])
    sha256 = hashlib.sha256(CERTIFIED).hexdigest()
    assert command[:command.index("--bundle-name")] == [
        "--game-id", "r1", "--assignment", "1", "--worker-id", "r1", "--kind", "play", "--harness-bytes", str(len(HEAD_ARCHIVE)),
        "--harness-sha256", hashlib.sha256(HEAD_ARCHIVE).hexdigest(),
        "--certificate-bytes", str(len(CERTIFIED)), "--certificate-sha256", sha256,
        "--game-memory-reserve-mib", "2048", "--host-memory-floor-mib", "256"]
    job = worker.parse_job(command)
    assert (job.kind, job.certificate_bytes, job.certificate_sha256) == (
        "play", len(CERTIFIED), sha256)

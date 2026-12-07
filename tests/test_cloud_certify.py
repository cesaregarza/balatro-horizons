"""A certify run, offline: the harness archive, the install, the heartbeat, the evidence copy
and the certificate store, with the fake provider, a fake SSH transport and a fake git.
Nothing connects. Only the test of a real checkout runs git, in a temporary repository.
"""

import errno
import hashlib
import io
import json
import os
import shlex
import stat
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from cloud_support import (
    BUNDLE_SHA256,
    CERTIFICATE_ID,
    COMMIT,
    EVIDENCE_ARCHIVE,
    HEAD_ARCHIVE,
    HEAD_FILES,
    NATIVE_FINGERPRINT,
    Cloud,
    FakeTransport,
    described,
    evidence_files,
    packed,
    three_process_audit,
    worker_status,
)
from test_cloud_worker_certify import fails_in_a_case, members
from worker_support import Clock, FakeMachine, layout_in

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud import certificates, results
from balatro_horizons.cloud import controller as controller_module
from balatro_horizons.cloud.harness import Checkout
from balatro_horizons.cloud.install import KIND_FILES, WORKER_FILES, WORKER_SOURCE
from balatro_horizons.cloud.ledger import Ledger, RunRecord
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.cloud.worker import worker


@pytest.fixture
def cloud(tmp_path):
    return Cloud(tmp_path / "cloud", kind="certify")


def calls_for(cloud, step):
    return [call for call in cloud.transport.calls if call[0] == step]


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_a_certify_launch_records_its_kind_and_the_harness_it_packed(cloud):
    assert cloud.controller().launch("r1")["outcome"] == "launched"
    record = cloud.ledger.get("r1")
    assert record.kind == "certify"
    assert record.harness.model_dump() == {"commit": COMMIT, **described(HEAD_ARCHIVE),
                                           "native_fingerprint": NATIVE_FINGERPRINT}
    archive = cloud.root / "harness" / "r1.tar.gz"
    assert archive.read_bytes() == HEAD_ARCHIVE and mode(archive) == 0o600
    assert [path.name for path in archive.parent.iterdir()] == ["r1.tar.gz"]
    assert cloud.git.commands == [["status", "--porcelain"],
                                  ["rev-parse", "--verify", "HEAD^{commit}"],
                                  ["archive", "--format=tar.gz", COMMIT]]
    saved = json.loads((cloud.root / "runs" / "r1.json").read_text())
    assert (saved["kind"], saved["harness"]["commit"]) == ("certify", COMMIT)


def test_a_dirty_checkout_is_refused_before_anything_is_packed_or_recorded(cloud):
    cloud.git.changes = b" M pyproject.toml\n?? notes.txt\n"
    assert cloud.controller().launch("r1") == {
        "outcome": "refused", "run_id": "r1", "reasons": ["HARNESS_TREE_DIRTY"]}
    assert cloud.ledger.get("r1") is None and cloud.creates() == []
    assert cloud.git.commands == [["status", "--porcelain"]]
    assert not (cloud.root / "harness").exists()


@pytest.mark.parametrize("failing", ["status", "rev-parse", "archive"])
def test_a_checkout_git_cannot_read_or_pack_is_refused_with_nothing_left(cloud, failing):
    cloud.git.failing = {failing}
    assert cloud.controller().launch("r1") == {
        "outcome": "refused", "run_id": "r1", "reasons": ["HARNESS_UNAVAILABLE"]}
    assert cloud.ledger.get("r1") is None and cloud.creates() == []
    # The admission's own files are all there is: no archive, no partial, no pin.
    assert {path.name for path in cloud.root.rglob("*") if path.is_file()} == {
        "inventory.json", "ledger.lock"}


def test_the_install_pushes_the_certify_stages_and_the_harness_and_passes_the_kind(cloud):
    controller = cloud.controller()
    controller.launch("r1")
    controller.tick()
    assert cloud.transport.steps() == cloud.install_steps()
    pushes = calls_for(cloud, "push_worker")
    names = [shlex.split(call[1][-1])[-1].rsplit("/", 1)[-1] for call in pushes]
    assert names == [*WORKER_FILES, KIND_FILES["certify"]] == [
        "worker.py", "diagnostics.py", "harness_setup.py", "pins.toml", "certify.py"]
    for name, (_, _, stdin, _) in zip(names, pushes, strict=True):
        assert stdin == (WORKER_SOURCE / name).read_bytes()
    (push,) = calls_for(cloud, "push_harness")
    assert push[2] == cloud.root / "harness" / "r1.tar.gz"
    assert shlex.split(push[1][-1])[-1] == "/var/lib/bh-worker/harness.tar.gz"
    (start,) = calls_for(cloud, "start")
    command = shlex.split(start[1][-1])
    script = command.index("/var/lib/bh-worker/worker.py")
    assert command[script + 1:command.index("--bundle-name")] == [
        "--kind", "certify", "--harness-bytes", str(len(HEAD_ARCHIVE)),
        "--harness-sha256", hashlib.sha256(HEAD_ARCHIVE).hexdigest()]
    job = worker.parse_job(command[script + 1:])
    assert (job.kind, job.harness_bytes, job.harness_sha256) == (
        "certify", len(HEAD_ARCHIVE), hashlib.sha256(HEAD_ARCHIVE).hexdigest())


def test_a_certify_run_runs_once_its_battery_starts(cloud):
    # The lock stage is not the battery yet.
    cloud.transport.statuses = [b"", worker_status("running", "harness"),
                                worker_status("running", "lock"),
                                worker_status("running", "battery", beats=3)]
    controller = cloud.controller()
    controller.launch("r1")
    states = []
    # The first tick installs; each later one reads the next status.
    for _ in range(5):
        controller.tick()
        states.append(cloud.ledger.get("r1").state)
    assert states == ["provisioning"] * 4 + ["running"]
    record = cloud.ledger.get("r1")
    assert (record.worker_status.stage, record.beats_seen) == ("battery", 3)


def running(cloud, beats=1):
    """A certify run whose battery is running, read through the SSH channel."""
    cloud.transport.statuses = [worker_status("running", "battery", beats=beats)]
    return cloud.launched(controller=cloud.controller(channel=None))


def test_a_growing_heartbeat_count_restarts_the_grace(cloud):
    controller = running(cloud)
    # Each read is 100 seconds after the last, within the 120-second grace only while the
    # count grows.
    for beats in (2, 3, 4):
        cloud.transport.statuses = [worker_status("running", "battery", beats=beats)]
        cloud.clock.advance(100)
        controller.tick()
        assert cloud.ledger.get("r1").state == "running"
    assert cloud.ledger.get("r1").beats_seen == 4
    cloud.clock.advance(100)
    controller.tick()
    assert cloud.ledger.get("r1").state == "running"
    cloud.clock.advance(21)
    controller.tick()
    cloud.assert_torn_down("r1", "heartbeat_lost")


def test_a_battery_that_hangs_with_its_worker_alive_ends_at_the_run_deadline(cloud):
    controller = running(cloud)
    beats = 1
    while cloud.ledger.get("r1").state == "running":
        beats += 1
        cloud.transport.statuses = [worker_status("running", "battery", beats=beats)]
        cloud.clock.advance(100)
        controller.tick()
    record = cloud.assert_torn_down("r1", "deadline")
    assert (record.results_copy, record.certificate) == (None, None)


def finishes(cloud, evidence=EVIDENCE_ARCHIVE, state="finished", reason=None):
    """The battery ends with `evidence` packed, and the tick that reads it ends the run."""
    controller = running(cloud)
    cloud.transport.evidence = evidence
    cloud.transport.statuses = [worker_status(state, "battery", reason, beats=9,
                                              evidence=evidence)]
    cloud.clock.advance(10)
    controller.tick()


def folder(cloud):
    return cloud.root / "certified" / BUNDLE_SHA256


def files_in(directory):
    return {path.name: path.read_bytes() for path in directory.iterdir()}


def selected(cloud):
    """The generation the pointer names, or None before any store."""
    pointer = folder(cloud) / "selected.json"
    return json.loads(pointer.read_bytes())["generation"] if pointer.exists() else None


def stored(cloud):
    """The selected generation's files, read as a reader must: the pointer, then only the
    generation it names."""
    name = selected(cloud)
    return files_in(folder(cloud) / "generations" / name) if name else {}


def generations(cloud):
    """Every generation's files, by its directory's name."""
    root = folder(cloud) / "generations"
    return {path.name: files_in(path) for path in root.iterdir()} if root.is_dir() else {}


def kept(files):
    """What a store keeps of a battery's evidence files: the private ones, by file name."""
    return {name.removeprefix("private/"): data for name, data in files.items()
            if name.startswith("private/")}


def test_a_passed_battery_is_copied_checked_and_stored_before_its_verified_teardown(cloud):
    deletes = []
    delete = cloud.provider.delete_droplet

    def deleting(droplet_id):
        deletes.append(stored(cloud))
        return delete(droplet_id)

    cloud.provider.delete_droplet = deleting
    finishes(cloud)
    record = cloud.assert_torn_down("r1", "succeeded")
    assert (record.results_copy, record.certificate) == ("copied", "stored")
    copied = cloud.root / "results" / "r1.tar.gz"
    assert copied.read_bytes() == EVIDENCE_ARCHIVE and mode(copied) == 0o600
    assert [path.name for path in copied.parent.iterdir()] == ["r1.tar.gz"]
    # The copy streamed to a file of its own, capped at 15 minutes.
    (copy,) = calls_for(cloud, "evidence")
    assert copy[3] == 900 and len(cloud.transport.streamed) == 1
    assert cloud.transport.streamed[0].parent == copied.parent
    assert shlex.split(copy[1][-1])[:3] == ["head", "-c", str((1 << 30) + 1)]
    name = selected(cloud)
    assert name.startswith("r1.") and stored(cloud) == kept(evidence_files())
    assert generations(cloud) == {name: kept(evidence_files())}
    assert mode(folder(cloud) / "generations" / name) == 0o700
    assert all(mode(path) == 0o600 for path in (cloud.root / "certified").rglob("*.json"))
    # Every copy and store came before the teardown's first delete.
    assert deletes and deletes[0] == kept(evidence_files())


def test_the_pointer_is_written_last_once_its_generation_is_whole(cloud, monkeypatch):
    written = []
    write_bytes, write_json = certificates.durable_bytes, certificates.durable_json

    def recording_bytes(path, data, **options):
        written.append(path)
        write_bytes(path, data, **options)

    def recording_json(path, value, **options):
        written.append(path)
        write_json(path, value, **options)

    monkeypatch.setattr(certificates, "durable_bytes", recording_bytes)
    monkeypatch.setattr(certificates, "durable_json", recording_json)
    finishes(cloud)
    generation = folder(cloud) / "generations" / selected(cloud)
    assert written[-1] == folder(cloud) / "selected.json"
    assert sorted(written[:-1]) == sorted(generation / name for name in kept(evidence_files()))


# A second valid certification of the same bundle, with a lock of its own.
SECOND = "d4" * 16
RECERTIFIED = evidence_files({"certificate_id": SECOND}, {"game_sha256": "4" * 64})


def certified_once(cloud):
    """A first run stores its certificate: the generation it selects, by name and files."""
    finishes(cloud)
    cloud.assert_torn_down("r1", "succeeded")
    return selected(cloud), stored(cloud)


def recertifies(cloud, files=RECERTIFIED):
    """A second run of the same bundle finishes with `files` packed."""
    cloud.transport.statuses = [worker_status("running", "battery", beats=1)]
    controller = cloud.launched("r2", controller=cloud.controller(channel=None))
    evidence = packed(files)
    cloud.transport.evidence = evidence
    cloud.transport.statuses = [worker_status("finished", "battery", beats=2, evidence=evidence)]
    controller.tick()


def refuse(*arguments, **options):
    raise OSError("refused")


def failing_step(monkeypatch, name, step):
    """The real durable write of the file called `name` fails at `step` alone: "temporary",
    the sync of its temporary file; "replace", its replace; or "directory", the sync of its
    directory once it has replaced the old file. Every other step and write goes through."""
    fsync, replace = os.fsync, os.replace
    replaced = []

    def failing_fsync(descriptor):
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        temporary = path.name.startswith(f"{name}.") and path.suffix == ".tmp"
        if (step == "temporary" and temporary) or path in replaced:
            replaced.clear()
            raise OSError(errno.EIO, "not synced")
        fsync(descriptor)

    def failing_replace(source, target):
        if step == "replace" and Path(target).name == name:
            raise OSError(errno.EIO, "not replaced")
        replace(source, target)
        if step == "directory" and Path(target).name == name:
            replaced.append(Path(target).parent)

    monkeypatch.setattr(os, "fsync", failing_fsync)
    monkeypatch.setattr(os, "replace", failing_replace)


# Where a recertification's write fails: the file, and the step of its durable write.
FAILURES = {
    "record": (f"capability-record-{SECOND}.json", "temporary"),
    "lock": ("environment.lock.json", "temporary"),
    "certificate": ("capability-certificate.json", "temporary"),
    "certificate_sync": ("capability-certificate.json", "directory"),
    "pointer_temporary": ("selected.json", "temporary"),
    "pointer_replace": ("selected.json", "replace"),
}


def failing_at(monkeypatch, write):
    """The store's `write` fails: making its generation's directory, or one step of a
    file's durable write, as FAILURES names it."""
    if write == "generation":
        monkeypatch.setattr(certificates, "tempfile", SimpleNamespace(mkdtemp=refuse))
    else:
        failing_step(monkeypatch, *FAILURES[write])


@pytest.mark.parametrize("write", ["generation", *FAILURES])
def test_a_recertification_that_fails_before_it_selects_leaves_the_last_selection_usable(
        cloud, monkeypatch, write):
    first = certified_once(cloud)
    failing_at(monkeypatch, write)
    recertifies(cloud)
    record = cloud.assert_torn_down("r2", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("copied", "certificate_unwritable")
    # The pointer still names the first generation, whose files are as they were.
    assert (selected(cloud), stored(cloud)) == first
    lock, certificate = (json.loads(stored(cloud)[name]) for name in
                         ("environment.lock.json", "capability-certificate.json"))
    assert certificate["environment_hash"] == certificates.digest(lock)
    # A partly written generation stays where it is, named by nothing.
    assert len(generations(cloud)) == (1 if write == "generation" else 2)


def test_a_pointer_replaced_but_not_synced_is_uncertain_and_both_generations_stay_whole(
        cloud, monkeypatch):
    first_name, first_files = certified_once(cloud)
    failing_step(monkeypatch, "selected.json", "directory")
    recertifies(cloud)
    record = cloud.assert_torn_down("r2", "certificate_selection_uncertain")
    assert (record.results_copy, record.certificate) == ("copied", "selection_uncertain")
    # The pointer names the second generation now, though a power loss may undo that.
    name = selected(cloud)
    assert name.startswith("r2.") and stored(cloud) == kept(RECERTIFIED)
    # Both generations are whole, so whichever one the pointer names can be read.
    assert generations(cloud) == {first_name: first_files, name: kept(RECERTIFIED)}
    for files in generations(cloud).values():
        lock, certificate = (json.loads(files[member]) for member in
                             ("environment.lock.json", "capability-certificate.json"))
        assert certificate["environment_hash"] == certificates.digest(lock)


def test_a_second_certification_selects_a_generation_of_its_own_and_keeps_the_first(cloud):
    first_name, first_files = certified_once(cloud)
    recertifies(cloud)
    assert cloud.assert_torn_down("r2", "succeeded").certificate == "stored"
    name = selected(cloud)
    assert name.startswith("r2.") and stored(cloud) == kept(RECERTIFIED)
    # Two stores for one bundle leave two generations, the first unchanged.
    assert generations(cloud) == {first_name: first_files, name: kept(RECERTIFIED)}


def test_a_record_that_is_not_its_certificate_stores_nothing(cloud):
    first_name, first_files = certified_once(cloud)
    pointer = (folder(cloud) / "selected.json").read_bytes()
    # The record has the certificate's file name, but one field differs.
    recertifies(cloud, evidence_files({"certificate_id": SECOND}, record={"status": "failed"}))
    record = cloud.assert_torn_down("r2", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("copied", "record_mismatch")
    assert (folder(cloud) / "selected.json").read_bytes() == pointer
    assert generations(cloud) == {first_name: first_files}


@pytest.mark.parametrize(("certificate", "lock", "record_fields", "named"), [
    ({}, {}, {"status": "failed"}, "record_mismatch"),
    ({"status": "failed"}, {}, {}, "not_passed_on_linux"),
    ({"platform": "windows"}, {}, {}, "not_passed_on_linux"),
    ({"environment_hash": "0" * 64}, {}, {}, "environment_hash_mismatch"),
    ({}, {"bundle_sha256": "f" * 64}, {}, "bundle_mismatch"),
    ({"native_implementation_hash": "e" * 64}, {}, {}, "native_hash_mismatch"),
], ids=["record", "not_passed", "not_linux", "environment", "bundle", "native"])
def test_each_check_that_fails_alone_stores_nothing_and_is_named(cloud, certificate, lock,
                                                                  record_fields, named):
    finishes(cloud, packed(evidence_files(certificate, lock, record_fields)))
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("copied", named)
    assert not (cloud.root / "certified").exists()


def packed_with(files, *extra):
    """A gzipped tar of `files`, then each (name, data) in `extra`, repeats included."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, data in [*files.items(), *extra]:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return stream.getvalue()


RECORD = f"private/capability-record-{CERTIFICATE_ID}.json"
CERTIFICATE = "private/capability-certificate.json"


@pytest.mark.parametrize("evidence", [
    b"not an archive",
    packed({name: data for name, data in evidence_files().items() if name != RECORD}),
    packed({name: data for name, data in evidence_files().items() if name != CERTIFICATE}),
    packed(evidence_files() | {"private/environment.lock.json": b"[1, 2]"}),
    packed(evidence_files() | {"private/capability-certificate.json": b"{not json"}),
    packed_with(evidence_files(), ("private/environment.lock.json", b"{}")),
    packed(evidence_files({"certificate_id": "../../escape"})),
], ids=["not_an_archive", "no_record", "no_certificate", "lock_not_an_object", "garbled",
        "repeated", "bad_id"])
def test_evidence_the_store_cannot_read_stores_nothing_and_is_named(cloud, evidence):
    finishes(cloud, evidence)
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("copied", "evidence_unreadable")
    assert not (cloud.root / "certified").exists()


PAIRS = "reports/verification/runtime-audit-pairs.json"
LISTED = json.loads(evidence_files()[CERTIFICATE])["profile_only_pairs"]
PROFILES = json.loads(evidence_files()[CERTIFICATE])["profile_hashes"]
BASE = [["RED", "WHITE"], ["RED", "GOLD"]]


@pytest.mark.parametrize(("files", "named"), [
    (evidence_files({"profile_only_pairs": LISTED | {"pairs": [["BLUE", "GOLD"], ["RED", "BLACK"]]}}),
     "pairs_mismatch"),
    (evidence_files({"profile_only_pairs": LISTED | {"pairs": [["BLUE", "WHITE"]]}}),
     "pairs_mismatch"),
    (evidence_files({"configurations": [*BASE, ["BLUE", "GOLD"]]}), "pairs_mismatch"),
    (evidence_files({"profile_hashes": PROFILES | {"BLUE/GOLD": "c" * 64}}),
     "pair_audit_mismatch"),
    (evidence_files({"profile_hashes": PROFILES | {"BLACK/GOLD": "c" * 64}}), "pairs_mismatch"),
    ({name: data for name, data in evidence_files().items() if name != PAIRS},
     "evidence_unreadable"),
    (evidence_files() | {PAIRS: evidence_files(audit={"profile_stable": {"BLUE/GOLD": False}})[PAIRS]},
     "pair_audit_mismatch"),
    (evidence_files(audit={"native_implementation_hash": "e" * 64}), "pair_audit_mismatch"),
    (evidence_files(audit={key: three_process_audit()[key] for key in ("fresh_processes", "cases")}),
     "pair_audit_mismatch"),
    (evidence_files({"profile_only_pairs": LISTED | {"report_hash": "d" * 64}}),
     "pair_audit_mismatch"),
    ({name: data for name, data in evidence_files().items() if name != CERTIFICATE},
     "evidence_unreadable"),
], ids=["extra_pair", "wrong_pair", "blue_gold_in_configurations", "profile_not_the_audits",
        "extra_profile", "audit_missing", "audit_edited", "audit_native_hash",
        "three_processes", "report_hash_not_the_audits", "certificate_missing"])
def test_a_certificate_whose_profile_only_pairs_fail_leaves_the_selection_whole(
        cloud, files, named):
    first_name, first_files = certified_once(cloud)
    pointer = (folder(cloud) / "selected.json").read_bytes()
    recertifies(cloud, files)
    record = cloud.assert_torn_down("r2", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("copied", named)
    assert (folder(cloud) / "selected.json").read_bytes() == pointer
    assert generations(cloud) == {first_name: first_files}


def test_a_member_over_its_cap_is_never_read(cloud, monkeypatch):
    monkeypatch.setattr(certificates, "MEMBER_BYTES", 64)
    finishes(cloud)
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert record.certificate == "evidence_unreadable"


def test_a_store_that_cannot_be_written_is_named_and_the_teardown_follows(cloud):
    controller = running(cloud)
    (cloud.root / "certified").write_text("in the way\n")
    cloud.transport.statuses = [worker_status("finished", "battery", beats=2,
                                              evidence=EVIDENCE_ARCHIVE)]
    controller.tick()
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("copied", "certificate_unwritable")


# How the battery ended: the worker's state and reason, and the run's teardown reason.
ENDS = {"finished": ("finished", None, "certificate_not_stored"),
        "failed": ("failed", "bh evidence collect exit 1", "worker_failed:battery")}


@pytest.mark.parametrize("end", list(ENDS))
@pytest.mark.parametrize(("serve", "failure", "named"), [
    (lambda evidence: evidence[:-1], None, "evidence_mismatch"),
    (lambda evidence: evidence[:-1] + bytes([evidence[-1] ^ 1]), None, "evidence_mismatch"),
    (lambda evidence: b"", None, "evidence_missing"),
    (None, "failed", "ssh_failed"),
    (None, "unreachable", "ssh_unreachable"),
    (None, "timed_out", "ssh_timed_out"),
], ids=["short", "altered", "missing", "failed", "unreachable", "timed_out"])
def test_each_failed_copy_is_named_and_the_teardown_follows(cloud, serve, failure, named, end):
    state, reason, ended = ENDS[end]
    controller = running(cloud)
    if serve is not None:
        cloud.transport.evidence = serve(EVIDENCE_ARCHIVE)
    if failure is not None:
        cloud.transport.failures = {"evidence": failure}
    cloud.transport.statuses = [worker_status(state, "battery", reason, beats=2,
                                              evidence=EVIDENCE_ARCHIVE)]
    controller.tick()
    record = cloud.assert_torn_down("r1", ended)
    assert (record.results_copy, record.certificate) == (named, None)
    assert not (cloud.root / "results").exists() or not list((cloud.root / "results").iterdir())
    assert not (cloud.root / "certified").exists()


def test_an_archive_over_its_cap_is_named_too_large(cloud, monkeypatch):
    monkeypatch.setattr(results, "EVIDENCE_BYTES", 100)
    finishes(cloud)
    (copy,) = calls_for(cloud, "evidence")
    assert shlex.split(copy[1][-1])[:3] == ["head", "-c", "101"]
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("evidence_too_large", None)


def test_a_copy_cut_off_by_the_run_deadline_is_named_for_it(cloud):
    controller = running(cloud)
    record = cloud.ledger.get("r1")
    cloud.clock.advance((record.deadline - cloud.clock()).total_seconds() - 15)
    cloud.transport.statuses = [worker_status("finished", "battery", beats=2,
                                              evidence=EVIDENCE_ARCHIVE)]
    cloud.transport.durations = {"status": 10}
    cloud.transport.failures = {"evidence": "timed_out"}
    controller.tick()
    (copy,) = calls_for(cloud, "evidence")
    assert copy[3] == 5
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("no_time_left", None)


def test_a_copy_the_controller_cannot_write_is_named_and_the_teardown_follows(cloud):
    controller = running(cloud)
    (cloud.root / "results").write_text("in the way\n")
    cloud.transport.statuses = [worker_status("finished", "battery", beats=2,
                                              evidence=EVIDENCE_ARCHIVE)]
    controller.tick()
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == ("evidence_unwritable", None)


def test_a_finished_battery_with_no_archive_stores_nothing_and_the_teardown_follows(cloud):
    controller = running(cloud)
    cloud.transport.statuses = [worker_status("finished", "battery", beats=2)]
    controller.tick()
    record = cloud.assert_torn_down("r1", "certificate_not_stored")
    assert (record.results_copy, record.certificate) == (None, None)
    assert calls_for(cloud, "evidence") == []
    assert not (cloud.root / "certified").exists()


def test_a_failed_battery_brings_its_evidence_home_and_stores_no_certificate(cloud):
    finishes(cloud, state="failed", reason="bh evidence certify exit 1")
    record = cloud.assert_torn_down("r1", "worker_failed:battery")
    assert (record.results_copy, record.certificate) == ("copied", None)
    assert (cloud.root / "results" / "r1.tar.gz").read_bytes() == EVIDENCE_ARCHIVE
    assert not (cloud.root / "certified").exists()


def test_a_failed_battery_hands_its_failure_record_home_before_the_teardown(
        cloud, tmp_path, monkeypatch):
    # The worker's own run packs this archive. Its battery fails in an audited case, and the
    # case's failure record is in the archive.
    layout = layout_in(tmp_path / "machine")
    code, status, _ = fails_in_a_case(FakeMachine(layout, Clock()), layout, monkeypatch)
    evidence = (layout.worker / "evidence.tar.gz").read_bytes()
    assert (code, status["state"], status["stage"]) == (1, "failed", "battery")
    files = members(evidence)
    (name,) = [name for name in files if name.endswith("/failure.json")]
    record = json.loads(files[name][1])
    assert name == f"data/private_runs/{record['episode_id']}/failure.json"
    assert (record["case"], record["stage"]) == ("invalid_consumables", "native_action")
    copied, seen = cloud.root / "results" / "r1.tar.gz", []
    delete = cloud.provider.delete_droplet

    def deleting(droplet_id):
        seen.append((cloud.ledger.get("r1"), copied.read_bytes() if copied.exists() else b"",
                     (cloud.root / "certified").exists()))
        return delete(droplet_id)

    cloud.provider.delete_droplet = deleting
    controller = running(cloud)
    cloud.transport.evidence = evidence
    cloud.transport.statuses = [status]
    controller.tick()
    # At the first delete, the archive is home and checked with the record in it, and no
    # certificate is stored.
    kept, at_delete, certified = seen[0]
    archive = kept.worker_status.evidence_archive.model_dump()
    assert described(at_delete) == archive == described(evidence)
    assert members(at_delete)[name] == (0o600, files[name][1])
    assert (kept.results_copy, kept.certificate, certified) == ("copied", None, False)
    torn_down = cloud.assert_torn_down("r1", "worker_failed:battery")
    assert (torn_down.results_copy, torn_down.certificate) == ("copied", None)
    assert copied.read_bytes() == evidence and not (cloud.root / "certified").exists()


@pytest.mark.parametrize("stage", ["harness", "lock"])
def test_a_worker_that_fails_before_its_battery_brings_nothing_home(cloud, stage):
    cloud.transport.statuses = [worker_status("failed", stage, "uv exit 2")]
    controller = cloud.controller()
    controller.launch("r1")
    controller.tick()
    controller.tick()
    record = cloud.assert_torn_down("r1", f"worker_failed:{stage}")
    assert (record.results_copy, record.certificate) == (None, None)
    assert calls_for(cloud, "evidence") == []


def test_a_record_without_a_kind_reads_as_play(tmp_path):
    cloud = Cloud(tmp_path / "cloud")
    cloud.launched()
    saved = json.loads((cloud.root / "runs" / "r1.json").read_text())
    assert not {"kind", "beats_seen", "certificate"} & set(saved)
    assert Ledger(cloud.root).get("r1").kind == "play"
    # As a release before the harness episode wrote it.
    earlier = {name: value for name, value in saved.items()
               if name not in ("harness", "certificate_used")}
    record = RunRecord.model_validate(earlier)
    assert (record.kind, record.harness, record.certificate_used, record.beats_seen) == (
        "play", None, None, 0)


def test_the_launch_command_passes_its_kind_and_play_is_the_default(tmp_path, monkeypatch):
    cloud = Cloud(tmp_path / "cloud")
    launched = []

    def launch_batch(self, run_ids, kind="play", choice=None, report=None):
        launched.append((run_ids, kind, choice))
        return [{"outcome": "refused", "run_id": run_id, "reasons": ["STAND_IN"]}
                for run_id in run_ids]

    monkeypatch.setattr(controller_module.Controller, "launch_batch", launch_batch)
    monkeypatch.setattr(cloud_cli, "client_from_environment", lambda: cloud.provider)
    monkeypatch.setattr(cloud_cli, "OpenSsh", FakeTransport, raising=False)
    access, config = tmp_path / "cloud-access.yaml", tmp_path / "cloud.yaml"
    access.write_text(json.dumps(cloud.access_file()))
    config.write_text(json.dumps(cloud.settings.model_dump()))
    flags = ["--data-dir", str(tmp_path), "--cloud-config", str(config),
             "--access-config", str(access), "--allow-provider-calls"]
    main(["cloud", "launch", "r1", "--kind", "certify", *flags])
    main(["cloud", "launch", "r2", *flags])
    # Without episode options, each launch takes the heuristic on the smoke config.
    assert launched == [(["r1"], "certify", EpisodeChoice()), (["r2"], "play", EpisodeChoice())]


def git(repository, *arguments):
    # An empty address is enough for a fixture's commits.
    subprocess.run(["git", "-C", str(repository), "-c", "user.name=Test", "-c", "user.email=",
                    "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True)


def test_a_real_checkout_packs_its_head_and_refuses_any_change(tmp_path):
    repository = tmp_path / "checkout"
    files = HEAD_FILES
    for name, data in files.items():
        (repository / name).parent.mkdir(parents=True, exist_ok=True)
        (repository / name).write_bytes(data)
    subprocess.run(["git", "init", "-q", str(repository)], check=True, capture_output=True)
    git(repository, "add", ".")
    git(repository, "commit", "-q", "-m", "fixture")
    checkout = Checkout(repository)
    assert checkout.refusals() == []
    path = tmp_path / "ledger" / "harness" / "r1.tar.gz"
    harness = checkout.pack(path)
    head = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    with tarfile.open(path) as archive:
        packed_files = {member.name: archive.extractfile(member).read()
                        for member in archive if member.isfile()}
    assert packed_files == files
    assert (harness.commit, harness.bytes) == (head, path.stat().st_size)
    assert harness.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert harness.native_fingerprint == NATIVE_FINGERPRINT
    assert mode(path) == 0o600 and [p.name for p in path.parent.iterdir()] == ["r1.tar.gz"]
    (repository / "notes.txt").write_text("untracked\n")
    assert checkout.refusals() == ["HARNESS_TREE_DIRTY"]
    assert Checkout(tmp_path / "not-a-checkout").refusals() == ["HARNESS_UNAVAILABLE"]

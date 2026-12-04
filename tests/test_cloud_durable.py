"""Ledger writes survive power loss: file, rename and directory entries are all synced."""

import errno
import os

import pytest
from cloud_support import Cloud

from balatro_horizons.cloud.durable import ReplacedNotSynced, durable_bytes


def instrument(monkeypatch, events):
    fsync, replace = os.fsync, os.replace

    def recording_fsync(fd):
        events.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
        fsync(fd)

    def recording_replace(source, target):
        events.append(("replace", str(target)))
        replace(source, target)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(os, "replace", recording_replace)


def position(events, kind, path):
    matches = [i for i, event in enumerate(events) if event == (kind, str(path))]
    assert matches, f"no {kind} of {path} in {events}"
    return matches[0]


def test_record_is_synced_renamed_then_its_directory_synced(tmp_path, job_kind, monkeypatch):
    cloud = Cloud(tmp_path / "cloud", kind=job_kind)
    cloud.controller().launch("r1")
    events = []
    instrument(monkeypatch, events)
    cloud.controller().cancel("r1")
    runs = cloud.root / "runs"
    target = runs / "r1.json"
    renamed = position(events, "replace", target)
    synced = [i for i, (kind, path) in enumerate(events)
              if kind == "fsync" and path.startswith(str(runs / "")) and path.endswith(".tmp")]
    assert synced and synced[0] < renamed
    assert position(events, "fsync", runs) > renamed


def test_new_directories_are_synced_into_their_parents(tmp_path, job_kind, monkeypatch):
    events = []
    instrument(monkeypatch, events)
    cloud = Cloud(tmp_path / "data" / "cloud", kind=job_kind)
    cloud.provider.crash_at.add("before_create")
    with pytest.raises(BaseException, match="before_create"):
        cloud.controller().launch("r1")
    runs = cloud.root / "runs"
    renamed = position(events, "replace", runs / "r1.json")
    for directory in (tmp_path, tmp_path / "data", cloud.root):
        assert position(events, "fsync", directory) < renamed
    assert position(events, "fsync", runs) > renamed


def test_intent_record_is_durable_before_the_create_call(tmp_path, job_kind, monkeypatch):
    events = []
    instrument(monkeypatch, events)
    cloud = Cloud(tmp_path / "cloud", kind=job_kind)
    create = cloud.provider.create_droplet

    def recorded_create(spec):
        events.append(("create", spec.name))
        return create(spec)

    monkeypatch.setattr(cloud.provider, "create_droplet", recorded_create)
    cloud.controller().launch("r1")
    created = events.index(("create", "bh-r1"))
    assert position(events, "fsync", cloud.root / "runs") < created
    record = cloud.ledger.get("r1")
    assert record.deadline and record.reserved_usd == pytest.approx(0.2)


def failing(monkeypatch, step, target):
    """The durable write of `target` fails at `step` alone: "temporary", the sync of its
    temporary file; "replace", its replace; or "directory", the sync of its directory once
    it has replaced the old file."""
    fsync, replace = os.fsync, os.replace

    def failing_fsync(descriptor):
        path = os.readlink(f"/proc/self/fd/{descriptor}")
        temporary = step == "temporary" and path.endswith(".tmp")
        if temporary or (step == "directory" and path == str(target.parent)):
            raise OSError(errno.EIO, "not synced")
        fsync(descriptor)

    def failing_replace(source, destination):
        if step == "replace":
            raise OSError(errno.EIO, "not replaced")
        replace(source, destination)

    monkeypatch.setattr(os, "fsync", failing_fsync)
    monkeypatch.setattr(os, "replace", failing_replace)


def test_a_failed_directory_sync_after_the_replace_raises_replaced_not_synced(
        tmp_path, monkeypatch):
    target = tmp_path / "record.json"
    target.write_bytes(b"old")
    failing(monkeypatch, "directory", target)
    with pytest.raises(ReplacedNotSynced) as raised:
        durable_bytes(target, b"new")
    # Readers see the new file already; a power loss may still undo the replace.
    assert target.read_bytes() == b"new"
    cause = raised.value.__cause__
    assert type(cause) is OSError
    assert raised.value.args == cause.args == (errno.EIO, "not synced")


@pytest.mark.parametrize("step", ["temporary", "replace"])
def test_a_failure_before_the_replace_is_raised_as_it_was_and_the_old_file_stands(
        tmp_path, monkeypatch, step):
    target = tmp_path / "record.json"
    target.write_bytes(b"old")
    failing(monkeypatch, step, target)
    with pytest.raises(OSError) as raised:
        durable_bytes(target, b"new")
    assert not isinstance(raised.value, ReplacedNotSynced)
    assert target.read_bytes() == b"old"

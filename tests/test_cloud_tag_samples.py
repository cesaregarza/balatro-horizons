"""Teardown keeps the tag flags of a Droplet that still reads present after our DELETE.

Only the by-ID reads verification already makes are sampled: no extra call and no wait.
A sample holds two booleans, never the tags themselves, and nothing reads it to decide.
"""

import json
import stat
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from cloud_support import Cloud

from balatro_horizons.cloud import tag_samples, teardown
from balatro_horizons.cloud.gate import launch_refusals
from balatro_horizons.cloud.ledger import Ledger, LedgerBusy
from balatro_horizons.cloud.provider import Droplet
from balatro_horizons.cloud.settings import run_tag
from balatro_horizons.cloud.tag_samples import SAMPLES_KEPT, samples_dir, tag_flags, write_samples


def samples(cloud):
    directory = samples_dir(cloud.root)
    if not directory.exists():
        return {}
    return {int(path.stem): [json.loads(line) for line in path.read_text().split("\n") if line]
            for path in directory.iterdir()}


def destroy_keeping(cloud, monkeypatch, kept):
    """The provider's destroy keeps `kept` of the Droplet's tags while it is being destroyed."""
    destroy = cloud.provider.destroy

    def destroying(droplet_id):
        tags = cloud.provider.inventory[droplet_id].tags
        destroy(droplet_id)
        cloud.provider.inventory[droplet_id] = replace(
            cloud.provider.inventory[droplet_id], tags=tuple(t for t in tags if kept(t)))

    monkeypatch.setattr(cloud.provider, "destroy", destroying)


@pytest.mark.parametrize("kept,flags", [
    ("both", (True, True)), ("owner", (True, False)), ("neither", (False, False)),
])
def test_a_droplet_read_present_after_our_acknowledged_delete_leaves_one_sample(
    cloud, monkeypatch, kept, flags,
):
    controller = cloud.launched()
    droplet_id = cloud.owned_ids("r1")[0]
    owner = cloud.settings.owner_tag
    keep = {"both": lambda t: True, "owner": lambda t: t == owner, "neither": lambda t: False}
    destroy_keeping(cloud, monkeypatch, keep[kept])
    # One by-ID read while it is being destroyed, then 404.
    cloud.provider.destroy_reads = 1
    controller.cancel("r1", now=True)
    record = cloud.assert_torn_down("r1", "cancelled")
    [sample] = samples(cloud)[droplet_id]
    assert (sample["owner_tag"], sample["run_tag"]) == flags
    assert (sample["run_id"], sample["droplet_id"]) == ("r1", droplet_id)
    acknowledged = record.resource(droplet_id).acknowledged_at
    assert acknowledged.isoformat() <= sample["at"] <= record.verified_at.isoformat()
    text = (samples_dir(cloud.root) / f"{droplet_id}.jsonl").read_text()
    assert owner not in text and run_tag("r1") not in text
    assert stat.S_IMODE(samples_dir(cloud.root).stat().st_mode) == 0o700
    assert stat.S_IMODE((samples_dir(cloud.root) / f"{droplet_id}.jsonl").stat().st_mode) == 0o600


def test_an_id_cleared_on_the_action_log_without_our_acknowledgment_leaves_no_sample(
    cloud, monkeypatch,
):
    controller = cloud.launched()
    droplet_id = cloud.owned_ids("r1")[0]
    # Deleted by hand: gone, with a completed destroy in the action log and no DELETE of ours.
    droplet = cloud.provider.inventory.pop(droplet_id)
    cloud.provider.log_destroy(droplet_id)
    # With no read-after-write guarantee, verification's by-ID read can still show it, once.
    reads, get = [], cloud.provider.get_droplet

    def lagging(read_id, **options):
        found = get(read_id, **options)
        if read_id == droplet_id:
            reads.append(read_id)
            return droplet if len(reads) == 2 else found
        return found

    monkeypatch.setattr(cloud.provider, "get_droplet", lagging)
    controller.cancel("r1", now=True)
    record = cloud.assert_torn_down("r1", "cancelled")
    assert record.resource(droplet_id).acknowledged_at is None
    assert len(reads) >= 3 and ("delete", droplet_id) not in cloud.provider.calls
    assert samples(cloud) == {}


def test_a_run_whose_droplet_reads_404_at_once_leaves_no_sample(cloud):
    controller = cloud.launched()
    controller.cancel("r1", now=True)
    cloud.assert_torn_down("r1", "cancelled")
    assert samples(cloud) == {}


def test_reads_stop_at_the_first_droplet_present_and_only_it_is_sampled(cloud):
    controller = cloud.launched()
    # A second Droplet under the run's tags; teardown adopts it and deletes both.
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("r1"))
    # Both read back present for longer than the cleanup window.
    cloud.provider.destroy_reads = 10**9
    controller.cancel("r1", now=True)
    record = Ledger(cloud.root).get("r1")
    assert record.state == "cleanup_unverified" and len(record.resource_ids()) == 2
    found = samples(cloud)
    assert len(found) == 1
    [sampled] = found
    calls = cloud.provider.calls
    # Every by-ID read after both DELETEs is verification's, and each one stopped at `sampled`.
    after = calls[max(calls.index(("delete", i)) for i in record.resource_ids()) + 1:]
    assert len(found[sampled]) == after.count(("get", sampled)) > 1
    assert after.count(("get", (record.resource_ids() - {sampled}).pop())) == 0


def provider_calls(root, kind, monkeypatch, sampling):
    cloud = Cloud(root, kind=kind)
    with monkeypatch.context() as patch:
        if not sampling:
            patch.setattr(teardown, "write_samples", lambda *arguments: None)
        controller = cloud.launched()
        cloud.provider.destroy_reads = 3
        controller.cancel("r1", now=True)
        cloud.assert_torn_down("r1", "cancelled")
    return cloud.provider.calls, samples(cloud)


def test_the_provider_sees_the_same_calls_with_sampling_on_and_off(tmp_path, job_kind,
                                                                    monkeypatch):
    on, kept = provider_calls(tmp_path / "on", job_kind, monkeypatch, sampling=True)
    off, none = provider_calls(tmp_path / "off", job_kind, monkeypatch, sampling=False)
    assert on == off
    assert sum(map(len, kept.values())) == 3 and none == {}


def outcome(cloud, monkeypatch, write):
    """One cancel whose single verification read shows the Droplet present, then 404, with
    `write` in place of the sample write."""
    with monkeypatch.context() as patch:
        patch.setattr(tag_samples, "append_sample", write)
        controller = cloud.launched()
        cloud.provider.destroy_reads = 1
        controller.cancel("r1", now=True)
    record = Ledger(cloud.root).get("r1")
    refusals = launch_refusals(Ledger(cloud.root).read(), cloud.settings, cloud.clock())
    return (cloud.provider.calls, record.state, record.verified_at, record.settled_usd, refusals,
            cloud.alert_codes())


@pytest.mark.parametrize("failure", ["slow", "raises"])
def test_a_slow_or_failed_sample_write_changes_no_call_or_decision(tmp_path, job_kind,
                                                                  monkeypatch, capsys, failure):
    off = Cloud(tmp_path / "off", kind=job_kind)
    expected = outcome(off, monkeypatch, lambda *arguments: None)
    cloud = Cloud(tmp_path / failure, kind=job_kind)
    append = tag_samples.append_sample

    def slow(*arguments):
        # Past the whole cleanup window: written during verification, this would give up.
        cloud.clock.advance(cloud.settings.cleanup_verify_seconds + 1)
        append(*arguments)

    def raising(*arguments):
        raise OSError("disk full")

    capsys.readouterr()
    assert outcome(cloud, monkeypatch, {"slow": slow, "raises": raising}[failure]) == expected
    assert expected[1] == "torn_down"
    logged = [json.loads(line) for line in capsys.readouterr().err.split("\n")
              if "TAG_SAMPLE" in line]
    if failure == "raises":
        assert logged == [{"code": "TAG_SAMPLE_UNWRITTEN", "run_id": "r1"}]
        assert samples(cloud) == {}
    else:
        assert logged == [] and sum(map(len, samples(cloud).values())) == 1


def test_a_droplet_keeps_at_most_its_cap_of_samples(tmp_path):
    droplet = Droplet(id=7, name="worker", status="active", tags=("owner", run_tag("r1")))
    start = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    for second in range(SAMPLES_KEPT + 1):
        write_samples(tmp_path, [tag_flags("r1", droplet, start + timedelta(seconds=second),
                                           "owner")])
    lines = (samples_dir(tmp_path) / "7.jsonl").read_text().split("\n")
    assert lines[-1] == "" and len(lines) - 1 == SAMPLES_KEPT
    # The later samples are the ones dropped.
    last = start + timedelta(seconds=SAMPLES_KEPT - 1)
    assert json.loads(lines[-2])["at"] == last.isoformat()


def lock_checked(cloud, monkeypatch, before=lambda: None):
    """Route the sample write through a check that the ledger lock is free, taken with no
    wait, so a write made under the lock is seen. Returns each write's (lock free, count)."""
    write, seen = teardown.write_samples, []

    def checked(ledger_root, samples):
        try:
            with Ledger(ledger_root).lock(0):
                free = True
        except LedgerBusy:
            free = False
        seen.append((free, len(samples)))
        before()
        write(ledger_root, samples)

    monkeypatch.setattr(teardown, "write_samples", checked)
    return seen


def assert_written_after_the_lock(seen):
    assert seen and all(free for free, _ in seen)
    assert sum(count for _, count in seen) > 0


def stale_running(cloud, run_id):
    """A running run on a Droplet of its own, which the controller then stopped watching."""
    droplet = cloud.provider.seed(cloud.settings.owner_tag, run_tag(run_id))
    record, game = cloud.controller().persist_new(run_id, cloud.kind)
    record.remember(droplet.id)
    record.worker_started_at = game.grace_from = cloud.clock()
    record.move("running", cloud.clock())
    cloud.ledger.save(record)
    cloud.ledger.save_game(game)


def reconcile_pass(cloud, monkeypatch, before=None):
    """Two runs past their deadline and an orphan, each read present once after our DELETE,
    torn down by one reconcile pass. Returns what the pass did and what it left."""
    stale_running(cloud, "r1")
    stale_running(cloud, "r2")
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("lost"))
    cloud.clock.advance(2 * 3600)
    cloud.provider.destroy_reads = 1
    with monkeypatch.context() as patch:
        seen = lock_checked(cloud, patch, before) if before else patch.setattr(
            teardown, "write_samples", lambda *arguments: None)
        result = cloud.reconcile()
    files = {path.name: path.read_bytes() for path in sorted(cloud.ledger.runs_dir.iterdir())}
    return (cloud.provider.calls, files, cloud.ledger.inventory_path.read_bytes(),
            result), seen


@pytest.mark.parametrize("failure", ["slow", "raises"])
def test_a_reconcile_pass_writes_its_samples_after_the_lock_and_changes_nothing_else(
    tmp_path, job_kind, monkeypatch, capsys, failure,
):
    expected, _ = reconcile_pass(Cloud(tmp_path / "off", kind=job_kind), monkeypatch)
    assert [run["state"] for run in expected[3]["runs"] + expected[3]["orphans"]] == [
        "torn_down"] * 3
    cloud = Cloud(tmp_path / failure, kind=job_kind)

    def slow():
        cloud.clock.advance(cloud.settings.cleanup_verify_seconds + 1)

    if failure == "raises":
        def raising(*arguments):
            raise OSError("disk full")

        monkeypatch.setattr(tag_samples, "append_sample", raising)
    capsys.readouterr()
    observed, seen = reconcile_pass(cloud, monkeypatch, slow if failure == "slow" else
                                    lambda: None)
    assert observed == expected
    assert_written_after_the_lock(seen)
    logged = [json.loads(line) for line in capsys.readouterr().err.split("\n")
              if "TAG_SAMPLE" in line]
    if failure == "raises":
        assert {entry["run_id"] for entry in logged} == {"r1", "r2", "lost"}
    else:
        assert logged == [] and len(samples(cloud)) == 3


def test_a_reconcile_pass_that_raises_still_writes_its_samples(cloud, monkeypatch):
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("lost"))
    cloud.provider.destroy_reads = 1

    def failing(*arguments):
        raise OSError("disk full")

    monkeypatch.setattr(cloud.ledger, "save_inventory", failing)
    with pytest.raises(OSError):
        cloud.reconcile()
    assert len(samples(cloud)) == 1


def cancelled(cloud, monkeypatch):
    controller = cloud.launched()
    cloud.provider.destroy_reads = 1
    seen = lock_checked(cloud, monkeypatch)
    controller.cancel("r1", now=True)
    return seen


def recovered(cloud, monkeypatch):
    cloud.launched()
    cloud.clock.advance(2 * 3600)
    cloud.provider.destroy_reads = 1
    seen = lock_checked(cloud, monkeypatch)
    cloud.restarted().recover()
    cloud.assert_torn_down("r1", "deadline")
    return seen


def launched_past_an_orphan(cloud, monkeypatch):
    """The launch's admission sweep tears an orphan down under the ledger lock."""
    controller = cloud.controller()
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("lost"))
    cloud.provider.destroy_reads = 1
    seen = lock_checked(cloud, monkeypatch)
    assert controller.launch("r1")["outcome"] == "launched"
    cloud.assert_torn_down("lost", "orphan")
    return seen


@pytest.mark.parametrize("path", [cancelled, recovered, launched_past_an_orphan])
def test_each_controller_path_writes_its_samples_after_the_ledger_lock(cloud, monkeypatch,
                                                                       path):
    assert_written_after_the_lock(path(cloud, monkeypatch))


class BrokenStream:
    """A stderr whose writes and flushes fail."""

    def write(self, text):
        raise OSError("stderr unwritable")

    def flush(self):
        raise OSError("stderr unwritable")


def broken_writes(monkeypatch):
    """Both the sample append and the log line that reports it fail."""
    def raising(*arguments):
        raise OSError("disk full")

    monkeypatch.setattr(tag_samples, "append_sample", raising)
    monkeypatch.setattr(sys, "stderr", BrokenStream())


def test_a_pass_whose_append_and_log_both_fail_ends_as_with_sampling_off(tmp_path, job_kind,
                                                                         monkeypatch):
    expected, _ = reconcile_pass(Cloud(tmp_path / "off", kind=job_kind), monkeypatch)
    broken_writes(monkeypatch)
    observed, seen = reconcile_pass(Cloud(tmp_path / "broken", kind=job_kind), monkeypatch,
                                    lambda: None)
    assert observed == expected
    assert_written_after_the_lock(seen)


def test_a_pass_that_raises_keeps_its_own_error_when_the_append_and_log_both_fail(
    cloud, monkeypatch,
):
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("lost"))
    cloud.provider.destroy_reads = 1

    def failing(*arguments):
        raise OSError("inventory unsaved")

    monkeypatch.setattr(cloud.ledger, "save_inventory", failing)
    seen = lock_checked(cloud, monkeypatch)
    broken_writes(monkeypatch)
    with pytest.raises(OSError) as raised:
        cloud.reconcile()
    assert str(raised.value) == "inventory unsaved"
    assert seen == [(True, 1)]

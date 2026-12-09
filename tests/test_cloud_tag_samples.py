"""Teardown keeps the tag flags of a Droplet that still reads present after our DELETE.

Only the by-ID reads verification already makes are sampled: no extra call and no wait.
A sample holds two booleans, never the tags themselves, and nothing reads it to decide.
"""

import json
import stat
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from cloud_support import Cloud

from balatro_horizons.cloud import tag_samples, teardown
from balatro_horizons.cloud.gate import launch_refusals
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.provider import Droplet
from balatro_horizons.cloud.settings import run_tag
from balatro_horizons.cloud.tag_samples import SAMPLES_KEPT, note_tags, samples_dir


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
            patch.setattr(teardown, "note_tags", lambda *arguments: None)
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


def test_a_failed_sample_write_changes_nothing_but_the_log(tmp_path, job_kind, monkeypatch,
                                                           capsys):
    def failing(*arguments):
        raise OSError("disk full")

    results = []
    for name, broken in (("written", False), ("unwritten", True)):
        cloud = Cloud(tmp_path / name, kind=job_kind)
        with monkeypatch.context() as patch:
            if broken:
                patch.setattr(tag_samples, "append_sample", failing)
            controller = cloud.launched()
            cloud.provider.destroy_reads = 1
            capsys.readouterr()
            controller.cancel("r1", now=True)
            logged = capsys.readouterr().err
        record = cloud.assert_torn_down("r1", "cancelled")
        refusals = launch_refusals(Ledger(cloud.root).read(), cloud.settings, cloud.clock())
        results.append((record.state, record.settled_usd, refusals, cloud.alert_codes()))
        if broken:
            assert [json.loads(line) for line in logged.splitlines() if "TAG_SAMPLE" in line] == [
                {"code": "TAG_SAMPLE_UNWRITTEN", "run_id": "r1"}]
            assert samples(cloud) == {}
    assert results[0] == results[1]


def test_a_droplet_keeps_at_most_its_cap_of_samples(tmp_path):
    droplet = Droplet(id=7, name="worker", status="active", tags=("owner", run_tag("r1")))
    start = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    for second in range(SAMPLES_KEPT + 1):
        note_tags(tmp_path, "r1", droplet, start + timedelta(seconds=second), "owner")
    lines = (samples_dir(tmp_path) / "7.jsonl").read_text().split("\n")
    assert lines[-1] == "" and len(lines) - 1 == SAMPLES_KEPT
    # The later samples are the ones dropped.
    last = start + timedelta(seconds=SAMPLES_KEPT - 1)
    assert json.loads(lines[-2])["at"] == last.isoformat()

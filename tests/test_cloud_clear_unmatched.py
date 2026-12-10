"""bh cloud clear-unmatched: one watch cleared on a completed destroy, then a 404 by ID, then no
owner-tag listing. It never deletes, and any failed check leaves the watch in place."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from cloud_support import Cloud, cloud_settings

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud import clearance
from balatro_horizons.cloud.clearance import ClearRefused, clear_unmatched, clearances_dir
from balatro_horizons.cloud.creation import CLOCK_SKEW_SECONDS
from balatro_horizons.cloud.fake import SimulatedCrash
from balatro_horizons.cloud.launch.identity import ledger_view
from balatro_horizons.cloud.ledger import Ledger, LedgerBusy
from balatro_horizons.cloud.status import status_report
from balatro_horizons.cloud.teardown import LOOKUP_SECONDS


def watched(cloud):
    return [watch.droplet_id for watch in Ledger(cloud.root).unmatched()]


def clearances(cloud):
    directory = clearances_dir(cloud.root)
    return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


def clear(cloud, droplet_id, reason="destroyed by hand after review", **options):
    return clear_unmatched(cloud.ledger, cloud.provider, cloud.settings, droplet_id, reason,
                           clock=cloud.clock, wait_seconds=options.pop("wait_seconds", 0))


def watched_owner_only(cloud):
    """An owner-tagged Droplet with no run tag, which the reconciler then watches."""
    droplet = cloud.provider.seed(cloud.settings.owner_tag)
    cloud.reconcile()
    assert droplet.id in watched(cloud)
    return droplet


def gone_by_hand(cloud, droplet, at=None):
    """Deleted outside the controller: gone, with a completed destroy in the action log."""
    cloud.provider.inventory.pop(droplet.id)
    cloud.provider.log_destroy(droplet.id, at=at)


def assert_refused(cloud, droplet_id, code, reason="destroyed by hand after review"):
    with pytest.raises(ClearRefused, match=f"^{code}$"):
        clear(cloud, droplet_id, reason)
    assert droplet_id in watched(cloud)
    assert clearances(cloud) == []
    assert "UNMATCHED_DROPLET" in cloud.alert_codes()


def test_an_id_that_is_not_watched_is_refused(cloud):
    droplet = watched_owner_only(cloud)
    with pytest.raises(ClearRefused, match="^UNMATCHED_NOT_WATCHED$"):
        clear(cloud, droplet.id + 1)
    assert watched(cloud) == [droplet.id] and clearances(cloud) == []


@pytest.mark.parametrize("reason", ["", "   \n"])
def test_an_empty_reason_is_refused(cloud, reason):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    assert_refused(cloud, droplet.id, "CLEAR_REASON_EMPTY", reason)


def test_no_destroy_evidence_is_refused_even_when_reads_show_it_gone(cloud):
    droplet = watched_owner_only(cloud)
    cloud.provider.inventory.pop(droplet.id)
    assert_refused(cloud, droplet.id, "DESTROY_NOT_FOUND")


def test_a_destroy_that_is_not_completed_is_refused(cloud):
    droplet = watched_owner_only(cloud)
    cloud.provider.inventory.pop(droplet.id)
    cloud.provider.log_destroy(droplet.id, status="in-progress")
    assert_refused(cloud, droplet.id, "DESTROY_NOT_FOUND")


def test_a_destroy_that_started_before_the_watch_is_refused(cloud, monkeypatch):
    droplet = watched_owner_only(cloud)
    found_at = Ledger(cloud.root).unmatched()[0].found_at
    early = found_at - timedelta(seconds=CLOCK_SKEW_SECONDS + 1)
    gone_by_hand(cloud, droplet, at=early)
    # The fake filters by start, as the API does, so it shows nothing that early.
    assert_refused(cloud, droplet.id, "DESTROY_NOT_FOUND")
    # A log that returns older actions anyway still cannot clear the watch.
    listing = cloud.provider.list_destroy_actions
    monkeypatch.setattr(cloud.provider, "list_destroy_actions",
                        lambda since, **options: listing(early, **options))
    assert_refused(cloud, droplet.id, "DESTROY_BEFORE_WATCH")


def test_a_droplet_that_still_reads_present_is_refused(cloud):
    droplet = watched_owner_only(cloud)
    cloud.provider.log_destroy(droplet.id)
    assert_refused(cloud, droplet.id, "DROPLET_STILL_PRESENT")
    assert cloud.provider.deleted() == []


def test_a_droplet_still_listed_by_the_owner_tag_is_refused(cloud, monkeypatch):
    droplet = watched_owner_only(cloud)
    cloud.provider.log_destroy(droplet.id)
    # A by-ID read that runs ahead of the listing.
    get = cloud.provider.get_droplet
    monkeypatch.setattr(cloud.provider, "get_droplet",
                        lambda read_id, **options: None if read_id == droplet.id
                        else get(read_id, **options))
    assert_refused(cloud, droplet.id, "DROPLET_STILL_LISTED")


def test_a_listing_with_a_row_lacking_the_owner_tag_is_refused_though_the_id_is_absent(
    cloud, monkeypatch,
):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    # A row as a token without tag:read, or a Droplet mid-destroy, returns it.
    hidden = replace(droplet, id=droplet.id + 1, tags=())
    listing = cloud.provider.list_droplets
    monkeypatch.setattr(cloud.provider, "list_droplets",
                        lambda tag, **options: [*listing(tag, **options), hidden])
    watch = Ledger(cloud.root).unmatched_dir / f"{droplet.id}.json"
    before = watch.read_bytes()
    try:
        clear(cloud, droplet.id)
        refused = None
    except ClearRefused as error:
        refused = str(error)
    assert refused == "OWNERSHIP_UNVERIFIABLE"
    assert watch.read_bytes() == before and not clearances_dir(cloud.root).exists()
    assert droplet.id in watched(cloud) and "UNMATCHED_DROPLET" in cloud.alert_codes()


def failing_get(*arguments, **options):
    raise RuntimeError("HTTP_503")


@pytest.mark.parametrize("failure,code", [
    ("log", "DESTROY_LOG_FAILED"), ("log_slow", "DESTROY_LOG_TIMED_OUT"),
    ("get", "DROPLET_READ_FAILED"), ("listing", "OWNER_LISTING_FAILED"),
])
def test_a_failed_or_timed_out_read_is_refused(cloud, monkeypatch, failure, code):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    if failure == "log":
        cloud.provider.action_failures = 1
    elif failure == "log_slow":
        cloud.provider.destroy_page_seconds = LOOKUP_SECONDS + 1
    elif failure == "get":
        monkeypatch.setattr(cloud.provider, "get_droplet", failing_get)
    else:
        cloud.provider.list_failures = 1
    assert_refused(cloud, droplet.id, code)


def test_the_checks_run_in_order_and_read_nothing_after_a_refusal(cloud):
    droplet = watched_owner_only(cloud)
    cloud.provider.log_destroy(droplet.id)
    calls = len(cloud.provider.calls)
    assert_refused(cloud, droplet.id, "DROPLET_STILL_PRESENT")
    assert [call[0] for call in cloud.provider.calls[calls:]] == ["destroys", "get"]


def test_an_acknowledged_delete_whose_destroy_outran_the_window_clears_after_it_ends(
    cloud, monkeypatch,
):
    controller = cloud.launched()
    droplet_id = cloud.owned_ids("r1")[0]
    other = watched_owner_only(cloud)
    # The destroy keeps only the owner tag, and outlasts the cleanup window.
    destroy = cloud.provider.destroy

    def destroying(destroyed_id):
        destroy(destroyed_id)
        cloud.provider.inventory[destroyed_id] = replace(
            cloud.provider.inventory[destroyed_id], tags=(cloud.settings.owner_tag,))

    monkeypatch.setattr(cloud.provider, "destroy", destroying)
    cloud.provider.destroy_reads = 10**9
    controller.cancel("r1", now=True)
    assert Ledger(cloud.root).get("r1").state == "cleanup_unverified"
    cloud.reconcile()
    assert sorted(watched(cloud)) == sorted([droplet_id, other.id])
    with pytest.raises(ClearRefused, match="^DROPLET_STILL_PRESENT$"):
        clear(cloud, droplet_id)
    # The destroy ends. The next reconcile settles the run, and the watch stays.
    del cloud.provider.destroying[droplet_id], cloud.provider.inventory[droplet_id]
    cloud.reconcile()
    cloud.assert_torn_down("r1", "cancelled")
    assert droplet_id in watched(cloud)
    assert cloud.controller().launch("r2")["reasons"] == ["UNMATCHED_DROPLET"]
    deletes = list(cloud.provider.deleted())
    cleared = clear(cloud, droplet_id)
    assert cleared["evidence"]["destroy"]["kind"] == "acknowledged_delete"
    assert cleared["evidence"]["destroy"]["run_id"] == "r1"
    assert cleared["still_held_by"] == []
    assert watched(cloud) == [other.id]
    alerts = cloud.active_alerts()
    assert [(a["code"], a["droplet_id"]) for a in alerts] == [("UNMATCHED_DROPLET", other.id)]
    assert cloud.provider.deleted() == deletes


def test_a_droplet_deleted_by_hand_after_its_watch_began_clears_on_the_action_log(cloud):
    droplet = watched_owner_only(cloud)
    found_at = Ledger(cloud.root).unmatched()[0].found_at
    cloud.clock.advance(30)
    gone_by_hand(cloud, droplet)
    deletes = list(cloud.provider.deleted())
    cleared = clear(cloud, droplet.id)
    assert cleared["evidence"]["destroy"]["kind"] == "action_log"
    assert cleared["found_at"] == found_at.isoformat()
    assert cleared["cleared_at"] == cloud.clock().isoformat()
    assert cleared["reason"] == "destroyed by hand after review"
    assert cleared["evidence"]["by_id"]["status"] == 404
    assert cleared["evidence"]["listing"]["listed"] is False
    [name] = clearances(cloud)
    assert json.loads((clearances_dir(cloud.root) / name).read_text()) == {
        key: value for key, value in cleared.items() if key != "still_held_by"}
    assert watched(cloud) == [] and "UNMATCHED_DROPLET" not in cloud.alert_codes()
    assert cloud.provider.deleted() == deletes


def test_a_crash_between_the_record_and_the_removal_holds_and_a_rerun_finishes(cloud,
                                                                                monkeypatch):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    with monkeypatch.context() as patch:
        def crashing(path):
            raise SimulatedCrash("after the clearance record")

        patch.setattr(clearance, "remove_watch", crashing)
        with pytest.raises(SimulatedCrash):
            clear(cloud, droplet.id)
    [name] = clearances(cloud)
    first = (clearances_dir(cloud.root) / name).read_text()
    assert droplet.id in watched(cloud) and "UNMATCHED_DROPLET" in cloud.alert_codes()
    cloud.clock.advance(60)
    cleared = clear(cloud, droplet.id)
    assert clearances(cloud) == [name]
    assert (clearances_dir(cloud.root) / name).read_text() == first
    assert cleared["cleared_at"] == json.loads(first)["cleared_at"]
    assert watched(cloud) == []


def test_a_crash_before_the_root_sync_is_synced_by_the_rerun_before_the_removal(cloud,
                                                                                monkeypatch):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    root = clearances_dir(cloud.root).parent
    sync, remove = clearance.sync_directory, clearance.remove_watch
    events = []

    def recording_sync(path):
        events.append(("sync", path))
        sync(path)

    def recording_remove(path):
        events.append(("remove", path))
        remove(path)

    def crashing_sync(path):
        if path == root:
            raise SimulatedCrash("after the mkdir, before the root sync")
        sync(path)

    with monkeypatch.context() as patch:
        patch.setattr(clearance, "sync_directory", crashing_sync)
        with pytest.raises(SimulatedCrash):
            clear(cloud, droplet.id)
    assert clearances_dir(cloud.root).is_dir() and clearances(cloud) == []
    assert droplet.id in watched(cloud)
    with monkeypatch.context() as patch:
        patch.setattr(clearance, "sync_directory", recording_sync)
        patch.setattr(clearance, "remove_watch", recording_remove)
        clear(cloud, droplet.id)
    assert watched(cloud) == [] and len(clearances(cloud)) == 1
    removal = [kind for kind, _ in events].index("remove")
    assert ("sync", root) in events[:removal]


def test_a_cleared_id_listed_again_without_a_run_tag_is_watched_again(cloud):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    clear(cloud, droplet.id)
    assert watched(cloud) == []
    cloud.provider.inventory[droplet.id] = droplet
    cloud.reconcile()
    assert watched(cloud) == [droplet.id]
    assert cloud.controller().launch("r1")["reasons"] == ["UNMATCHED_DROPLET"]


def test_a_held_ledger_lock_refuses_with_ledger_busy_after_the_wait(cloud):
    droplet = watched_owner_only(cloud)
    gone_by_hand(cloud, droplet)
    calls = len(cloud.provider.calls)
    with cloud.ledger.lock(), pytest.raises(LedgerBusy, match="^LEDGER_BUSY$"):
        clear(cloud, droplet.id, wait_seconds=0.3)
    assert cloud.provider.calls[calls:] == []
    assert watched(cloud) == [droplet.id] and clearances(cloud) == []


def test_a_run_that_released_the_id_is_named_and_keeps_its_own_hold(cloud):
    controller = cloud.launched()
    droplet_id = cloud.owned_ids("r1")[0]
    # Read without both tags before any DELETE of ours: the run releases it to the watch.
    cloud.provider.inventory[droplet_id] = replace(cloud.provider.inventory[droplet_id],
                                                   tags=(cloud.settings.owner_tag,))
    controller.cancel("r1", now=True)
    assert Ledger(cloud.root).get("r1").released == [droplet_id]
    gone_by_hand(cloud, cloud.provider.inventory[droplet_id])
    cleared = clear(cloud, droplet_id)
    assert cleared["still_held_by"] == ["r1"]
    assert cleared["evidence"]["destroy"]["kind"] == "action_log"
    assert watched(cloud) == []
    assert Ledger(cloud.root).get("r1").state == "cleanup_unverified"
    assert "CLEANUP_UNVERIFIED" in cloud.alert_codes()


def test_the_ledger_readers_ignore_the_clearance_and_tag_sample_directories(cloud):
    cloud.launched()
    droplet = watched_owner_only(cloud)
    before = (Ledger(cloud.root).read(), ledger_view(cloud.root))
    gone_by_hand(cloud, droplet)
    clear(cloud, droplet.id)
    samples = cloud.root / "tag-samples"
    samples.mkdir(mode=0o700)
    (samples / f"{droplet.id}.jsonl").write_text('{"owner_tag": true, "run_tag": false}\n')
    records = Ledger(cloud.root).read()
    assert records.runs == before[0].runs and records.unmatched == []
    assert ledger_view(cloud.root) == before[1]
    assert status_report(Ledger(cloud.root), cloud.settings, cloud.clock())["alerts"] == []
    assert cloud.reconcile()["orphan_scan"] == "COMPLETE"


def test_the_command_line_needs_the_provider_flag_and_prints_codes(tmp_path, monkeypatch,
                                                                   capsys):
    cloud = Cloud(tmp_path / "cloud")
    droplet = watched_owner_only(cloud)
    config = tmp_path / "cloud.yaml"
    config.write_text(json.dumps(cloud_settings().model_dump()))
    monkeypatch.setattr(cloud_cli, "client_from_environment", lambda: cloud.provider)
    flags = ["--data-dir", str(tmp_path), "--cloud-config", str(config)]
    command = ["cloud", "clear-unmatched", str(droplet.id), "--reason", "gone"]
    assert main([*command, *flags]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "PROVIDER_CALLS_NOT_ALLOWED"}
    assert main([*command, "--allow-provider-calls", *flags]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "DESTROY_NOT_FOUND"}
    gone_by_hand(cloud, droplet)
    assert main([*command, "--allow-provider-calls", *flags]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert (printed["droplet_id"], printed["still_held_by"]) == (droplet.id, [])
    assert watched(cloud) == []

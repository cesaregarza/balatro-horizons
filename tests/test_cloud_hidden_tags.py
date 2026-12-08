"""A token that can't see tags never makes a sweep look complete or a Droplet look gone.

Without tag:read the provider still filters listings by tag, but shows every Droplet with
no tags. A row the provider matched by our owner tag or run tag, shown without them, can't
be told ours or another's: it is never adopted or deleted, and it is named. A name is not
such a match: a row found by name counts only with both tags, as by-ID reads do. Each read
counts on its own, so one that fails never cancels another's rows.
"""

from balatro_horizons.cli.cloud import reconcile_command
from balatro_horizons.cloud.provider import Droplet
from balatro_horizons.cloud.settings import droplet_name, run_tag

NEVER = 10**9
HOUR = 3600


def test_a_sweep_that_reads_its_droplets_without_tags_is_not_complete(cloud):
    orphan = cloud.provider.seed(cloud.settings.owner_tag, run_tag("lost"))
    cloud.provider.hidden_tags = True
    result = cloud.reconcile()
    assert result["orphan_scan"] == "OWNERSHIP_UNVERIFIABLE"
    assert result["unverifiable"] == [orphan.id]
    assert (result["orphans"], result["unmatched"]) == ([], [])
    assert cloud.provider.deleted() == []
    assert orphan.id in cloud.provider.inventory
    assert cloud.ledger.get("lost") is None
    assert cloud.ledger.inventory().complete is False


def test_an_unverifiable_sweep_exits_nonzero_and_closes_the_launch_gate(cloud, capsys):
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("lost"))
    cloud.provider.hidden_tags = True
    assert reconcile_command(None, cloud.ledger, cloud.settings, cloud.provider) == 1
    assert '"OWNERSHIP_UNVERIFIABLE"' in capsys.readouterr().out
    assert "INVENTORY_UNVERIFIED" in cloud.controller().launch("r2")["reasons"]


def test_a_live_runs_droplet_read_without_tags_is_left_alone(cloud):
    cloud.launched()
    cloud.provider.hidden_tags = True
    result = cloud.reconcile()
    assert result["orphan_scan"] == "OWNERSHIP_UNVERIFIABLE"
    assert result["runs"] == []
    assert cloud.ledger.get("r1").state == "running"
    assert cloud.provider.deleted() == []


def unresolved(cloud):
    """A create that fails with no answer, so the run holds while nothing is found."""
    cloud.provider.fail_create = True
    cloud.provider.fail_create_code = "TRANSPORT_ERROR"
    assert cloud.controller().launch("r1")["outcome"] == "create_unresolved"


def run_tag_rows(cloud):
    return sorted(d.id for d in cloud.provider.inventory.values() if run_tag("r1") in d.tags)


def only_the_runs_own_rows(cloud):
    """Drop the fixture's foreign Droplets that carry this run's tag; hidden, they hold too."""
    for droplet_id in run_tag_rows(cloud):
        del cloud.provider.inventory[droplet_id]


def placed(cloud, *tags):
    """A Droplet with the run's exact name, which the action log never names."""
    droplet = Droplet(id=cloud.provider.allocate(), name=droplet_name("r1"), status="active",
                      tags=tags)
    cloud.provider.inventory[droplet.id] = droplet
    return droplet


def real(cloud):
    return placed(cloud, cloud.settings.owner_tag, run_tag("r1"))


def held(**entry):
    return [{"run_id": "r1", "state": "create_unresolved", "reason": "create_failed"} | entry]


SETTLED = [{"run_id": "r1", "state": "torn_down", "reason": "create_failed"}]


def test_a_run_tag_row_read_without_tags_holds_the_create_and_is_named(cloud):
    unresolved(cloud)
    cloud.provider.seed(cloud.settings.owner_tag, run_tag("r1"))
    cloud.provider.hidden_tags = True
    held = cloud.reconcile()["runs"]
    # Shown without tags, the fixture's foreign rows under this run tag can't be told apart.
    assert held == [{"run_id": "r1", "state": "create_unresolved", "reason": "create_failed",
                     "unverifiable": run_tag_rows(cloud)}]
    assert cloud.provider.deleted() == []


def test_a_held_create_resolves_once_the_token_can_see_tags(cloud):
    unresolved(cloud)
    only_the_runs_own_rows(cloud)
    row = cloud.provider.seed(cloud.settings.owner_tag, run_tag("r1"))
    cloud.provider.hidden_tags = True
    assert cloud.reconcile()["runs"][0]["unverifiable"] == [row.id]
    cloud.provider.hidden_tags = False
    assert cloud.reconcile()["runs"] == [{"run_id": "r1", "state": "torn_down",
                                          "reason": "create_failed"}]
    assert cloud.provider.deleted() == [row.id]


def test_a_hidden_run_tag_row_holds_even_when_the_name_read_fails(cloud):
    unresolved(cloud)
    only_the_runs_own_rows(cloud)
    row = real(cloud)
    cloud.provider.hidden_tags = True
    cloud.provider.name_failures = 1
    assert cloud.reconcile()["runs"] == held(unverifiable=[row.id])
    assert cloud.provider.deleted() == []


def test_the_run_tag_listing_alone_resolves_when_the_name_read_fails(cloud):
    unresolved(cloud)
    row = real(cloud)
    cloud.provider.name_failures = 1
    assert cloud.reconcile()["runs"] == SETTLED
    assert cloud.provider.deleted() == [row.id]
    cloud.assert_torn_down("r1", "create_failed")


def test_the_name_lookup_alone_resolves_when_the_run_tag_read_fails(cloud):
    unresolved(cloud)
    row = real(cloud)
    # The pass's first listing is this run's run-tag read.
    cloud.provider.list_failures = 1
    assert cloud.reconcile()["runs"] == SETTLED
    assert cloud.provider.deleted() == [row.id]
    cloud.assert_torn_down("r1", "create_failed")


def test_an_untagged_droplet_with_the_runs_name_is_never_claimed(cloud):
    unresolved(cloud)
    row = real(cloud)
    stranger = placed(cloud)
    assert cloud.reconcile()["runs"] == SETTLED
    assert cloud.provider.deleted() == [row.id]
    assert stranger.id in cloud.provider.inventory
    assert stranger.id not in cloud.ledger.get("r1").resource_ids()
    cloud.assert_torn_down("r1", "create_failed")


def test_with_tags_hidden_only_the_run_tag_row_of_a_name_collision_is_named(cloud):
    unresolved(cloud)
    only_the_runs_own_rows(cloud)
    row = real(cloud)
    placed(cloud)
    cloud.provider.hidden_tags = True
    assert cloud.reconcile()["runs"] == held(unverifiable=[row.id])
    assert cloud.provider.deleted() == []


def test_a_foreign_untagged_droplet_in_the_action_log_does_not_hold_the_create(cloud):
    cloud.provider.partial_create = True
    cloud.provider.listing_lag = NEVER
    controller = cloud.controller()
    controller.launch("r1")
    foreign = cloud.provider.seed()
    controller.tick()
    cloud.assert_torn_down("r1", "create_failed")
    assert foreign.id in cloud.provider.inventory
    assert foreign.id not in cloud.provider.deleted()


def test_hidden_tags_while_listings_lag_are_caught_by_the_next_sweep_without_a_delete(cloud):
    cloud.provider.partial_create = True
    cloud.provider.listing_lag = NEVER
    cloud.provider.hidden_tags = True
    only_the_runs_own_rows(cloud)
    cloud.controller().launch("r1")
    # Read by ID from the action log, with no tags, it can't be told ours: nothing is found.
    first = cloud.reconcile()
    assert first["runs"] == [{"run_id": "r1", "state": "create_unresolved",
                              "reason": "create_failed"}]
    cloud.provider.hidden = {}
    later = cloud.reconcile()
    assert later["orphan_scan"] == "OWNERSHIP_UNVERIFIABLE"
    assert later["runs"][0]["unverifiable"] == later["unverifiable"]
    assert len(later["unverifiable"]) == 1
    assert cloud.provider.deleted() == []
    assert cloud.ledger.get("r1").state == "create_unresolved"


def test_a_resolved_droplet_read_untagged_after_our_accepted_delete_still_settles(cloud):
    unresolved(cloud)
    row = cloud.provider.seed(cloud.settings.owner_tag, run_tag("r1"))
    # Once its DELETE is accepted, it reads back by ID with no tags twice, then 404.
    cloud.provider.destroy_reads = 2
    assert cloud.reconcile()["runs"] == [{"run_id": "r1", "state": "torn_down",
                                          "reason": "create_failed"}]
    assert cloud.provider.deleted() == [row.id]
    assert cloud.reconcile()["orphan_scan"] == "COMPLETE"

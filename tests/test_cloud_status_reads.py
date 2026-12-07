"""A status report reads each kind of record once, and builds every field from those reads.

A sweep or a launch can write while a report is being built. The write may show in this report or
only in the next, but every field built from one kind of record agrees, and a complete inventory
never comes without the records its sweep wrote. These tests wrap the three per-kind readers and
never call `Ledger.read`, so they pin the behavior and not one way of building it.
"""

from datetime import timedelta

import pytest

from balatro_horizons.cloud.ledger import Ledger, RunRecord
from balatro_horizons.cloud.reconcile import adopt
from balatro_horizons.cloud.settings import run_tag
from balatro_horizons.cloud.status import status_report

READERS = ("runs", "unmatched", "inventory")
ONCE = dict.fromkeys(READERS, 1)


def quiet_ledger(cloud):
    """One torn-down run and a complete inventory: launches are allowed and no alert shows."""
    controller = cloud.launched()
    cloud.clock.advance(1800)
    controller.cancel("r1", now=True)
    cloud.assert_torn_down("r1", "cancelled")


def hold_a_run(cloud):
    now = cloud.clock()
    held = RunRecord(run_id="r2", state="cleanup_unverified", created_at=now, deadline=now,
                     reserved_usd=cloud.settings.worst_case_usd)
    held.move("cleanup_unverified", now)
    cloud.ledger.save(held)


# One blocker of each kind, committed through the test's own ledger, not the one being read.
BLOCKERS = {
    "runs": hold_a_run,
    "unmatched": lambda cloud: cloud.ledger.note_unmatched(4242, cloud.clock()),
    "inventory": lambda cloud: cloud.ledger.save_inventory(False, cloud.clock()),
}


def report_while_writing(cloud, kind, write, now):
    """The report at `now` from a fresh ledger, with `write` committed right after the first
    `kind` read. Also returns how many times each reader was called.
    """
    ledger = Ledger(cloud.root)
    reads = dict.fromkeys(READERS, 0)

    def counting(name):
        read = getattr(ledger, name)

        def counted():
            records = read()
            reads[name] += 1
            if name == kind and reads[name] == 1:
                write()
            return records

        return counted

    for name in READERS:
        setattr(ledger, name, counting(name))
    return status_report(ledger, cloud.settings, now), reads


@pytest.mark.parametrize("kind", READERS)
def test_a_report_is_built_from_one_read_of_each_kind(cloud, kind):
    quiet_ledger(cloud)
    now = cloud.clock()
    expected = status_report(Ledger(cloud.root), cloud.settings, now)
    assert (expected["launches"], expected["alerts"]) == ("ALLOWED", [])
    report, reads = report_while_writing(cloud, kind, lambda: BLOCKERS[kind](cloud), now)
    assert report == expected
    assert reads == ONCE
    # The write did land: the next report shows it, so the match above is not a vacuous one.
    assert status_report(Ledger(cloud.root), cloud.settings, now)["alerts"]


def test_a_complete_inventory_never_comes_without_its_sweeps_records(cloud):
    now = cloud.clock()
    cloud.ledger.save_inventory(False, now)
    orphan = cloud.provider.seed(cloud.settings.owner_tag, run_tag("orphan"))

    def sweep():
        # What a sweep commits, in the order it commits it.
        adopt(cloud.ledger, "orphan", orphan, now, cloud.settings)
        cloud.ledger.save_inventory(True, now)

    report, _ = report_while_writing(cloud, "runs", sweep, now)
    assert Ledger(cloud.root).inventory().complete, "the sweep landed during the read"
    listed = [run["run_id"] for run in report["runs"]]
    assert not report["inventory"]["complete"] or "orphan" in listed


def test_a_report_takes_no_lock_and_creates_nothing(cloud, monkeypatch):
    quiet_ledger(cloud)
    # The launch left its lock file behind, so a lock taken now would not change the listing.
    before = sorted(cloud.root.rglob("*"))

    def refused(*_):
        raise AssertionError("a report must not take the ledger lock")

    monkeypatch.setattr(Ledger, "lock", refused)
    status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    assert sorted(cloud.root.rglob("*")) == before


def test_the_launch_gate_takes_its_time_before_its_own_reads(cloud):
    now = cloud.clock()
    # A run still live after three hours has outgrown its reservation: it costs 0.3, and 0.1
    # more each hour. Its teardown isn't verified yet, so it holds its slot.
    overdue = RunRecord(run_id="r2", state="tearing_down", created_at=now - timedelta(hours=3),
                        deadline=now - timedelta(hours=1),
                        reserved_usd=cloud.settings.worst_case_usd)
    overdue.move("tearing_down", now, "deadline")
    cloud.ledger.save(overdue)
    # The budget leaves a worst case (0.2) and 0.0001 to spare, which is under 4 seconds of that
    # run's cost.
    cloud.settings = cloud.settings.model_copy(update={"infrastructure_budget_usd": 0.5001})
    read_records = cloud.ledger.read

    def slow_read():
        records = read_records()
        cloud.clock.advance(10)
        return records

    # Only the launch gate reads every record here, and each of its reads takes 10 seconds.
    cloud.ledger.read = slow_read
    # r2 is past its deadline and the grace, so RUN_OVERDUE is part of the refusal too.
    assert cloud.controller().launch("r3")["reasons"] == ["RUN_OVERDUE", "CONCURRENCY_LIMIT"]

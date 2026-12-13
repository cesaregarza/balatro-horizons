"""A run still live well past its deadline: status alerts on it, every launch path refuses
while it does, and every teardown path still ends it.

The grace after the deadline is `overdue_after_minutes`. These tests keep to its default of
30 minutes unless they set it.
"""

import fcntl
from datetime import timedelta

import pytest
from cloud_launch_support import run_record
from cloud_support import cloud_settings
from pydantic import ValidationError
from test_cloud_status_blockers import assert_blocked

from balatro_horizons.cloud.gate import launch_refusals
from balatro_horizons.cloud.launch.plan import count_refusals
from balatro_horizons.cloud.ledger import RunRecord
from balatro_horizons.cloud.settings import CloudSettings, LaunchPreset
from balatro_horizons.cloud.status import status_report

GRACE = timedelta(minutes=30)
OVERDUE_STATES = ["provisioning", "running", "tearing_down"]


def recorded(cloud, state, deadline):
    """Run r1 as some process left it in `state`, due at `deadline`; nothing here moves it."""
    record = RunRecord(run_id="r1", state=state, created_at=deadline - timedelta(hours=2),
                       deadline=deadline, reserved_usd=cloud.settings.worst_case_usd,
                       settled_usd=0.0 if state == "torn_down" else None)
    record.move(state, deadline)
    cloud.ledger.save(record)
    return record


def left_behind(cloud, state):
    """Run r1 launched with its Droplet up, then left in `state` by a controller that
    stopped; the clock then moves to one second past its deadline and the grace."""
    if state == "provisioning":
        assert cloud.controller().launch("r1")["outcome"] == "launched"
    else:
        cloud.launched("r1")
    record = cloud.ledger.get("r1")
    if state == "tearing_down":
        record.teardown_reason, record.teardown_started_at = "deadline", cloud.clock()
        record.move("tearing_down", cloud.clock(), "deadline")
        cloud.ledger.save(record)
    cloud.clock.advance((record.deadline + GRACE - cloud.clock()).total_seconds() + 1)
    return record


def test_the_grace_is_a_setting_of_10_to_240_minutes_and_30_unless_set():
    assert "overdue_after_minutes" in CloudSettings.model_fields
    assert cloud_settings().overdue_after_minutes == 30
    for minutes in (9, 241):
        with pytest.raises(ValidationError):
            cloud_settings(overdue_after_minutes=minutes)


@pytest.mark.parametrize("state", OVERDUE_STATES)
def test_a_live_run_alerts_only_once_past_its_deadline_and_the_grace(cloud, state):
    record = recorded(cloud, state, cloud.clock())
    cloud.clock.advance(GRACE.total_seconds())
    assert cloud.alert_codes() == []
    cloud.clock.advance(1)
    alerts = cloud.active_alerts()
    assert [(alert["code"], alert["run_id"]) for alert in alerts] == [("RUN_OVERDUE", "r1")]
    (alert,) = alerts
    assert alert["since"] == (record.deadline + GRACE).isoformat()
    assert "r1" in alert["message"] and "30 minutes" in alert["message"]


@pytest.mark.parametrize(("state", "codes"), [
    ("create_unresolved", ["CREATE_UNRESOLVED"]), ("cleanup_unverified", ["CLEANUP_UNVERIFIED"]),
    ("torn_down", [])])
def test_a_run_with_its_own_alert_or_none_left_live_is_never_overdue(cloud, state, codes):
    recorded(cloud, state, cloud.clock())
    cloud.clock.advance(24 * 3600)
    assert cloud.alert_codes() == codes


@pytest.mark.parametrize(("state", "code"), [
    ("running", "RUN_OVERDUE"), ("create_unresolved", "CREATE_UNRESOLVED"),
    ("cleanup_unverified", "CLEANUP_UNVERIFIED")])
def test_every_run_alert_names_the_droplets_its_record_holds(cloud, state, code):
    record = recorded(cloud, state, cloud.clock())
    record.remember(41)
    record.remember(7)
    cloud.ledger.save(record)
    cloud.clock.advance(GRACE.total_seconds() + 1)
    alerts = cloud.active_alerts()
    assert [(alert["code"], alert.get("droplet_ids")) for alert in alerts] == [(code, [7, 41])]


def test_a_shorter_grace_moves_the_boundary(cloud):
    assert "overdue_after_minutes" in CloudSettings.model_fields
    cloud.settings = cloud_settings(overdue_after_minutes=10)
    recorded(cloud, "running", cloud.clock())
    cloud.clock.advance(600)
    assert cloud.alert_codes() == []
    cloud.clock.advance(1)
    assert cloud.alert_codes() == ["RUN_OVERDUE"]


def test_status_exits_1_and_a_launch_is_refused_with_nothing_created(cloud, capsys):
    # A tearing-down run isn't supervised, so the launch isn't refused as RECOVERED_RUN_LIVE
    # first: it reaches the gate.
    recorded(cloud, "tearing_down", cloud.clock())
    cloud.clock.advance(GRACE.total_seconds() + 1)
    assert_blocked(cloud, capsys, "RUN_OVERDUE", ("run_id", "r1"))


@pytest.mark.parametrize("state", OVERDUE_STATES)
def test_final_admission_refuses_while_a_run_is_overdue(cloud, state):
    recorded(cloud, state, cloud.clock())
    cloud.clock.advance(GRACE.total_seconds() + 1)
    assert "RUN_OVERDUE" in cloud.controller().admission_refusals(1)


def test_status_preview_and_admission_agree_for_one_read_and_one_clock(cloud):
    settings = cloud_settings(max_concurrent_workers=2, launch_presets={
        "baseline": LaunchPreset(agent="heuristic", config="configs/smoke.yaml")})
    cloud.settings = settings
    recorded(cloud, "tearing_down", cloud.clock())
    # At the end of the grace nothing is overdue; one second later all three say so.
    for seconds, expected in ((GRACE.total_seconds(), []), (1, ["RUN_OVERDUE"])):
        cloud.clock.advance(seconds)
        now, records = cloud.clock(), cloud.ledger.read()
        report = status_report(cloud.ledger, settings, now)
        assert report["refusals"] == expected
        assert [alert["code"] for alert in report["alerts"]] == expected
        assert count_refusals(settings, "baseline", 1, records, now, "a" * 32) == expected
        assert launch_refusals(records, settings, now, 1) == expected


def test_the_dashboard_preview_refuses_while_a_run_is_overdue(launch):
    # Due an hour ago, so past the grace on the launch's real-time clock.
    launch.ledger.save(run_record("cli-run", "tearing_down",
                                  launch.clock() - timedelta(hours=2)))
    with launch.browser() as client:
        preview = launch.preview(client)
    assert "RUN_OVERDUE" in preview["refusals"]


@pytest.mark.parametrize("state", OVERDUE_STATES)
def test_reconcile_ends_an_overdue_run_and_its_alert_clears(cloud, state):
    left_behind(cloud, state)
    assert cloud.alert_codes() == ["RUN_OVERDUE"]
    cloud.reconcile()
    cloud.assert_torn_down("r1", "deadline" if state == "tearing_down" else "worker_deadline")
    assert cloud.alert_codes() == []
    assert "RUN_OVERDUE" not in cloud.controller().admission_refusals(1)


def test_a_run_whose_step_holds_its_lock_stays_overdue_until_reconcile_can_end_it(cloud):
    left_behind(cloud, "running")
    path = cloud.root / "locks" / "r1.lock"
    path.parent.mkdir(exist_ok=True)
    with path.open("a") as held:
        # A hung step holds the run's lock, so the reconciler passes over the run.
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cloud.reconcile()
        assert cloud.alert_codes() == ["RUN_OVERDUE"]
        assert cloud.ledger.get("r1").state == "running"
    cloud.reconcile()
    cloud.assert_torn_down("r1", "worker_deadline")
    assert cloud.alert_codes() == []

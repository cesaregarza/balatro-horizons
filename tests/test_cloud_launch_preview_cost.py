"""The dashboard's preview costs the same whatever the worker setting: the selected count is
evaluated once, with the launcher's own checks, and the other counts are offered from one
read of the ledger, with no run IDs built for them. The offer stops where launching stops
being possible: every count that could launch, then the first that can't and why. A refusal
that stops every count offers count 1 alone, carrying it.

Each offered count's refusals are the launcher's own for that count, so the offer never
drifts from what a submission is checked against.
"""

import pytest
from cloud_launch_support import BASELINE, Launch, paid_preset, run_record

from balatro_horizons.api import routes_launch
from balatro_horizons.cloud.gate import remaining_budget_usd
from balatro_horizons.cloud.launch import plan
from balatro_horizons.cloud.launch.plan import count_refusals

REQUEST_ID = "a" * 32
# One worst-case run costs 0.1: an hour at 0.1 an hour.
ONE_RUN = {"max_run_hours": 1, "hourly_price_usd": 0.1}


def offered(preview):
    return [(option["count"], option["refusals"], option["shortfall_usd"])
            for option in preview["counts"]]


def launchers_refusals(reading, preset, request_id, size):
    return reading.common_refusals() + count_refusals(
        reading.settings, preset, size, reading.records, reading.now, request_id)


def launchers_offer(reading, preset, request_id):
    """The offer as the launcher's own checks make it, count by count: every count up to the
    first refused, or to the setting."""
    remaining = remaining_budget_usd(reading.records.runs, reading.settings, reading.now)
    found = []
    for size in range(1, reading.settings.max_concurrent_workers + 1):
        reasons = launchers_refusals(reading, preset, request_id, size)
        short = round(size * reading.settings.worst_case_usd - remaining, 6)
        found.append((size, reasons, short if "INFRASTRUCTURE_BUDGET" in reasons else 0.0))
        if reasons:
            break
    return found


def never_clears(reading, preset, request_id):
    """What stopping at the first refused count rests on: once a count is refused, every
    larger count is too."""
    refused = [bool(launchers_refusals(reading, preset, request_id, size))
               for size in range(1, reading.settings.max_concurrent_workers + 1)]
    return refused == sorted(refused)


@pytest.fixture
def fixed_request_id(monkeypatch):
    monkeypatch.setattr(routes_launch.secrets, "token_hex", lambda size: REQUEST_ID)


def test_a_large_setting_with_one_game_selected_builds_only_that_count_s_ids(
        tmp_path, monkeypatch, capsys):
    # A thousand slots, and the budget for three runs at their worst case.
    launch = Launch(tmp_path, monkeypatch, capsys, max_concurrent_workers=1000,
                    infrastructure_budget_usd=0.35, **ONE_RUN)
    expanded, run_ids = [], plan.run_ids

    def expanding(request_id, count):
        expanded.append(count)
        return run_ids(request_id, count)

    monkeypatch.setattr(plan, "run_ids", expanding)
    with launch.browser() as client:
        preview = launch.preview(client, count=1)
        selected = list(expanded)
        expanded.clear()
        unselected = client.get("/api/cloud/launch/preview", params={"preset": "baseline"})
    # The selected count's IDs only: its terms, and the launcher's own refusals for it.
    assert selected and set(selected) == {1} and sum(selected) <= 2
    assert expanded == [] and unselected.status_code == 200
    assert preview["slots"] == 1000
    assert offered(preview) == [(1, [], 0.0), (2, [], 0.0), (3, [], 0.0),
                                (4, ["INFRASTRUCTURE_BUDGET"], 0.05)]
    assert [option["count"] for option in unselected.json()["counts"]] == [1, 2, 3, 4]
    assert preview["refusals"] == [] and preview["preview_hash"]


def test_the_selected_count_is_checked_once_with_the_launcher_s_own_checks(
        tmp_path, monkeypatch, capsys):
    launch = Launch(tmp_path, monkeypatch, capsys, max_concurrent_workers=6,
                    infrastructure_budget_usd=10.0)
    checked, count_refusals_of = [], routes_launch.count_refusals

    def counting(settings, name, count, *arguments):
        checked.append(count)
        return count_refusals_of(settings, name, count, *arguments)

    monkeypatch.setattr(routes_launch, "count_refusals", counting)
    with launch.browser() as client:
        preview = launch.preview(client, count=5)
    assert checked == [5]
    assert [option["count"] for option in preview["counts"]] == [1, 2, 3, 4, 5, 6]


def saved(launch, *records):
    for record in records:
        launch.ledger.save(record)


@pytest.mark.parametrize("case", ["clear", "live-runs", "tight-budget", "blocker",
                                  "recorded-id", "not-enrolled", "batch-cap"])
def test_each_offered_count_carries_the_launcher_s_refusals_for_it(
        tmp_path, monkeypatch, capsys, fixed_request_id, case):
    budget = 0.25 if case == "tight-budget" else 10.0
    # A batch cap over the finite limit from three games: a refusal of the choice itself.
    presets = BASELINE + paid_preset("400000")
    preset = "luna" if case == "batch-cap" else "baseline"
    launch = Launch(tmp_path, monkeypatch, capsys, presets, max_concurrent_workers=5,
                    infrastructure_budget_usd=budget, **ONE_RUN)
    now = launch.clock()
    if case == "live-runs":
        # Every slot taken: count 1 is refused for capacity as well as for the busy ledger.
        saved(launch, *(run_record(f"other-{index}", "running", now) for index in range(5)))
    elif case == "blocker":
        saved(launch, run_record("other-1", "cleanup_unverified", now))
    elif case == "recorded-id":
        # Recorded under this request's prefix: every count from 3 up would reuse "-3". No
        # count writes "-02", "-0" or "-x".
        saved(launch, *(run_record(f"d{REQUEST_ID[:12]}-{index}", "torn_down", now,
                                   settled=0.0) for index in ("3", "02", "0", "x")))
    elif case == "not-enrolled":
        (launch.launch_dir / "owner" / "owner.json").unlink()
    reading = routes_launch.Reading(launch.dashboard().state.launch)
    preview = reading.preview(preset, 1)
    assert never_clears(reading, preset, REQUEST_ID)
    assert offered(preview) == launchers_offer(reading, preset, REQUEST_ID)
    expected = {
        "clear": [1, 2, 3, 4, 5], "live-runs": [1], "tight-budget": [1, 2, 3],
        "blocker": [1], "recorded-id": [1, 2, 3], "not-enrolled": [1],
        "batch-cap": [1, 2, 3]}[case]
    assert [option["count"] for option in preview["counts"]] == expected
    if case == "live-runs":
        assert "CONCURRENCY_LIMIT" in preview["counts"][0]["refusals"]
    marked = {"recorded-id": "RUN_ID_EXISTS", "batch-cap": "PAID_EXECUTION_NOT_AUTHORIZED"}
    if case in marked:
        assert [(marked[case] in option["refusals"]) for option in preview["counts"]] == [
            False, False, True]

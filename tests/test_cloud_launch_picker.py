"""The picker offers a preset and a count, each count with the controller's own refusals and
the shortfall when the budget is short. Infrastructure reservations and model caps are kept
apart from the preview through to status, and a paid batch's cap is its count times the cap
per game, in whole micro-dollars."""

import os

import pytest
from cloud_launch_support import BASELINE, Launch, allow_paid, paid_preset
from model_support import LUNA

from balatro_horizons.cloud import model_run
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.model_run import KEY_NAME, EpisodeChoice, choice_refusal

PLAN_CHANGED = "CLOUD_LAUNCH_PLAN_CHANGED"


def run_id(request_id, index=1):
    return f"d{request_id[:12]}-{index}"


def test_each_count_shows_its_refusals_and_the_shortfall_of_one_the_budget_cant_cover(
        tmp_path, monkeypatch, capsys):
    # Four slots, and the budget for three runs at their worst case.
    launch = Launch(tmp_path, monkeypatch, capsys, max_concurrent_workers=4, max_run_hours=1,
                    hourly_price_usd=0.1, infrastructure_budget_usd=0.35)
    with launch.browser() as client:
        preview = launch.preview(client, count=4)
        refused = launch.start(client, preview)
    assert preview.get("slots") == 4
    assert [(count["count"], count["refusals"], count["shortfall_usd"])
            for count in preview["counts"]] == [
        (1, [], 0.0), (2, [], 0.0), (3, [], 0.0), (4, ["INFRASTRUCTURE_BUDGET"], 0.05)]
    assert (refused.status_code, refused.json().get("error")) == (409, "INFRASTRUCTURE_BUDGET")
    assert launch.inbox() == []


def test_standalone_stake_is_bound_before_the_passkey(launch):
    with launch.browser() as client:
        assert launch.preview(client)["terms"]["stake"] == "GOLD"
        params = {"preset": "baseline", "count": 1, "stake": "PURPLE"}
        preview = client.get("/api/cloud/launch/preview", params=params).json()
        assert preview["terms"]["stake"] == "PURPLE"
        assert launch.start(client, preview).status_code == 409
        assert launch.start(client, preview, stake="PURPLE").status_code == 202
        launch.started()
        key = preview["request_id"]
        assert launch.view(client, key)["terms"]["stake"] == "PURPLE"
        launch.confirmed(client, key)
        launch.started("--allow-provider-calls")
        assert launch.ledger.get_game(run_id(key)).configuration.stake == "PURPLE"


def test_without_a_preset_nothing_is_counted_or_offered_for_signing(launch):
    with launch.browser() as client:
        response = client.get("/api/cloud/launch/preview")
        unknown = client.get("/api/cloud/launch/preview", params={"preset": "absent"})
        too_many = client.get("/api/cloud/launch/preview",
                              params={"preset": "baseline", "count": 5})
    preview = response.json()
    assert (response.status_code, preview.get("preset"), preview.get("counts"),
            preview.get("terms"), preview.get("preview_hash")) == (200, None, [], None, None)
    assert [preset["name"] for preset in preview["presets"]] == ["baseline"]
    assert (unknown.status_code, unknown.json().get("error")) == (
        400, "CLOUD_LAUNCH_PRESET_UNKNOWN")
    assert (too_many.status_code, too_many.json().get("error")) == (
        400, "CLOUD_LAUNCH_COUNT_INVALID")


def test_a_preview_the_settings_changed_under_is_answered_with_a_fresh_one(launch):
    with launch.browser() as client:
        preview = launch.preview(client)
        launch.write_settings(BASELINE, hourly_price_usd=0.2)
        changed = launch.start(client, preview)
        fresh = changed.json().get("preview") or {}
        accepted = launch.start(client, fresh)
    assert (changed.status_code, changed.json().get("error")) == (409, PLAN_CHANGED)
    assert fresh.get("preview_hash") not in (None, preview["preview_hash"])
    assert fresh["terms"]["infrastructure"]["hourly_price_usd"] == 0.2
    assert accepted.status_code == 202
    assert launch.inbox() == [f"{fresh['request_id']}.prepare.json"]


class StopsAtOnce(Controller):
    """Its supervision tears the batch down as soon as it begins, so no model run starts."""

    def supervise(self):
        self.abandon()


def test_three_paid_games_launch_with_a_batch_cap_of_exactly_three_caps(
        tmp_path, monkeypatch, capsys):
    # A float product of the caps falls short of the batch-cap check by a fraction.
    assert choice_refusal(EpisodeChoice("luna6", LUNA, True, 0.3, 0.3 * 3), "play",
                          3) == "MODEL_RUN_NOT_PAID"
    assert choice_refusal(EpisodeChoice("luna6", LUNA, True, 0.3, 0.9), "play", 3) is None
    allow_paid(monkeypatch)
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE + paid_preset("0.30"),
                    max_concurrent_workers=3, max_run_hours=0.05)
    worst = launch.settings.worst_case_usd
    launch.controller_class = StopsAtOnce
    with launch.browser() as client:
        preview = launch.preview(client, "luna", 3)
        request_id = launch.issued(client, "luna", 3)
        signed = launch.view(client, request_id)["terms"]
        launch.confirmed(client, request_id)
        launch.started("--allow-provider-calls")
    # Infrastructure reservations and model caps, apart, in the preview and the signed plan.
    for terms in (preview["terms"], signed):
        assert {key: terms["infrastructure"][key] for key in ("per_game_usd", "batch_usd")} == {
            "per_game_usd": round(worst, 6), "batch_usd": round(3 * worst, 6)}
        assert {key: terms["model"][key] for key in ("per_game_cap_usd", "batch_cap_usd")} == {
            "per_game_cap_usd": 0.3, "batch_cap_usd": 0.9}
    assert preview["presets"][-1] == {"name": "luna", "agent": "luna6", "paid": True,
                                      "per_game_cap_usd": 0.3}
    record = launch.record(request_id)
    assert [(run["outcome"], run["state"]) for run in record["runs"]] == [
        ("launched", "torn_down")] * 3
    assert len(launch.creates()) == 3
    runs = [launch.ledger.game_of(launch.ledger.get(run_id(request_id, index)))
            for index in (1, 2, 3)]
    assert {(run.model_run.max_episode_cost_usd, run.model_run.max_batch_cost_usd)
            for run in runs} == {(0.3, 0.9)}
    _, (status,) = launch.cloud("status", "--data-dir", str(launch.data),
                                "--cloud-config", str(launch.settings_path))
    assert [(run["reserved_usd"], run["model"]["cap_usd"]) for run in status["runs"]] == [
        (worst, 0.3)] * 3


@pytest.mark.parametrize("cap,per_game,batch", [
    ("0.30", 0.3, 0.9), ("1", 1.0, 3.0), ("0.1", 0.1, 0.3)])
def test_a_cap_per_game_is_read_exactly_as_written(tmp_path, monkeypatch, capsys, cap,
                                                   per_game, batch):
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE + paid_preset(cap),
                    max_concurrent_workers=3)
    with launch.browser() as client:
        model = launch.preview(client, "luna", 3)["terms"]["model"]
    assert (model["per_game_cap_usd"], model["batch_cap_usd"]) == (per_game, batch)


def test_a_cap_finer_than_a_micro_dollar_makes_the_settings_invalid(
        tmp_path, monkeypatch, capsys):
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE)
    with launch.browser() as client:
        preview = launch.preview(client)
        launch.write_settings(BASELINE + paid_preset("0.0000001"))
        answer = client.get("/api/cloud/launch/preview", params={"preset": "baseline"})
    assert (answer.status_code, answer.json()) == (503, {"error": "CLOUD_SETTINGS_INVALID"})
    launch.file_item(f"{preview['request_id']}.prepare.json", {
        "request_id": preview["request_id"], "ledger_id": launch.ledger_id,
        "preset": "baseline", "count": 1, "preview_hash": preview["preview_hash"]})
    launch.started()
    assert launch.record(preview["request_id"])["reasons"] == ["CLOUD_SETTINGS_INVALID"]


def test_a_paid_preset_is_refused_without_the_model_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(KEY_NAME, raising=False)
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE + paid_preset())
    with launch.browser() as client:
        preview = launch.preview(client, "luna")
        assert launch.start(client, preview).status_code == 202
        launch.started()
    record = launch.record(preview["request_id"])
    assert (record["state"], record["reasons"]) == ("refused", ["MODEL_KEY_MISSING"])


def test_a_model_key_removed_after_the_issue_refuses_the_take(tmp_path, monkeypatch, capsys):
    allow_paid(monkeypatch)
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE + paid_preset())
    with launch.browser() as client:
        request_id = launch.issued(client, "luna")
        launch.confirmed(client, request_id)
        monkeypatch.delenv(KEY_NAME)
        launch.started()
    assert launch.record(request_id)["reasons"] == [PLAN_CHANGED, "MODEL_KEY_MISSING"]


@pytest.mark.parametrize("room,state,reasons", [
    (0, "issued", []), (-1, "refused", ["MODEL_SOCKET_PATH_TOO_LONG"])],
    ids=["fits", "one_byte_over"])
def test_a_paid_preset_needs_a_model_socket_path_that_fits(tmp_path, monkeypatch, capsys,
                                                           room, state, reasons):
    allow_paid(monkeypatch)
    launch = Launch(tmp_path, monkeypatch, capsys, BASELINE + paid_preset())
    with launch.browser() as client:
        preview = launch.preview(client, "luna")
        path = model_run.socket_path(launch.ledger_root, run_id(preview["request_id"]))
        monkeypatch.setattr(model_run, "SOCKET_PATH_BYTES", len(os.fsencode(path)) + room)
        assert launch.start(client, preview).status_code == 202
        launch.started()
    record = launch.record(preview["request_id"])
    assert (record["state"], record["reasons"]) == (state, reasons)

"""A launch is bound to one ledger and to the terms the owner signed. Every term is read
again under the controller lock, after anything a command-line controller or a recovery
did, and a launch runs only on what was signed: the same ledger, settings, harness, bundle,
certificate and caps, within the expiry."""

import json
import os
import shutil
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from cloud_launch_support import (
    BASELINE,
    Launch,
    allow_paid,
    paid_preset,
    run_record,
)
from cloud_support import HEAD_FILES, PREFIX, packed, seed_certificate
from model_support import FAKE_KEY, LUNA

from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.harness import harness_path
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.model_run import KEY_NAME

PLAN_CHANGED = "CLOUD_LAUNCH_PLAN_CHANGED"
MOVED = "CLOUD_LEDGER_IDENTITY_MOVED"


def first_run(request_id):
    return f"d{request_id[:12]}-1"


def refused_without_a_run(launch, request_id, reasons, state="refused"):
    """The request ended with `reasons`, and nothing was created or recorded for it."""
    record = launch.record(request_id)
    assert (record["state"], record["reasons"]) == (state, reasons)
    assert record["final_at"] is not None
    assert launch.creates() == [] and launch.ledger.get(first_run(request_id)) is None


def test_two_ledgers_with_equal_records_are_told_apart_by_their_identity(
        launch, tmp_path, monkeypatch, capsys):
    other = Launch(tmp_path / "other", monkeypatch, capsys)
    assert launch.ledger_id != other.ledger_id
    assert launch.ledger.read() == other.ledger.read()
    with launch.browser() as client:
        preview = launch.preview(client)
        assert launch.start(client, preview).status_code == 202
    # The item filed for one ledger lands in the other's inbox.
    name = f"{preview['request_id']}.prepare.json"
    (other.launch_dir / "inbox").mkdir(parents=True)
    os.replace(launch.launch_dir / "inbox" / name, other.launch_dir / "inbox" / name)
    other.started()
    assert other.record(preview["request_id"])["reasons"] == ["CONTROLLER_IDENTITY_MISMATCH"]


def test_a_copied_store_reads_as_moved_and_offers_no_launches(launch, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(launch.data, copy)
    code, (report,) = launch.cloud("status", "--data-dir", str(copy),
                                   "--cloud-config", str(launch.settings_path))
    assert report.get("ledger") == {"id": None, "state": MOVED}
    with launch.browser(copy) as client:
        preview = launch.preview(client)
        assert preview["ledger"] == {"id": None, "state": MOVED}
        assert [count["refusals"] for count in preview["counts"]] == [[MOVED]]
        response = launch.start(client, preview)
        assert (response.status_code, response.json()["error"]) == (409, MOVED)
    launch.write_deployment(data_dir=str(copy))
    assert launch.launcher("--check") == (1, [{"error": "CONTROLLER_IDENTITY_MISMATCH"}])
    # The original still answers to its own ID.
    launch.write_deployment()
    assert launch.launcher("--check") == (0, [{"ledger_id": launch.ledger_id}])


class Placement:
    """statvfs and stat as they report one directory, with its filesystem ID or its device
    number changed when a test sets one: a disk that comes back under another device
    number, or a copy on another filesystem."""

    def __init__(self, monkeypatch, directory):
        self.directory, self.filesystem, self.device = Path(directory), None, None
        real_statvfs, real_stat = os.statvfs, os.stat

        def statvfs(path):
            found = real_statvfs(path)
            if self.filesystem is None or not self.names(path):
                return found
            return os.statvfs_result((*found[:10], self.filesystem))

        def stat(path, *arguments, **options):
            found = real_stat(path, *arguments, **options)
            if self.device is None or not self.names(path):
                return found
            return os.stat_result((found.st_mode, found.st_ino, self.device, found.st_nlink,
                                   found.st_uid, found.st_gid, found.st_size,
                                   int(found.st_atime), int(found.st_mtime),
                                   int(found.st_ctime)))

        monkeypatch.setattr(os, "statvfs", statvfs)
        monkeypatch.setattr(os, "stat", stat)

    def names(self, path):
        return isinstance(path, (str, os.PathLike)) and Path(path) == self.directory


def identity_file(launch):
    """The identity as minted, or nothing when none was minted."""
    path = launch.ledger_root / "identity.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def checked(launch):
    return launch.launcher("--check")


def test_the_filesystem_id_names_the_store_through_a_new_device_number(
        tmp_path, monkeypatch, capsys):
    where = Placement(monkeypatch, tmp_path / "x" / "data" / "cloud")
    where.filesystem = 7
    launch = Launch(tmp_path / "x", monkeypatch, capsys)
    assert identity_file(launch).get("filesystem") == 7
    found = checked(launch)
    # The same disk, back under another device number.
    where.device = os.stat(launch.ledger_root).st_dev + 1
    assert checked(launch) == found == (0, [{"ledger_id": launch.ledger_id}])
    # A copy on another filesystem, at the same inode.
    where.filesystem = 8
    assert checked(launch) == (1, [{"error": "CONTROLLER_IDENTITY_MISMATCH"}])
    assert launch.cloud("status", "--data-dir", str(launch.data), "--cloud-config",
                        str(launch.settings_path))[1][0]["ledger"] == {"id": None,
                                                                       "state": MOVED}


def test_where_a_filesystem_reports_no_id_its_device_number_names_the_store(
        tmp_path, monkeypatch, capsys):
    where = Placement(monkeypatch, tmp_path / "x" / "data" / "cloud")
    where.filesystem = 0
    launch = Launch(tmp_path / "x", monkeypatch, capsys)
    device = os.stat(launch.ledger_root).st_dev
    assert identity_file(launch).get("filesystem") == device
    assert checked(launch)[0] == 0
    where.device = device + 1
    assert checked(launch) == (1, [{"error": "CONTROLLER_IDENTITY_MISMATCH"}])


def edit_settings(**changes):
    return lambda launch: launch.write_settings(BASELINE, **changes)


def move_head(launch):
    launch.git.head = "beef" * 10


def rename_bundle(launch):
    access = json.loads(launch.access_path.read_text())
    access["bundle"]["name"] = "renamed-" + access["bundle"]["name"]
    launch.access_path.write_text(json.dumps(access))


def store_certificate(launch):
    seed_certificate(launch.ledger_root, generation="r0.stored01")


# Each term the plan holds, changed between the issue and the confirmation.
CHANGES = {
    "preset": (BASELINE, "baseline", 1, {},
               lambda launch: launch.write_settings(BASELINE.replace("configs/smoke.yaml", LUNA)),
               [PLAN_CHANGED]),
    "price": (BASELINE, "baseline", 1, {}, edit_settings(hourly_price_usd=0.2), [PLAN_CHANGED]),
    "hours": (BASELINE, "baseline", 1, {}, edit_settings(max_run_hours=0.002), [PLAN_CHANGED]),
    "budget": (BASELINE, "baseline", 1, {}, edit_settings(infrastructure_budget_usd=2.0),
               [PLAN_CHANGED]),
    "slots": (BASELINE, "baseline", 1, {}, edit_settings(max_concurrent_workers=2),
              [PLAN_CHANGED]),
    "count": (BASELINE, "baseline", 2, {"max_concurrent_workers": 2},
              edit_settings(max_concurrent_workers=1), [PLAN_CHANGED, "CONCURRENCY_LIMIT"]),
    "commit": (BASELINE, "baseline", 1, {}, move_head, [PLAN_CHANGED]),
    "bundle": (BASELINE, "baseline", 1, {}, rename_bundle, [PLAN_CHANGED]),
    "certificate": (BASELINE, "baseline", 1, {}, store_certificate, [PLAN_CHANGED]),
    "cap": (BASELINE + paid_preset("0.30"), "luna", 1, {},
            lambda launch: launch.write_settings(BASELINE + paid_preset("0.31")),
            [PLAN_CHANGED]),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_a_term_changed_after_the_issue_refuses_the_take(tmp_path, monkeypatch, capsys,
                                                         change):
    presets, preset, count, settings, edit, reasons = CHANGES[change]
    allow_paid(monkeypatch)
    launch = Launch(tmp_path, monkeypatch, capsys, presets, **settings)
    with launch.browser() as client:
        request_id = launch.issued(client, preset, count)
        launch.confirmed(client, request_id)
        edit(launch)
        launch.started()
        assert launch.view(client, request_id)["code"] == reasons[0]
    refused_without_a_run(launch, request_id, reasons)
    assert launch.clients == []


def test_a_confirmation_that_arrives_expired_is_refused_as_expired(launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        launch.clock.advance(300)
        launch.started()
    refused_without_a_run(launch, request_id, ["CLOUD_LAUNCH_EXPIRED"], state="expired")


def handed_over(monkeypatch, change):
    """A command-line controller makes `change`, then lets go of the controller lock just as
    the launcher takes it, the first time it does from now on."""
    real, pending = Ledger.controller_lock, [change]

    @contextmanager
    def controller_lock(ledger):
        while pending:
            pending.pop()()
        with real(ledger):
            yield

    monkeypatch.setattr(Ledger, "controller_lock", controller_lock)


def take_a_slot(launch):
    launch.ledger.save(run_record("cli-run", "running", launch.clock(),
                                  reserved=launch.settings.worst_case_usd))


def leave_a_run_overdue(launch):
    # A command-line controller stopped mid-teardown, past the run's deadline and the grace.
    launch.ledger.save(run_record("cli-run", "tearing_down", launch.clock() - timedelta(hours=2)))


def remint(launch):
    (launch.ledger_root / "identity.json").unlink()
    assert launch.cloud("mint-identity", "--data-dir", str(launch.data), "--cloud-config",
                        str(launch.settings_path))[0] == 0


HANDOFFS = {
    "certificate": (store_certificate, [PLAN_CHANGED], "refused"),
    "slot": (take_a_slot, [PLAN_CHANGED, "CONCURRENCY_LIMIT"], "refused"),
    "overdue": (leave_a_run_overdue, [PLAN_CHANGED, "RUN_OVERDUE", "CONCURRENCY_LIMIT"],
                "refused"),
    "settings": (edit_settings(infrastructure_budget_usd=2.0), [PLAN_CHANGED], "refused"),
    "identity": (remint, ["CONTROLLER_IDENTITY_MISMATCH"], "refused"),
    "expiry": (lambda launch: launch.clock.advance(300), ["CLOUD_LAUNCH_EXPIRED"], "expired"),
}


@pytest.mark.parametrize("handoff", sorted(HANDOFFS))
def test_what_a_command_line_controller_did_before_the_handoff_is_read_under_the_lock(
        launch, monkeypatch, handoff):
    change, reasons, state = HANDOFFS[handoff]
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        handed_over(monkeypatch, lambda: change(launch))
        launch.started()
    refused_without_a_run(launch, request_id, reasons, state)


def test_a_run_id_recorded_before_the_handoff_is_refused_never_read_as_a_duplicate(
        launch, monkeypatch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        handed_over(monkeypatch, lambda: launch.ledger.save(run_record(
            first_run(request_id), "torn_down", launch.clock(), settled=0.0)))
        launch.started()
    record = launch.record(request_id)
    assert (record["state"], record["reasons"], record["runs"]) == (
        "refused", ["RUN_ID_EXISTS"], [])
    assert launch.creates() == []


def test_expiry_crossed_during_the_rebuild_refuses_the_take(launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        # The rebuild packs the harness, and that pack runs past the expiry.
        launch.git.on_archive = lambda: launch.clock.advance(300)
        launch.started()
    refused_without_a_run(launch, request_id, ["CLOUD_LAUNCH_EXPIRED"], state="expired")


class StoresACertificate(Controller):
    """Its recovery stores the certificate a finished certify run left behind."""

    def recover(self):
        super().recover()
        seed_certificate(self.ledger.root, generation="r0.stored01")


class SettlesTheBudget(Controller):
    """Its recovery settles an earlier run, consuming that run's entire budget."""

    def recover(self):
        super().recover()
        now = self.clock()
        self.ledger.save(run_record("earlier", "torn_down", now,
                                    settled=self.settings.infrastructure_budget_usd))


def test_recovery_settlement_does_not_invalidate_a_signed_launch(launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        launch.controller_class = SettlesTheBudget
        launch.started("--allow-provider-calls")
    assert len(launch.creates()) == 1
    assert launch.ledger.get("earlier").settled_usd == launch.settings.infrastructure_budget_usd


def test_certificate_recovery_changes_are_read_before_the_batch(launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        launch.controller_class = StoresACertificate
        launch.started("--allow-provider-calls")
    refused_without_a_run(launch, request_id, [PLAN_CHANGED])
    assert launch.clients == ["built"]


def moving_head(move):
    """A controller whose HEAD moves by `move` as its batch begins, after the last rebuild
    compared the plan."""

    class HeadMoves(Controller):
        def launch_batch(self, *arguments, **options):
            move()
            return super().launch_batch(*arguments, **options)

    return HeadMoves


def another_tree(launch):
    """The same commit packing other native code: only the fingerprint can tell."""
    launch.git.archive = packed(HEAD_FILES | {
        PREFIX + "game/linux_bridge.py": b"BRIDGE = 'moved'\n"})


@pytest.mark.parametrize("move", [move_head, another_tree], ids=["commit", "tree"])
def test_the_batch_runs_the_signed_harness_or_creates_nothing(launch, move):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        launch.controller_class = moving_head(lambda: move(launch))
        lines = launch.started("--allow-provider-calls")
    assert [line.get("reasons") for line in lines] == [[PLAN_CHANGED]]
    refused_without_a_run(launch, request_id, [PLAN_CHANGED])
    assert not harness_path(launch.ledger_root, first_run(request_id)).exists()


def test_no_answer_holds_a_path_the_settings_file_or_a_key(launch, monkeypatch):
    monkeypatch.setenv(KEY_NAME, FAKE_KEY)
    answers = []
    with launch.browser() as client:
        preview = launch.preview(client)
        answers.append(client.get("/api/cloud/launch/preview"))
        answers.append(launch.start(client, preview, preview_hash="0" * 64))
        answers.append(launch.start(client, preview))
        launch.started()
        request_id = preview["request_id"]
        answers.append(client.get(f"/api/cloud/launch/requests/{request_id}"))
        answers.append(launch.confirm(client, request_id, {"id": "x"}))
        answers.append(launch.confirm(client, request_id, launch.signed(client, request_id)))
        launch.started()
        answers.append(client.get(f"/api/cloud/launch/requests/{request_id}"))
        answers.append(client.get("/api/cloud/launch/requests/" + "0" * 32))
    assert [answer.status_code for answer in answers] == [
        200, 409, 202, 200, 403, 202, 200, 404]
    settings_text = launch.settings_path.read_text()
    for answer in answers:
        for kept in (str(launch.root), settings_text, "configs/", KEY_NAME, FAKE_KEY):
            assert kept not in answer.text

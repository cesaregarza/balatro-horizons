"""A launch survives a lost answer, a crash, a power cut, a stop and a second controller: the
take is one durable write, a request launches at most once, and every item leaves the inbox.
A request refused after its take stays the restart trigger until its runs' cleanup is
verified. With provider calls off the launcher builds no client, and leaves a request whose
runs are still live for an operator to reconcile."""

import json
import os
import signal
import time
from datetime import datetime
from pathlib import Path

import pytest
from cloud_launch_support import Launch, json_values, run_cli, run_record
from cloud_support import snapshot

from balatro_horizons.cloud import durable
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.fake import SimulatedCrash
from balatro_horizons.cloud.launch.records import LaunchFiles
from balatro_horizons.cloud.ledger import exclusive

RECONCILE = "CLOUD_LAUNCH_RECONCILIATION_NEEDED"
BUSY = "CLOUD_LAUNCH_BUSY"


def run_id(request_id, index=1):
    return f"d{request_id[:12]}-{index}"


def prepare_item(launch, preview, **changes):
    """The prepare item the dashboard files for `preview`, written by the test instead."""
    return {"request_id": preview["request_id"], "ledger_id": launch.ledger_id,
            "preset": "baseline", "count": 1, "preview_hash": preview["preview_hash"]} | changes


def recorded_handlers(monkeypatch):
    """Each SIGTERM handler installed, in order; none is installed for real, and the one
    each install replaces reads as the default."""
    installed, real = [], signal.signal

    def install(signum, handler):
        if signum != signal.SIGTERM:
            return real(signum, handler)
        installed.append(handler)
        return signal.SIG_DFL

    monkeypatch.setattr(signal, "signal", install)
    return installed


def test_a_confirmation_resent_while_its_batch_provisions_launches_one_batch_once(
        tmp_path, monkeypatch, capsys):
    # Room for a second create before the first run's deadline.
    launch = Launch(tmp_path, monkeypatch, capsys, max_concurrent_workers=2, max_run_hours=0.05)
    resent = []
    with launch.browser() as client:
        request_id = launch.issued(client, count=2)
        assertion = launch.confirmed(client, request_id)
        create = launch.provider.create_droplet

        def create_droplet(spec, **options):
            if not resent:
                # The answer to the confirmation was lost, and the browser sends it again.
                resent.append(launch.confirm(client, request_id, assertion))
                resent.append(launch.inbox())
            return create(spec, **options)

        launch.provider.create_droplet = create_droplet
        launch.started("--allow-provider-calls")
        launch.started("--allow-provider-calls")
        again = launch.confirm(client, request_id, assertion)
    answer, inbox = resent
    assert (answer.status_code, answer.json().get("state"), inbox) == (200, "taken", [])
    assert (again.status_code, again.json().get("state"), again.json().get("final")) == (
        200, "launched", True)
    record = launch.record(request_id)
    assert [step["state"] for step in record["history"]] == ["issued", "taken", "launched"]
    assert [(run["outcome"], run["state"]) for run in record["runs"]] == [
        ("launched", "torn_down")] * 2
    assert len(launch.creates()) == 2 and launch.clients == ["built"]
    _, (status,) = launch.cloud("status", "--data-dir", str(launch.data),
                                "--cloud-config", str(launch.settings_path))
    batch = run_id(request_id)
    assert [(run["run_id"], run["batch_id"], run["state"]) for run in status["runs"]] == [
        (batch, batch, "torn_down"), (run_id(request_id, 2), batch, "torn_down")]


def test_a_request_id_sent_again_with_other_terms_or_another_signature_is_refused(launch):
    with launch.browser() as client:
        preview = launch.preview(client)
        request_id = preview["request_id"]
        answers = [launch.start(client, preview)]
        # Other terms, while the item waits and once the request is issued.
        answers.append(launch.start(client, preview, count=2))
        launch.started()
        answers.append(launch.start(client, preview, preview_hash="0" * 64))
        answers.append(launch.start(client, preview))
        # A signature is made afresh each time, so the second is another assertion.
        signed, other = launch.signed(client, request_id), launch.signed(client, request_id)
        answers.append(launch.confirm(client, request_id, signed))
        answers.append(launch.confirm(client, request_id, other))
        launch.started()
        answers.append(launch.confirm(client, request_id, other))
        answers.append(launch.confirm(client, request_id, signed))
    assert signed != other
    reused = (409, "CLOUD_LAUNCH_REQUEST_REUSED")
    assert [(answer.status_code, answer.json().get("error")) for answer in answers] == [
        (202, None), reused, reused, (200, None), (202, None), reused, reused, (200, None)]
    assert answers[-1].json().get("state") == "admitted"


def test_an_item_the_dashboard_could_not_file_is_never_left_half_written(launch, monkeypatch):
    replace, sync = os.replace, durable.sync_directory

    def failed_replace(source, destination):
        if Path(destination).parent.name == "inbox":
            raise OSError("no space left on the device")
        return replace(source, destination)

    def failed_sync(directory):
        if Path(directory).name == "inbox":
            raise OSError("the directory's sync failed")
        return sync(directory)

    with launch.browser() as client:
        preview = launch.preview(client)
        name = f"{preview['request_id']}.prepare.json"
        with monkeypatch.context() as patched:
            patched.setattr(os, "replace", failed_replace)
            unfiled = launch.start(client, preview)
        assert (unfiled.status_code, unfiled.json().get("error"), launch.inbox()) == (
            503, "CLOUD_LAUNCH_NOT_FILED", [])
        # In place, but its directory not synced: the item stays, and a retry finds it, but
        # answers that it is filed only once the inbox is synced.
        with monkeypatch.context() as patched:
            patched.setattr(durable, "sync_directory", failed_sync)
            unsynced = [launch.start(client, preview), launch.start(client, preview)]
        assert [(answer.status_code, answer.json().get("error")) for answer in unsynced] == [
            (503, "CLOUD_LAUNCH_NOT_FILED")] * 2
        assert launch.inbox() == [name]
        retried = launch.start(client, preview)
        assert (retried.status_code, retried.json().get("state"), launch.inbox()) == (
            200, "preparing", [name])
        launch.started()
        assert launch.view(client, preview["request_id"])["state"] == "issued"


def test_a_request_the_launcher_answers_while_the_dashboard_reads_is_still_found(
        launch, monkeypatch):
    inbox, listdir, armed = launch.launch_dir / "inbox", os.listdir, []

    def answered_first(path="."):
        # The launcher answers the item just as the dashboard lists the inbox.
        if armed and Path(path) == inbox:
            armed.clear()
            launch.started()
        return listdir(path)

    with launch.browser() as client:
        preview = launch.preview(client)
        assert launch.start(client, preview).status_code == 202
        monkeypatch.setattr(os, "listdir", answered_first)
        armed.append(True)
        answer = client.get(f"/api/cloud/launch/requests/{preview['request_id']}")
    assert (answer.status_code, answer.json().get("state"), armed) == (200, "issued", [])


def test_every_item_leaves_the_inbox_and_what_is_not_one_is_set_aside(launch, tmp_path):
    ids = [f"{index:x}" * 32 for index in range(1, 6)]
    launch.file_item(f"{ids[0]}.prepare.json", "{not json")
    launch.file_item(f"{ids[1]}.prepare.json", prepare_item(
        launch, {"request_id": ids[1], "preview_hash": "0" * 64}, extra=1))
    launch.file_item(f"{ids[2]}.confirm.json", {"request_id": ids[3], "assertion": {}})
    launch.file_item("notes.json", {})
    outside = tmp_path / "elsewhere.json"
    outside.write_text(json.dumps({"request_id": ids[3], "assertion": {}}))
    (launch.launch_dir / "inbox" / f"{ids[3]}.confirm.json").symlink_to(outside)
    launch.started()
    assert sorted(name.rsplit(".", 1)[0] for name in launch.rejected()) == sorted([
        f"{ids[0]}.prepare.json", f"{ids[1]}.prepare.json", f"{ids[2]}.confirm.json",
        "notes.json", f"{ids[3]}.confirm.json"])
    assert [launch.record(request_id) for request_id in ids] == [None] * 5
    assert json.loads(outside.read_text()) == {"request_id": ids[3], "assertion": {}}

    # An answer that can't be written: the item is set aside, and the journal says why.
    records = launch.launch_dir / "records"
    records.write_text("")
    name = f"{ids[4]}.prepare.json"
    launch.file_item(name, prepare_item(launch, {"request_id": ids[4],
                                                 "preview_hash": "0" * 64}))
    launch.started()
    assert {"item": name, "unanswered": "FileExistsError"} in json_values(launch.err)
    assert len(launch.rejected()) == 6
    records.unlink()

    # Once the set-aside items reach their cap of 64, a further one is deleted.
    for index in range(64 - 6):
        (launch.launch_dir / "rejected" / f"earlier-{index}").write_text("")
    launch.file_item("over.json", {})
    launch.started()
    assert len(launch.rejected()) == 64
    assert [line for line in json_values(launch.err) if "deleted" in line] == [
        {"item": "over.json", "deleted": "rejected items at their cap"}]


def test_a_command_line_launch_while_the_batch_runs_finds_the_controller_busy(launch):
    answered = []

    def sleep(seconds):
        if not answered:
            answered.append(run_cli([
                "cloud", "launch", "r9", "--allow-provider-calls",
                "--access-config", str(launch.access_path), "--data-dir", str(launch.data),
                "--cloud-config", str(launch.settings_path)]))
        time.sleep(seconds)

    launch.wiring["sleep"] = sleep
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        lines = launch.started("--allow-provider-calls")
    assert answered == [1] and {"error": "CONTROLLER_BUSY"} in lines
    assert launch.ledger.get("r9") is None
    assert [call[1] for call in launch.creates()] == [f"bh-{run_id(request_id)}"]


def test_while_a_command_line_controller_runs_prepare_and_confirm_are_refused_for_good(
        launch):
    with launch.browser() as client:
        confirmed = launch.issued(client)
        prepared = launch.preview(client)
        launch.confirmed(client, confirmed)
        launch.file_item(f"{prepared['request_id']}.prepare.json",
                         prepare_item(launch, prepared))
        with launch.ledger.controller_lock():
            launch.started()
        launch.started()
        views = [launch.view(client, request_id)
                 for request_id in (confirmed, prepared["request_id"])]
    assert [(view["state"], view["final"], view["code"]) for view in views] == [
        ("refused", True, "CONTROLLER_BUSY")] * 2
    assert launch.clients == []


def test_a_droplet_this_controller_may_not_delete_blocks_every_step(launch):
    with launch.browser() as client:
        confirmed = launch.issued(client)
        signed = launch.signed(client, confirmed)
        prepared = launch.preview(client)
        launch.ledger.note_unmatched(4242, launch.clock())
        preview = launch.preview(client)
        assert [count["refusals"] for count in preview["counts"]] == [["UNMATCHED_DROPLET"]]
        response = launch.start(client, preview)
        assert (response.status_code, response.json().get("error")) == (
            409, "UNMATCHED_DROPLET")
        assert launch.confirm(client, confirmed, signed).status_code == 202
        launch.file_item(f"{prepared['request_id']}.prepare.json",
                         prepare_item(launch, prepared))
        launch.started()
    assert launch.record(prepared["request_id"])["reasons"] == ["UNMATCHED_DROPLET"]
    assert launch.record(confirmed)["reasons"] == ["CLOUD_LAUNCH_PLAN_CHANGED",
                                                   "UNMATCHED_DROPLET"]


def test_a_run_id_already_recorded_is_refused_at_the_start(launch):
    with launch.browser() as client:
        preview = launch.preview(client)
        launch.ledger.save(run_record(run_id(preview["request_id"]), "torn_down",
                                      launch.clock(), settled=0.0))
        response = launch.start(client, preview)
    assert (response.status_code, response.json().get("error")) == (409, "RUN_ID_EXISTS")
    assert launch.inbox() == []


class Dies(Controller):
    """The launcher's process dies as its batch's supervision begins."""

    def supervise(self):
        raise SimulatedCrash("supervise")


def in_flight(launch, client):
    """A request taken and launched, its run left provisioning by a launcher that died."""
    request_id = launch.issued(client)
    launch.confirmed(client, request_id)
    launch.controller_class = Dies
    with pytest.raises(SimulatedCrash):
        launch.launcher("--allow-provider-calls")
    launch.controller_class = Controller
    assert launch.record(request_id)["state"] == "launched"
    assert launch.ledger.get(run_id(request_id)).state == "provisioning"
    return request_id


def test_with_provider_calls_off_live_runs_are_left_for_an_operator_and_nothing_else_moves(
        launch, monkeypatch):
    with launch.browser() as client:
        waiting = launch.issued(client)
        signed = launch.signed(client, waiting)
        prepared = launch.preview(client)
        taken = in_flight(launch, client)
    launch.file_item(f"{waiting}.confirm.json", {"request_id": waiting, "assertion": signed})
    launch.file_item(f"{prepared['request_id']}.prepare.json", prepare_item(launch, prepared))
    before, ledger = launch.record(taken), launch.ledger_files()
    installed = recorded_handlers(monkeypatch)
    launch.started()
    after = launch.record(taken)
    assert before.pop("reconciliation_needed_at", None) is None
    assert after.pop("reconciliation_needed_at") is not None
    assert after == before
    assert launch.ledger_files() == ledger
    assert {"request_id": taken, "note": RECONCILE} in json_values(launch.err)
    record = launch.record(waiting)
    assert (record["state"], [note["code"] for note in record["notes"]]) == ("issued",
                                                                           [RECONCILE])
    record = launch.record(prepared["request_id"])
    assert (record["state"], record["reasons"]) == ("refused", [RECONCILE])

    everything = snapshot(launch.ledger_root)
    launch.started()
    assert snapshot(launch.ledger_root) == everything
    assert installed == [] and launch.clients == ["built"]

    # With provider calls on, the next start recovers the run and ends the request.
    launch.started("--allow-provider-calls")
    record, run = launch.record(taken), launch.ledger.get(run_id(taken))
    assert (run.state, run.teardown_reason) == ("torn_down", "restart_while_provisioning")
    assert datetime.fromisoformat(record["final_at"]) >= run.verified_at
    assert [(outcome["outcome"], outcome["state"]) for outcome in record["runs"]] == [
        ("launched", "torn_down")]


def test_a_request_whose_run_another_controller_holds_stays_open_until_the_run_ends(launch):
    with launch.browser() as client:
        request_id = in_flight(launch, client)
    before = launch.record(request_id)
    with launch.ledger.controller_lock():
        assert launch.launcher("--allow-provider-calls")[0] == 1
        assert launch.record(request_id) == before and launch.clients == ["built"]
        # The command-line controller holding the lock recovers the run itself.
        Controller(launch.ledger, launch.provider, launch.settings, **launch.wiring).recover()
    assert launch.ledger.get(run_id(request_id)).state == "torn_down"
    # Read from the ledger alone: with provider calls off, the request ends too.
    launch.started()
    record = launch.record(request_id)
    assert (record["state"], record["final_at"] is not None) == ("launched", True)
    assert launch.clients == ["built"]


class DiesInRecovery(Controller):
    """The launcher's process dies just after its take, before any run is recorded."""

    def recover(self):
        raise SimulatedCrash("recover")


class DiesWithTheCreate(Controller):
    """The launcher's process dies as the provider accepts a create, before the run's outcome
    reaches the request's record; a dead process tears nothing down."""

    def abandon(self):
        return None


@pytest.mark.parametrize("crash", ["before_a_run", "after_a_create"])
def test_a_start_after_a_crash_finds_the_taken_request_and_never_launches_it_again(launch,
                                                                                   crash):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
    if crash == "before_a_run":
        launch.controller_class = DiesInRecovery
    else:
        launch.controller_class, launch.provider.crash_at = DiesWithTheCreate, {"after_create"}
    with pytest.raises(SimulatedCrash):
        launch.launcher("--allow-provider-calls")
    launch.controller_class, calls = Controller, list(launch.provider.calls)
    # The run's own record, not the request's, says what was created.
    launch.started("--allow-provider-calls")
    record = launch.record(request_id)
    assert (record["state"], record["final_at"] is not None) == ("interrupted", True)
    if crash == "before_a_run":
        assert (record["runs"], launch.provider.calls, launch.clients) == ([], calls, ["built"])
    else:
        run = launch.ledger.get(run_id(request_id))
        assert (run.state, run.teardown_reason) == ("torn_down", "restart_while_provisioning")
        assert [(outcome["run_id"], outcome["outcome"], outcome["state"])
                for outcome in record["runs"]] == [(run_id(request_id), "recovered",
                                                    "torn_down")]
        assert len(launch.creates()) == 1


def refused_while_cleanup_pends(launch):
    """A one-game batch whose create fails as a timeout after acceptance would, its Droplet
    then missing from every listing: no read shows it was made, or that it wasn't, so the
    run is held unresolved. The request's ID, and the start's exit status."""
    launch.provider.partial_create, launch.provider.listing_lag = True, 1000
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
    return request_id, launch.launcher("--allow-provider-calls")[0]


def batches_launched(monkeypatch):
    """The run IDs of each batch any controller launches from here on."""
    launched, real = [], Controller.launch_batch

    def launch_batch(self, run_ids, *arguments, **options):
        launched.append(run_ids)
        return real(self, run_ids, *arguments, **options)

    monkeypatch.setattr(Controller, "launch_batch", launch_batch)
    return launched


def test_the_launcher_only_ever_launches_play_batches_with_no_seed_file(
        tmp_path, monkeypatch, capsys):
    """The dashboard files requests and only this launcher starts runs, always as play; a
    check run, which needs a seed file the operator's command line alone names, can't start
    here."""
    launch = Launch(tmp_path, monkeypatch, capsys)
    seen, real = [], Controller.launch_batch

    def launch_batch(self, run_ids, kind="play", choice=None, **options):
        seen.append((kind, choice.seed_file))
        return real(self, run_ids, kind, choice, **options)

    monkeypatch.setattr(Controller, "launch_batch", launch_batch)
    with launch.browser() as client:
        launch.confirmed(client, launch.issued(client))
    launch.started("--allow-provider-calls")
    assert seen == [("play", None)]


def test_a_batch_refused_while_its_create_is_unresolved_stays_the_restart_trigger(launch):
    request_id, code = refused_while_cleanup_pends(launch)
    record = LaunchFiles(launch.ledger_root).get(request_id)
    assert (code, record.state, record.reasons, record.final_at) == (
        1, "refused", ["CREATE_UNRESOLVED"], None)
    assert record.unfinished
    assert [step.state for step in record.history] == ["issued", "taken", "refused"]
    assert launch.ledger.get(run_id(request_id)).state == "create_unresolved"


def test_with_provider_calls_off_a_refusal_pending_cleanup_is_left_for_an_operator(launch):
    request_id, _ = refused_while_cleanup_pends(launch)
    calls, files = list(launch.provider.calls), LaunchFiles(launch.ledger_root)
    launch.started()
    noted = files.get(request_id).reconciliation_needed_at
    launch.started()
    record = files.get(request_id)
    assert noted is not None and record.reconciliation_needed_at == noted
    assert record.unfinished
    assert (launch.clients, launch.provider.calls) == (["built"], calls)


def test_a_restart_that_still_cannot_find_the_droplet_leaves_the_refusal_open(launch,
                                                                              monkeypatch):
    request_id, _ = refused_while_cleanup_pends(launch)
    launched = batches_launched(monkeypatch)
    launch.started("--allow-provider-calls", code=1)
    assert LaunchFiles(launch.ledger_root).get(request_id).unfinished
    assert launch.ledger.get(run_id(request_id)).state == "create_unresolved"
    assert (launched, len(launch.creates())) == ([], 1)


def test_a_restart_that_finds_the_droplet_tears_it_down_and_ends_the_refusal(launch,
                                                                             monkeypatch):
    request_id, _ = refused_while_cleanup_pends(launch)
    launched = batches_launched(monkeypatch)
    launch.provider.hidden.clear()
    launch.started("--allow-provider-calls")
    record, run = launch.record(request_id), launch.ledger.get(run_id(request_id))
    assert (run.state, run.teardown_reason) == ("torn_down", "create_failed")
    assert (record["state"], record["reasons"]) == ("refused", ["CREATE_UNRESOLVED"])
    assert datetime.fromisoformat(record["final_at"]) >= run.verified_at
    assert [step["state"] for step in record["history"]] == ["issued", "taken", "refused"]
    assert [(outcome["outcome"], outcome["state"]) for outcome in record["runs"]] == [
        ("create_unresolved", "torn_down")]
    assert (launched, len(launch.creates())) == ([], 1)


def test_while_cleanup_pends_the_dashboard_shows_the_request_open_and_refuses_new_starts(
        launch):
    request_id, _ = refused_while_cleanup_pends(launch)

    def shown():
        """The request as the dashboard shows it, and its answer to a new start."""
        with launch.browser() as client:
            view = launch.view(client, request_id)
            response = launch.start(client, launch.preview(client))
        return (view["state"], view["code"], view["final"], response.status_code,
                response.json().get("error"))

    assert shown() == ("refused", "CREATE_UNRESOLVED", False, 409, BUSY)
    # A command-line controller finds the Droplet and deletes it. Until the launcher's next
    # start reads that, the request alone, with no run live, still blocks new starts.
    launch.provider.hidden.clear()
    with launch.ledger.controller_lock():
        Controller(launch.ledger, launch.provider, launch.settings, **launch.wiring).recover()
    assert launch.ledger.get(run_id(request_id)).state == "torn_down"
    assert shown() == ("refused", "CREATE_UNRESOLVED", False, 409, BUSY)


def test_a_reconciliation_is_shown_as_needed_only_until_the_request_is_final(launch):
    request_id, _ = refused_while_cleanup_pends(launch)

    def shown():
        """Whether the dashboard shows the request final, a reconciliation needed, and the
        cleanup of the create it held as unresolved verified."""
        with launch.browser() as client:
            view = launch.view(client, request_id)
        return (view.get("final"), view.get("reconciliation_needed"),
                view.get("create_cleanup_verified"))

    launch.started()
    noted = launch.record(request_id)["reconciliation_needed_at"]
    assert noted is not None and shown() == (False, True, False)
    launch.provider.hidden.clear()
    launch.started("--allow-provider-calls")
    assert launch.ledger.get(run_id(request_id)).state == "torn_down"
    assert shown() == (True, False, True)
    # The note stays on the record, as it was written.
    assert launch.record(request_id)["reconciliation_needed_at"] == noted


def test_a_request_refused_over_another_runs_unknown_create_claims_no_cleanup(launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
    # Before the launcher takes the request, a command-line launch's create fails as a
    # timeout after acceptance would, its Droplet then missing from every listing.
    launch.provider.partial_create, launch.provider.listing_lag = True, 1000
    launch.cloud("launch", "cli-run", "--allow-provider-calls", "--access-config",
                 str(launch.access_path), "--data-dir", str(launch.data), "--cloud-config",
                 str(launch.settings_path))
    assert launch.ledger.get("cli-run").state == "create_unresolved"
    launch.started("--allow-provider-calls")
    with launch.browser() as client:
        view = launch.view(client, request_id)
    assert (view.get("state"), view.get("final"), view.get("runs"), view.get("reasons")) == (
        "refused", True, [], ["CLOUD_LAUNCH_PLAN_CHANGED", "CREATE_UNRESOLVED",
                              "CONCURRENCY_LIMIT"])
    assert (view.get("reconciliation_needed"), view.get("create_cleanup_verified")) == (
        False, False)
    assert launch.ledger.get("cli-run").state == "create_unresolved"


def test_a_request_made_final_without_seeing_its_create_torn_down_claims_no_cleanup(launch):
    request_id, _ = refused_while_cleanup_pends(launch)
    # The ledger loses the run's record, as a restore from an older copy would. finish() then
    # reads the run as never recorded and makes the request final, its row still unresolved.
    (launch.ledger.runs_dir / f"{run_id(request_id)}.json").unlink()
    launch.started()
    with launch.browser() as client:
        view = launch.view(client, request_id)
    assert [(run["outcome"], run["state"]) for run in view.get("runs", [])] == [
        ("create_unresolved", "create_unresolved")]
    assert (view.get("final"), view.get("create_cleanup_verified")) == (True, False)


class TakeWrite:
    """The take's one write, ended one way: refused before its rename ("unwritten"), the
    process dying just after it ("crashed"), the same with the power then cut so the rename
    never reached the disk ("lost"), or the rename made and its directory's sync failed
    ("unsynced")."""

    def __init__(self, launch, patched, how):
        self.records, self.how, self.renamed = launch.launch_dir / "records", how, False
        self.replace, self.sync = os.replace, durable.sync_directory
        patched.setattr(os, "replace", self.replacing)
        patched.setattr(durable, "sync_directory", self.syncing)

    def replacing(self, source, destination):
        if (Path(destination).parent != self.records
                or b'"state":"taken"' not in Path(source).read_bytes()):
            return self.replace(source, destination)
        if self.how == "unwritten":
            raise OSError("no space left on the device")
        self.replace(source, destination)
        self.renamed = True
        if self.how in ("crashed", "lost"):
            raise SimulatedCrash("after the take's rename")
        return None

    def syncing(self, directory):
        if self.how == "unsynced" and self.renamed and Path(directory) == self.records:
            self.renamed = False
            raise OSError("the directory's sync failed")
        return self.sync(directory)


@pytest.mark.parametrize("late", [False, True], ids=["in_time", "late"])
@pytest.mark.parametrize("how,first_exit,in_time,late_state", [
    ("unwritten", 1, "issued", "expired"),
    ("crashed", None, "interrupted", "interrupted"),
    ("lost", None, "admitted", "expired"),
    ("unsynced", 1, "interrupted", "interrupted"),
])
def test_a_take_not_made_durable_launches_nothing(launch, monkeypatch, how, first_exit,
                                                  in_time, late_state, late):
    """The first start has provider calls on, so a halt shows in its exit status, and still
    no client is built. The restart, before or after the expiry, has them off: a request
    taken again reads as admitted, with no batch."""
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        path = launch.launch_dir / "records" / f"{request_id}.json"
        issued = path.read_bytes()
        with monkeypatch.context() as patched:
            TakeWrite(launch, patched, how)
            if first_exit is None:
                with pytest.raises(SimulatedCrash):
                    launch.launcher("--allow-provider-calls")
            else:
                assert launch.launcher("--allow-provider-calls")[0] == first_exit
        if how == "lost":
            path.write_bytes(issued)
        if late:
            launch.clock.advance(300)
        launch.started()
        state = launch.view(client, request_id)["state"]
    assert state == (late_state if late else in_time)
    assert launch.clients == [] and launch.creates() == []


def test_a_stop_during_the_batch_tears_its_runs_down_and_ends_the_request(launch,
                                                                          monkeypatch):
    installed, stopped, later = recorded_handlers(monkeypatch), [], []

    class Stops(Controller):
        def abandon(self):
            # Another SIGTERM, while the shared stop runs.
            later.append(installed[0](signal.SIGTERM, None))
            return super().abandon()

    def sleep(seconds):
        if not stopped:
            stopped.append(True)
            installed[0](signal.SIGTERM, None)
        time.sleep(seconds)

    launch.controller_class, launch.wiring["sleep"] = Stops, sleep
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        launch.started("--allow-provider-calls")
    run = launch.ledger.get(run_id(request_id))
    assert (run.state, run.teardown_reason) == ("torn_down", "controller_error")
    record = launch.record(request_id)
    assert (record["state"], record["final_at"] is not None) == ("launched", True)
    assert later and set(later) == {None}
    assert installed[1:] == [signal.SIG_DFL]


def test_a_stop_outside_a_batch_leaves_the_item_for_the_next_start(launch, monkeypatch):
    installed, stops = recorded_handlers(monkeypatch), [True]

    def stop_once():
        if stops:
            stops.pop()
            installed[0](signal.SIGTERM, None)

    with launch.browser() as client:
        preview = launch.preview(client)
        assert launch.start(client, preview).status_code == 202
        launch.git.on_archive = stop_once
        assert launch.launcher("--allow-provider-calls")[0] == 1
        assert launch.inbox() == [f"{preview['request_id']}.prepare.json"]
        assert {"stopped": "outside a batch"} in json_values(launch.err)
        launch.started("--allow-provider-calls")
        assert launch.view(client, preview["request_id"])["state"] == "issued"
    assert launch.clients == []


def test_a_second_launcher_leaves_the_items_to_the_first(launch):
    with launch.browser() as client:
        preview = launch.preview(client)
        assert launch.start(client, preview).status_code == 202
    with exclusive(launch.launch_dir / "launcher.lock", 0.0, "HELD"):
        assert launch.launcher() == (0, [{"error": "LAUNCHER_BUSY"}])
    assert launch.inbox() == [f"{preview['request_id']}.prepare.json"]
    launch.started()


def test_one_start_takes_one_request_and_refuses_each_other_confirmed_one_for_good(launch):
    with launch.browser() as client:
        confirmed = [launch.issued(client), launch.issued(client)]
        wrong = launch.issued(client)
        signed = {request_id: launch.signed(client, request_id) for request_id in confirmed}
        for request_id in confirmed:
            launch.file_item(f"{request_id}.confirm.json",
                             {"request_id": request_id, "assertion": signed[request_id]})
        # Another request's signature: only noted, as it confirms nothing.
        launch.file_item(f"{wrong}.confirm.json",
                         {"request_id": wrong, "assertion": signed[confirmed[0]]})
        launch.started()
    taken, other = sorted(confirmed)
    assert launch.record(taken)["state"] == "admitted"
    record = launch.record(other)
    assert (record["state"], record["reasons"], record["final_at"] is not None) == (
        "refused", [BUSY], True)
    record = launch.record(wrong)
    assert (record["state"], [(note["code"], note["check"]) for note in record["notes"]]) == (
        "issued", [("OWNER_CONFIRMATION_INVALID", "challenge")])


def test_a_launcher_that_cant_read_its_settings_or_its_ledger_answers_every_item(launch):
    """A prepare is refused with the code, and a confirmation only noted with it, so its
    request stays issued for a start that can read both."""
    with launch.browser() as client:
        confirmed = launch.issued(client)
        signed = launch.signed(client, confirmed)
        prepared = [launch.preview(client), launch.preview(client)]
    settings = launch.settings_path.read_text()

    def reminted():
        (launch.ledger_root / "identity.json").unlink()
        launch.cloud("mint-identity", "--data-dir", str(launch.data), "--cloud-config",
                     str(launch.settings_path))

    for preview, damage, code in [
            (prepared[0], launch.settings_path.unlink, "CLOUD_SETTINGS_INVALID"),
            (prepared[1], reminted, "CONTROLLER_IDENTITY_MISMATCH")]:
        launch.file_item(f"{confirmed}.confirm.json",
                         {"request_id": confirmed, "assertion": signed})
        launch.file_item(f"{preview['request_id']}.prepare.json", prepare_item(launch, preview))
        damage()
        launch.started()
        launch.settings_path.write_text(settings)
        assert launch.record(confirmed)["notes"][-1]["code"] == code
        assert launch.record(preview["request_id"])["reasons"] == [code]
    assert launch.record(confirmed)["state"] == "issued"
    assert launch.creates() == [] and launch.clients == []

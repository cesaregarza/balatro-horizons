"""bh cloud: the provider opt-in flag, the controller lock and an offline launch."""

import functools
import hashlib
import json
import shutil
from pathlib import Path

import pytest
from cloud_support import (
    BUNDLE_BYTES,
    BUNDLE_NAME,
    EPISODE_ARCHIVE,
    EPISODE_ID,
    FINGERPRINT,
    FIREWALL_ID,
    Cloud,
    FakeGit,
    FakeTransport,
    OneAtATime,
    admit_preflight,
    cloud_settings,
    launch_lines,
    seed_certificate,
    worker_status,
)
from model_support import FAKE_KEY, LUNA

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud import homecoming as homecoming_module
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.fake import FakeProvider, SimulatedCrash
from balatro_horizons.cloud.harness import Checkout, harness_path
from balatro_horizons.cloud.ledger import LIVE_STATES, Ledger, LedgerBusy, RunRecord
from balatro_horizons.cloud.settings import load_settings, utc_now
from balatro_horizons.cloud.status import status_report
from balatro_horizons.storage.journal import Store


@pytest.fixture
def paths(tmp_path, monkeypatch):
    config = tmp_path / "cloud.yaml"
    # Real time: the deadline (3.6 s) bounds the launch test if a trigger is broken.
    settings = cloud_settings(
        heartbeat_grace_seconds=1, poll_seconds=0.05, max_run_hours=0.001,
        cleanup_verify_seconds=2, retry_base_seconds=0.1, retry_max_seconds=0.5,
    )
    config.write_text(json.dumps(settings.model_dump()))
    provider = FakeProvider()
    admit_preflight(provider, settings)
    monkeypatch.setattr(cloud_cli, "client_from_environment", lambda: provider)
    flags = ["--data-dir", str(tmp_path), "--cloud-config", str(config)]
    return flags, Ledger(tmp_path / "cloud"), provider


@pytest.fixture
def access_flags(tmp_path, monkeypatch):
    """An access file for launch, with SSH, ssh-keygen and git scripted, and a certificate
    stored for the bundle: nothing connects."""
    operator = tmp_path / "operator"
    operator.mkdir()
    (operator / "access_key").write_text("stand-in for the access key; never used\n")
    (operator / BUNDLE_NAME).write_bytes(BUNDLE_BYTES)
    access = tmp_path / "cloud-access.yaml"
    access.write_text(json.dumps({
        "ssh_key_path": str(operator / "access_key"), "ssh_key_fingerprint": FINGERPRINT,
        "firewall_id": FIREWALL_ID,
        "bundle": {"path": str(operator / BUNDLE_NAME), "name": BUNDLE_NAME,
                   "bytes": len(BUNDLE_BYTES), "sha256": hashlib.sha256(BUNDLE_BYTES).hexdigest()},
    }))
    transport = FakeTransport()
    # The worker reports the episode running, then finished with its store packed.
    transport.statuses = [worker_status(beats=1),
                          worker_status("finished", beats=2, evidence=EPISODE_ARCHIVE)]
    monkeypatch.setattr(cloud_cli, "OpenSsh", lambda: transport, raising=False)
    checkout = Checkout(tmp_path / "checkout", run=FakeGit())
    monkeypatch.setattr(cloud_cli, "Controller", functools.partial(Controller,
                                                                   checkout=checkout))
    seed_certificate(tmp_path / "cloud")
    return ["--access-config", str(access)]


def run_cli(arguments):
    """The command's exit status; arguments the parser refuses exit with its status."""
    try:
        return main(["cloud", *arguments])
    except SystemExit as stop:
        return stop.code


@pytest.mark.parametrize("command", [["launch", "r1"], ["reconcile"], ["stage"]])
def test_provider_commands_require_the_explicit_flag(paths, monkeypatch, capsys, command):
    flags, ledger, _ = paths

    def forbidden():
        raise AssertionError("no client may be built without the flag")

    monkeypatch.setattr(cloud_cli, "client_from_environment", forbidden)
    assert main(["cloud", *command, *flags]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "PROVIDER_CALLS_NOT_ALLOWED"}
    assert ledger.runs() == []


def minted(flags, capsys):
    """The ledger's identity, minted through the command line: its ledger ID."""
    capsys.readouterr()
    assert main(["cloud", "mint-identity", *flags]) == 0
    return json.loads(capsys.readouterr().out)["ledger_id"]


def contents(root):
    """Every path under `root`, with each file's bytes."""
    return {path: path.read_bytes() if path.is_file() else None for path in root.rglob("*")}


@pytest.mark.parametrize("identity", ["missing", "another", "copied", "controller"])
def test_reconcile_given_a_ledger_id_refuses_any_other_ledger_before_touching_anything(
        paths, tmp_path, monkeypatch, capsys, identity):
    flags, _, _ = paths
    ledger_id = "0" * 32
    if identity != "missing":
        own = minted(flags, capsys)
        if identity == "copied":
            # A copy of the data directory, identity file and all, is another ledger.
            shutil.copytree(tmp_path / "cloud", tmp_path / "copy" / "cloud")
            flags, ledger_id = ["--data-dir", str(tmp_path / "copy"), *flags[2:]], own
        if identity == "controller":
            # The ledger named, but the settings of a controller it wasn't minted for: their
            # owner tag would list that controller's Droplets, which this ledger can't match.
            configure(flags, controller_id="other-ctl")
            ledger_id = own

    def forbidden():
        raise AssertionError("no client may be built for another ledger")

    monkeypatch.setattr(cloud_cli, "client_from_environment", forbidden)
    before = contents(tmp_path)
    code = run_cli(["reconcile", "--ledger-id", ledger_id, "--allow-provider-calls", *flags])
    out = capsys.readouterr().out
    assert (code, out and json.loads(out)) == (2, {"error": "CONTROLLER_IDENTITY_MISMATCH"})
    # No lock file, no directory and no file changed: the refusal wrote nothing.
    assert contents(tmp_path) == before


def test_reconcile_given_its_own_ledger_id_runs_as_before(paths, capsys):
    flags, _, _ = paths
    ledger_id = minted(flags, capsys)
    assert run_cli(["reconcile", "--ledger-id", ledger_id, "--allow-provider-calls", *flags]) == 0
    assert json.loads(capsys.readouterr().out)["orphan_scan"] == "COMPLETE"


def test_missing_token_is_reported_without_a_launch(paths, monkeypatch, capsys):
    flags, ledger, _ = paths
    monkeypatch.undo()
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)
    assert main(["cloud", "launch", "r1", "--allow-provider-calls", *flags]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "DIGITALOCEAN_TOKEN_MISSING"}
    assert ledger.runs() == []


def test_launch_supervises_until_the_episode_is_imported_and_torn_down(paths, access_flags,
                                                                       capsys):
    flags, ledger, provider = paths
    assert run_cli(["launch", "r1", "--allow-provider-calls", *access_flags, *flags]) == 0
    first, _, rest = capsys.readouterr().out.partition("\n")
    assert json.loads(first)["outcome"] == "launched"
    report = json.loads(rest)
    assert report["launches"] == "ALLOWED"
    record = ledger.get("r1")
    assert (record.state, ledger.game_of(record).result) == ("torn_down", "succeeded")
    assert provider.inventory == {}
    assert [(run["results_copy"], run["store_import"], run["episode"])
            for run in report["runs"]] == [
        ("copied", "imported", {"episode_id": EPISODE_ID, "outcome": "WIN"})]
    (listed,) = Store(ledger.root / "stores" / "r1").list_episodes()
    assert listed["episode_id"] == EPISODE_ID


def test_a_launch_with_a_deck_and_stake_records_them_and_status_shows_them(
        paths, access_flags, capsys):
    flags, ledger, _ = paths
    assert run_cli(["launch", "r1", "--deck", "PLASMA", "--stake", "GOLD",
                    "--allow-provider-calls", *access_flags, *flags]) == 0
    _, _, rest = capsys.readouterr().out.partition("\n")
    pair = {"deck": "PLASMA", "stake": "GOLD"}
    game = ledger.game_of(ledger.get("r1"))
    assert getattr(game, "configuration", None) is not None
    assert game.configuration.model_dump() == pair
    (row,) = json.loads(rest)["runs"]
    assert row["configuration"] == pair


@pytest.mark.parametrize("contents,code", [(None, "CLOUD_ACCESS_MISSING"),
                                           ("bundle: [unclosed", "CLOUD_ACCESS_INVALID")])
def test_only_launch_needs_the_access_settings(paths, tmp_path, monkeypatch, capsys, contents,
                                               code):
    flags, ledger, provider = paths
    access = tmp_path / "cloud-access.yaml"
    if contents is not None:
        access.write_text(contents)
    launch = ["launch", "r1", "--allow-provider-calls", "--access-config", str(access)]
    assert run_cli([*launch, *flags]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": code}
    assert (ledger.runs(), provider.calls) == ([], [])

    def unread(path=None):
        raise AssertionError("only launch reads the access settings")

    # Every teardown path works without them.
    monkeypatch.setattr(cloud_cli, "load_access", unread)
    assert run_cli(["reconcile", "--allow-provider-calls", *flags]) == 0


def test_second_controller_is_refused_while_one_is_alive(paths, access_flags, capsys):
    flags, ledger, provider = paths
    with ledger.controller_lock():
        assert run_cli(["launch", "r1", "--allow-provider-calls", *access_flags, *flags]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "CONTROLLER_BUSY"}
    assert provider.calls == []


def test_cancel_without_the_flag_only_records_the_request(paths, capsys, job_kind):
    flags, ledger, provider = paths
    provider.boot = False
    Cloud(ledger.root, settings=cloud_settings(), provider=provider,
          kind=job_kind).controller().launch("r1")
    # The commands below run on real time, which the fake provider's DELETE check, keyed
    # to the fake clock, cannot match.
    provider.ledger_root = None
    calls = list(provider.calls)
    assert main(["cloud", "cancel", "r1", *flags]) == 0
    assert ledger.get("r1").cancel_requested and provider.calls == calls
    assert main(["cloud", "cancel", "r1", "--allow-provider-calls", *flags]) == 0
    assert ledger.get("r1").state == "torn_down"


def test_status_needs_no_provider_and_reports_an_empty_ledger(paths, capsys):
    flags, _, provider = paths
    assert main(["cloud", "status", *flags]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["launches"], report["alerts"], report["runs"]) == ("ALLOWED", [], [])
    assert provider.calls == []


def test_shipped_settings_default_to_one_2_vcpu_8_gib_ubuntu_worker():
    settings = load_settings()
    assert (settings.size, settings.image) == ("s-2vcpu-8gb-amd", "ubuntu-24-04-x64")
    assert settings.max_concurrent_workers == 1
    assert settings.owner_tag == "bh-owner:horizons-main"
    assert settings.worst_case_usd <= settings.infrastructure_budget_usd


def test_shipped_settings_give_the_boot_and_install_twenty_minutes():
    assert load_settings().boot_timeout_seconds == 1200


def test_launch_exits_nonzero_when_cleanup_is_left_unverified(paths, access_flags, capsys):
    flags, ledger, provider = paths
    provider.delete_failures = 10**9
    assert run_cli(["launch", "r1", "--allow-provider-calls", *access_flags, *flags]) == 1
    assert ledger.get("r1").state == "cleanup_unverified"


def unseen_create(ledger, provider, kind):
    """The create was accepted, then the controller died before recording the ID."""
    provider.listing_lag = 10**9
    provider.pending_creates = True
    provider.crash_at.add("after_create")
    with pytest.raises(SimulatedCrash):
        Cloud(ledger.root, settings=cloud_settings(), provider=provider,
              kind=kind).controller().launch("r1")


def assert_held(ledger, provider, flags, capsys):
    capsys.readouterr()
    assert ledger.get("r1").state == "create_unresolved"
    # Status exits nonzero while an alert is active.
    assert main(["cloud", "status", *flags]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["launches"] == "REFUSED"
    assert "CREATE_UNRESOLVED" in [alert["code"] for alert in report["alerts"]]
    assert [call for call in provider.calls if call[0] == "create"] == [
        ("create", "bh-r1", ("bh-owner:test-ctl", "bh-run:r1"))]
    assert provider.deleted() == []


def test_cancel_request_then_reconcile_holds_an_unseen_create(paths, capsys, job_kind):
    flags, ledger, provider = paths
    unseen_create(ledger, provider, job_kind)
    assert main(["cloud", "cancel", "r1", *flags]) == 0
    assert main(["cloud", "reconcile", "--allow-provider-calls", *flags]) == 1
    assert_held(ledger, provider, flags, capsys)


def test_cancel_with_provider_calls_holds_an_unseen_create(paths, capsys, job_kind):
    flags, ledger, provider = paths
    unseen_create(ledger, provider, job_kind)
    assert main(["cloud", "cancel", "r1", "--allow-provider-calls", *flags]) == 0
    assert_held(ledger, provider, flags, capsys)


MODEL_FLAGS = ["--agent", "luna6", "--config", LUNA, "--allow-paid"]
# The longest run ID there is: its proxy socket's path is too long for any ledger.
LONG_ID = "r2" + "x" * 61
# A run deadline 72 s out: a later run's host key and create, 30 s each, and a poll fit
# before an earlier run's.
BATCH_HOURS = 0.02


def config_of(flags):
    return Path(flags[flags.index("--cloud-config") + 1])


def configure(flags, **values):
    """Change the settings the flags name."""
    config = config_of(flags)
    config.write_text(json.dumps(json.loads(config.read_text()) | values))


def serve_runs(monkeypatch, ledger, provider, *run_ids):
    """SSH scripted for each of `run_ids`: its worker reports its episode running, then
    finished with its store packed. The provider takes one call at a time, as the runs'
    steps reach it."""
    transport = FakeTransport()
    transport.statuses = {run_id: [worker_status(beats=1), worker_status(
        "finished", beats=2, evidence=EPISODE_ARCHIVE)] for run_id in run_ids}
    monkeypatch.setattr(cloud_cli, "OpenSsh", lambda: transport, raising=False)
    monkeypatch.setattr(cloud_cli, "client_from_environment",
                        lambda: OneAtATime(provider, ledger.root, utc_now))
    return transport


def controller_busy(ledger):
    """Whether a controller holds the controller lock: taking it fails at once."""
    try:
        with Ledger(ledger.root).controller_lock():
            return False
    except LedgerBusy:
        return True


def launched_line(run_id):
    return {"batch_id": "r1", "outcome": "launched", "run_id": run_id, "state": "provisioning"}


def refused_lines(run_ids, code):
    return [{"outcome": "refused", "run_id": run_id, "reasons": [code]} for run_id in run_ids]


def creates(provider):
    return [call[1] for call in provider.calls if call[0] == "create"]


def test_a_batch_is_admitted_whole_and_the_launch_ends_once_both_runs_are_imported(
        paths, access_flags, capsys, monkeypatch):
    flags, ledger, provider = paths
    # Room for exactly two runs' worst case: admission counts each once.
    configure(flags, max_run_hours=BATCH_HOURS)
    worst = load_settings(config_of(flags)).worst_case_usd
    configure(flags, max_concurrent_workers=2, infrastructure_budget_usd=2 * worst)
    transport = serve_runs(monkeypatch, ledger, provider, "r1", "r2")
    printed, locked, imports = [], [], []
    create, import_store = provider.create_droplet, homecoming_module.import_store

    def create_droplet(spec, **options):
        if spec.name == "bh-r2":
            printed.append(capsys.readouterr().out)
            locked.append(controller_busy(ledger))
        return create(spec, **options)

    def first_call(run_id, step):
        if (run_id, step) == ("r1", "probe"):
            printed.append(capsys.readouterr().out)
            locked.append(controller_busy(ledger))

    def importing(*arguments):
        imports.append([record.state for record in Ledger(ledger.root).runs()])
        return import_store(*arguments)

    provider.create_droplet, transport.on_call = create_droplet, first_call
    monkeypatch.setattr(homecoming_module, "import_store", importing)
    assert run_cli(["launch", "r1", "r2", "--allow-provider-calls", *access_flags, *flags]) == 0
    report = json.loads(capsys.readouterr().out)
    # Each run's line is out once its create returns, both before supervision begins, all
    # under the controller lock.
    assert [launch_lines(out) for out in printed] == [[launched_line("r1")],
                                                      [launched_line("r2")]]
    assert locked == [True, True]
    assert [(run["run_id"], run["result"], run["store_import"], run["episode"])
            for run in report["runs"]] == [
        (run_id, "succeeded", "imported", {"episode_id": EPISODE_ID, "outcome": "WIN"})
        for run_id in ("r1", "r2")]
    assert provider.inventory == {} and creates(provider) == ["bh-r1", "bh-r2"]
    # The harness was packed once, named after the first run, and both runs pushed it; it
    # outlives them.
    archive = harness_path(ledger.root, "r1")
    pushed = {stdin for step, _, stdin, _ in transport.calls if step == "push_harness"}
    assert pushed == {archive} and archive.exists()
    assert ledger.get("r1").harness == ledger.get("r2").harness
    # No import began while either run was live.
    assert len(imports) == 2 and not {state for states in imports for state in states} & set(
        LIVE_STATES)


@pytest.mark.parametrize(("settings", "options", "run_ids", "code"), [
    ({}, [], ["r1", "r2"], "CONCURRENCY_LIMIT"),
    # Each run's worst case is 0.0001: one fits, two don't.
    ({"max_concurrent_workers": 2, "infrastructure_budget_usd": 0.00015}, [], ["r1", "r2"],
     "INFRASTRUCTURE_BUDGET"),
    ({"max_concurrent_workers": 2},
     [*MODEL_FLAGS, "--max-episode-cost-usd", "1", "--max-batch-cost-usd", "1.5"],
     ["r1", "r2"], "MODEL_RUN_NOT_PAID"),
    ({"max_concurrent_workers": 2},
     [*MODEL_FLAGS, "--max-episode-cost-usd", "1", "--max-batch-cost-usd", "2"],
     ["r1", LONG_ID], "MODEL_SOCKET_PATH_TOO_LONG"),
    ({"max_concurrent_workers": 2}, [], ["r1", "r1"], "RUN_ID_REPEATED"),
], ids=["slots", "budget", "batch-cap", "socket-path", "repeated"])
def test_a_batch_that_does_not_fit_is_refused_whole_with_nothing_created(
        paths, access_flags, capsys, monkeypatch, settings, options, run_ids, code):
    flags, ledger, provider = paths
    configure(flags, **settings)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    launch = ["launch", *run_ids, *options, "--allow-provider-calls", *access_flags, *flags]
    assert run_cli(launch) == 1
    assert launch_lines(capsys.readouterr().out) == refused_lines(run_ids, code)
    assert [call for call in provider.calls if call[0] in ("create", "delete")] == []
    assert ledger.runs() == []


def recorded(ledger, run_id):
    """A run an earlier launch recorded and tore down."""
    now = utc_now()
    record = RunRecord(run_id=run_id, state="torn_down", created_at=now, deadline=now,
                       reserved_usd=0, settled_usd=0)
    record.move("torn_down", now, "succeeded")
    ledger.save(record)


def test_a_batch_naming_a_recorded_run_is_refused_unless_it_names_only_recorded_runs(
        paths, access_flags, capsys):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=2)
    launch = ["launch", "r1", "r2", "--allow-provider-calls", *access_flags, *flags]
    recorded(ledger, "r1")
    assert run_cli(launch) == 1
    # A recorded ID's line shows its record's state.
    first, second = refused_lines(["r1", "r2"], "RUN_ID_EXISTS")
    assert launch_lines(capsys.readouterr().out) == [first | {"state": "torn_down"}, second]
    recorded(ledger, "r2")
    assert run_cli(launch) == 0
    assert launch_lines(capsys.readouterr().out) == [
        {"outcome": "duplicate", "run_id": run_id, "state": "torn_down"} for run_id in ("r1", "r2")]
    assert creates(provider) == []


def test_a_certify_launch_takes_one_run(paths, access_flags, capsys):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=2)
    launch = ["launch", "r1", "r2", "--kind", "certify", "--allow-provider-calls",
              *access_flags, *flags]
    assert run_cli(launch) == 1
    assert launch_lines(capsys.readouterr().out) == refused_lines(["r1", "r2"],
                                                                  "CERTIFY_TAKES_ONE_RUN")
    assert (ledger.runs(), creates(provider)) == ([], [])


def test_an_unresolved_first_create_stops_the_second(paths, access_flags, capsys):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=2)
    provider.fail_create, provider.fail_create_code = True, "HTTP_503"
    assert run_cli(["launch", "r1", "r2", "--allow-provider-calls", *access_flags, *flags]) == 1
    first, second = launch_lines(capsys.readouterr().out)
    assert (first["run_id"], first["outcome"]) == ("r1", "create_unresolved")
    assert (second["run_id"], second["outcome"]) == ("r2", "refused")
    assert "CREATE_UNRESOLVED" in second["reasons"]
    assert creates(provider) == ["bh-r1"]
    assert ledger.get("r1").state == "create_unresolved" and ledger.get("r2") is None


def test_a_run_refused_on_the_way_refuses_the_runs_after_it(paths, access_flags, capsys):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=2)
    # r1's host key can't be pinned. Were r2 created, it would name r1's ID as its batch
    # while the ID stayed free for a later launch to pack its archive over.
    (ledger.root / "known_hosts" / "r1").mkdir(parents=True)
    assert run_cli(["launch", "r1", "r2", "--allow-provider-calls", *access_flags, *flags]) == 1
    assert launch_lines(capsys.readouterr().out) == refused_lines(["r1", "r2"],
                                                                  "HOST_KEY_UNAVAILABLE")
    assert (ledger.runs(), creates(provider)) == ([], [])


def test_an_unresolved_second_create_leaves_the_first_run_supervised_and_blocks_launches(
        paths, access_flags, capsys, monkeypatch):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=2, max_run_hours=BATCH_HOURS)
    serve_runs(monkeypatch, ledger, provider, "r1", "r2")
    create = provider.create_droplet

    def create_droplet(spec, **options):
        # The second create's answer is lost: it may have made a Droplet.
        provider.fail_create, provider.fail_create_code = spec.name == "bh-r2", "HTTP_503"
        return create(spec, **options)

    provider.create_droplet = create_droplet
    launch = ["--allow-provider-calls", *access_flags, *flags]
    assert run_cli(["launch", "r1", "r2", *launch]) == 1
    first, second = launch_lines(capsys.readouterr().out)
    assert (first["outcome"], second["outcome"]) == ("launched", "create_unresolved")
    # r1 is torn down; its import waits while r2's create is unresolved.
    record = ledger.get("r1")
    assert (record.state, record.teardown_reason) == ("torn_down", "import_pending")
    assert ledger.get("r2").state == "create_unresolved"
    assert run_cli(["launch", "r3", *launch]) == 1
    (third,) = launch_lines(capsys.readouterr().out)
    assert third["outcome"] == "refused" and "CREATE_UNRESOLVED" in third["reasons"]
    assert creates(provider) == ["bh-r1", "bh-r2"]


def test_a_rejected_later_create_is_torn_down_on_its_own_step_and_stops_the_creates(
        paths, access_flags, capsys, monkeypatch):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=3, max_run_hours=BATCH_HOURS)
    serve_runs(monkeypatch, ledger, provider, "r1")
    create = provider.create_droplet

    def create_droplet(spec, **options):
        # The API refuses r2's create outright: nothing was made.
        provider.fail_create, provider.fail_create_code = spec.name == "bh-r2", "HTTP_422"
        return create(spec, **options)

    provider.create_droplet = create_droplet
    launch = ["launch", "r1", "r2", "r3", "--allow-provider-calls", *access_flags, *flags]
    assert run_cli(launch) == 1
    first, second, third = launch_lines(capsys.readouterr().out)
    # Its teardown had only begun when its line was printed.
    assert (first["outcome"], second["outcome"], second["state"]) == (
        "launched", "create_failed", "tearing_down")
    assert third == {"outcome": "refused", "run_id": "r3", "reasons": ["CREATE_FAILED"]}
    record = ledger.get("r2")
    assert (record.state, record.teardown_reason, record.create_rejected) == (
        "torn_down", "create_failed", True)
    assert ledger.game_of(ledger.get("r1")).result == "succeeded"
    assert creates(provider) == ["bh-r1", "bh-r2"] and ledger.get("r3") is None


def test_status_shows_live_runs_against_the_limit_and_lists_a_batch_together(
        paths, access_flags, monkeypatch):
    flags, ledger, provider = paths
    configure(flags, max_concurrent_workers=2, max_run_hours=BATCH_HOURS)
    transport = serve_runs(monkeypatch, ledger, provider, "r1", "r2", "r3")
    launch = ["--allow-provider-calls", *access_flags, *flags]
    assert run_cli(["launch", "r2", *launch]) == 0
    seen = []

    def at_start(run_id, step):
        if (run_id, step) == ("r3", "start"):
            seen.append(status_report(Ledger(ledger.root), load_settings(config_of(flags)),
                                      utc_now()))

    transport.on_call = at_start
    assert run_cli(["launch", "r1", "r3", *launch]) == 0
    (report,) = seen
    assert report["workers"] == {"live": 2, "max": 2}
    assert [(run["run_id"], run["batch_id"], run["state"]) for run in report["runs"]] == [
        ("r1", "r1", "provisioning"), ("r3", "r1", "provisioning"), ("r2", "r2", "torn_down")]


@pytest.mark.parametrize(("batch_cap", "code"), [("0.3", "CONCURRENCY_LIMIT"),
                                                 ("0.299999", "MODEL_RUN_NOT_PAID")])
def test_a_batch_cap_of_every_episode_cap_passes_and_one_micro_dollar_less_does_not(
        paths, access_flags, capsys, monkeypatch, batch_cap, code):
    flags, ledger, provider = paths
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    # Three episode caps of 0.1 sum to 0.30000000000000004 in floating point. The proxies
    # hold caps in whole micro-dollars, so a batch cap of 0.3 covers them, and the one slot
    # then refuses the batch.
    run_ids = ["r1", "r2", "r3"]
    launch = ["launch", *run_ids, *MODEL_FLAGS, "--max-episode-cost-usd", "0.1",
              "--max-batch-cost-usd", batch_cap, "--allow-provider-calls", *access_flags,
              *flags]
    assert run_cli(launch) == 1
    assert launch_lines(capsys.readouterr().out) == refused_lines(run_ids, code)
    assert (ledger.runs(), creates(provider)) == ([], [])

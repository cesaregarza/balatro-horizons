"""Booting a run: SSH with the pinned host key, the install, and the start of its job.

The fake transport stands in for OpenSSH and ssh-keygen, so nothing connects. A run
stays provisioning until the worker reports that the episode, or the battery, has
started, and the boot timeout covers the whole install. Calls can take time on the fake clock, so a tick can cross
a deadline partway through.
"""

import json
import stat
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from cloud_support import (
    BUNDLE_BYTES,
    BUNDLE_NAME,
    BUNDLE_SHA256,
    EPISODE_ARCHIVE,
    FINGERPRINT,
    PINNED_KEY,
    Cloud,
    DigitalOceanStub,
    assert_shape_holds_no_address,
    cloud_settings,
    play_only,
    worker_invocations,
    worker_status,
)

from balatro_horizons.cloud.digitalocean import DigitalOceanClient
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.provider import ProviderError
from balatro_horizons.cloud.status import status_report

STEPS = ["probe", "push_worker", "push_bundle", "start", "status"]


def launched_and_ticked(cloud, ticks, **wiring):
    controller = cloud.controller(**wiring)
    assert controller.launch("r1")["outcome"] == "launched"
    for _ in range(ticks):
        controller.tick()
    return controller


def calls_for(cloud, step):
    return [call for call in cloud.transport.calls if call[0] == step]


def test_an_active_droplet_stays_provisioning_until_the_episode_starts(cloud):
    # Neither a ready game nor a status kept from before the episode existed is the episode.
    cloud.transport.statuses = [b"", worker_status("running", "dependencies"),
                                worker_status("running", "ready"), worker_status("ready", "ready"),
                                worker_status()]
    controller = launched_and_ticked(cloud, 0)
    states = []
    for _ in range(6):
        controller.tick()
        states.append(cloud.ledger.get("r1").state)
    assert states == ["provisioning"] * 5 + ["running"]


@play_only
def test_the_episode_runs_and_the_run_keeps_the_worker_report(cloud):
    launched_and_ticked(cloud, 2)
    report = cloud.game().worker_status
    assert cloud.ledger.get("r1").state == "running"
    assert report is not None and (report.state, report.stage) == ("running", "episode")
    assert report.observed["kernel"] == "6.8.0-test"
    assert cloud.transport.steps() == [*cloud.install_steps(), "status"]


@play_only
def test_an_episode_that_finished_by_the_first_read_runs_then_succeeds(cloud):
    cloud.transport.statuses = [worker_status("finished", "episode", beats=3,
                                              evidence=EPISODE_ARCHIVE)]
    controller = launched_and_ticked(cloud, 2, channel=None)
    assert cloud.ledger.get("r1").state == "running"
    controller.tick()
    cloud.assert_torn_down("r1", "import_pending")
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.results_copy, record.store_import) == ("copied", "imported")
    assert cloud.transport.steps() == [*cloud.install_steps(), "status", "status", "evidence"]


def test_nothing_is_pushed_until_the_pinned_host_key_answers(cloud):
    cloud.transport.refusals = ["host_key_mismatch", "unreachable", "host_key_mismatch"]
    controller = launched_and_ticked(cloud, 0)
    pin = cloud.root / "known_hosts" / "r1"
    for _ in range(3):
        controller.tick()
        assert cloud.ledger.get("r1").state == "provisioning"
    assert cloud.transport.steps() == ["probe", "probe", "probe"]
    pinned = pin.read_text()
    controller.tick()
    assert cloud.transport.steps()[3:] == cloud.install_steps()
    assert pin.read_text() == pinned == f"* {PINNED_KEY}\n"


def test_a_mismatch_that_lasts_to_the_boot_timeout_is_named(cloud):
    cloud.transport.refusals = ["host_key_mismatch"] * 10
    controller = launched_and_ticked(cloud, 0)
    for _ in range(3):
        controller.tick()
        cloud.clock.advance(150)
    controller.tick()
    cloud.assert_torn_down("r1", "host_key_mismatch")


def test_an_unreachable_droplet_at_the_boot_timeout_is_a_boot_failure(cloud):
    cloud.transport.refusals = ["host_key_mismatch"] + ["unreachable"] * 10
    controller = launched_and_ticked(cloud, 0)
    for _ in range(3):
        controller.tick()
        cloud.clock.advance(150)
    controller.tick()
    cloud.assert_torn_down("r1", "boot_failed")


def test_the_reconciler_also_names_a_mismatch_at_the_boot_timeout(cloud):
    cloud.transport.refusals = ["host_key_mismatch"] * 10
    launched_and_ticked(cloud, 1)
    cloud.clock.advance(301)
    cloud.reconcile()
    cloud.assert_torn_down("r1", "host_key_mismatch")


def test_a_failed_stage_tears_down_with_the_stage_as_the_reason(cloud):
    failed = worker_status("failed", "dependencies", "umu.deb sha256 mismatch")
    cloud.transport.statuses = [failed]
    launched_and_ticked(cloud, 2)
    cloud.assert_torn_down("r1", "worker_failed:dependencies")
    assert cloud.game().worker_status.reason == "umu.deb sha256 mismatch"


def test_while_a_run_boots_only_a_failed_episode_has_its_store_copied(tmp_path):
    # Each worker fails before the boot's first read could find its episode running. The
    # worker packs the store only once the episode began, so only that failure names one.
    seen = {}
    for stage in ("display", "lock", "certificate", "episode"):
        cloud = Cloud(tmp_path / stage)
        packed = EPISODE_ARCHIVE if stage == "episode" else None
        cloud.transport.statuses = [worker_status("failed", stage, "a failure",
                                                  evidence=packed)]
        launched_and_ticked(cloud, 2).supervise()
        cloud.assert_torn_down("r1", f"worker_failed:{stage}")
        record = cloud.game()
        seen[stage] = (record.results_copy, record.store_import,
                       cloud.transport.steps()[len(cloud.install_steps()):])
    assert seen == {"display": (None, None, ["status"]), "lock": (None, None, ["status"]),
                    "certificate": (None, None, ["status"]),
                    "episode": ("copied", "imported", ["status", "evidence"])}


# These calls time out with time left. The bundle push may take all the time left, so
# its timeout leaves none; the next test covers it.
@pytest.mark.parametrize(("step", "outcome"), [
    (step, outcome) for step in STEPS for outcome in ("failed", "timed_out")
    if (step, outcome) != ("push_bundle", "timed_out")])
def test_a_failed_ssh_call_ends_the_boot_with_its_step(cloud, step, outcome):
    cloud.transport.failures = {step: outcome}
    launched_and_ticked(cloud, 2)
    cloud.assert_torn_down("r1", f"ssh_{outcome}:{step}")


def test_a_bundle_push_that_times_out_has_used_all_the_time_left(cloud):
    cloud.transport.failures = {"push_bundle": "timed_out"}
    launched_and_ticked(cloud, 1)
    cloud.assert_torn_down("r1", "boot_failed")


def test_a_malformed_status_file_ends_the_boot_with_a_named_reason(cloud):
    cloud.transport.statuses = [b'{"stage": "packages", "state": "lost"}']
    launched_and_ticked(cloud, 2)
    cloud.assert_torn_down("r1", "worker_status_malformed")


def test_a_droplet_without_a_public_ipv4_address_fails_at_once(cloud):
    cloud.provider.no_public_ipv4 = True
    launched_and_ticked(cloud, 1)
    cloud.assert_torn_down("r1", "no_public_ipv4")
    assert cloud.transport.calls == []


# The fields of a run file as the earlier release wrote them. Its reconciler rejects any other
# key, and reads every run before it expires one or sweeps, so a new field in the run file
# needs a compatibility decision first. The decision for workers that outlive a game: a worker
# file now holds `games`, the one key this release adds to every worker, which the earlier
# release cannot read, so the deploy only goes forward.
EARLIER_RUN_FIELDS = (
    "run_id", "state", "created_at", "deadline", "reserved_usd", "resources", "released",
    "create_attempted_at", "create_rejected", "address", "last_ssh_failure",
    "worker_started_at", "worker_status", "actions_seen", "grace_from", "results_copy",
    "cancel_requested", "teardown_reason", "teardown_started_at", "verified_at", "settled_usd",
    "history",
)
# The decision for the certify job: a certify run's file holds its fields, and only a
# release that has them reads it. The decision for the harness episode: a play run's file
# now holds the harness and certificate it pushed and its store's import, so every
# controller and reconciler sharing the ledger is updated before the first play launch.
# The decision for seeded play: every run file now holds its classification, so every
# controller and reconciler sharing the ledger is updated before the first launch of any kind.
# The decision for a launch's pair: only a play run launched with --deck or --stake holds
# `configuration`, under the same precondition, so neither list names it.
LATER_RUN_FIELDS = {"certify": ("kind", "harness", "beats_seen", "certificate",
                                "classification"),
                    "play": ("harness", "certificate_used", "beats_seen", "store_import",
                             "episode_summary", "classification")}
WORKER_RUN_FIELDS = {"games"}
# The fake's networks object has one public IPv4 entry and no IPv6 entry, or no IPv4 entry.
FAKE_NETWORKS_SHAPE = {"v4": [{"ip_address": "string", "netmask": "string",
                               "gateway": "string", "type": "string"}], "v6": []}
NO_ADDRESS_SHAPE = {"v4": [], "v6": []}


def shape_file(cloud, run_id="r1"):
    return cloud.root / "networks" / f"{run_id}.json"


def stored_file(cloud, run_id="r1"):
    """The run's shape file, which must be there and owner-only."""
    path = shape_file(cloud, run_id)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return path


def stored_shape(cloud, run_id="r1"):
    return json.loads(stored_file(cloud, run_id).read_text())


def assert_the_run_file_adds_only_its_kinds_fields(cloud, run_id="r1"):
    """The file holds the earlier release's fields and those decided for its kind alone."""
    saved = json.loads((cloud.root / "runs" / f"{run_id}.json").read_text())
    assert set(saved) <= (set(EARLIER_RUN_FIELDS) | set(LATER_RUN_FIELDS[cloud.kind])
                          | WORKER_RUN_FIELDS)
    assert "network_shape" not in saved


def assert_shape_file(cloud, expected):
    """The shape file holds `expected` and no address, and the run file adds only its
    kind's fields. The run's address field holds the public address, by design."""
    shape = stored_shape(cloud)
    assert shape == expected
    handed_out = [cloud.ledger.get("r1").address, "192.0.2.1", "255.255.255.0"]
    assert_shape_holds_no_address(shape, [text for text in handed_out if text])
    assert_the_run_file_adds_only_its_kinds_fields(cloud)


def test_the_run_keeps_the_shape_of_the_networks_the_provider_sent(cloud):
    launched_and_ticked(cloud, 1)
    assert cloud.ledger.get("r1").address is not None
    assert_shape_file(cloud, FAKE_NETWORKS_SHAPE)


def test_a_run_that_fails_for_want_of_an_address_still_keeps_the_shape(cloud):
    cloud.provider.no_public_ipv4 = True
    launched_and_ticked(cloud, 1)
    cloud.assert_torn_down("r1", "no_public_ipv4")
    assert_shape_file(cloud, NO_ADDRESS_SHAPE)


@pytest.mark.parametrize("later", [None, {"v4": "string"}],
                         ids=["without_networks", "other_networks"])
def test_a_later_active_read_leaves_the_shape_file_as_it_was(cloud, later):
    # The probe is refused once, so the install waits and the next tick reads the Droplet again.
    cloud.transport.refusals = ["unreachable"]
    controller = launched_and_ticked(cloud, 1)
    assert cloud.ledger.get("r1").worker_started_at is None
    kept = stored_file(cloud).read_bytes()
    (droplet_id,) = cloud.owned_ids("r1")
    cloud.provider.inventory[droplet_id] = replace(
        cloud.provider.inventory[droplet_id], network_shape=later)
    controller.tick()
    assert cloud.ledger.get("r1").worker_started_at is not None
    assert stored_file(cloud).read_bytes() == kept
    assert_the_run_file_adds_only_its_kinds_fields(cloud)


def test_the_first_active_read_that_carries_networks_gives_the_shape_file(cloud):
    cloud.transport.refusals = ["unreachable"]
    controller = cloud.controller()
    assert controller.launch("r1")["outcome"] == "launched"
    (droplet_id,) = cloud.owned_ids("r1")
    shaped = cloud.provider.inventory[droplet_id]
    cloud.provider.inventory[droplet_id] = replace(shaped, network_shape=None)
    controller.tick()
    assert not shape_file(cloud).exists()
    cloud.provider.inventory[droplet_id] = replace(
        cloud.provider.inventory[droplet_id], network_shape=shaped.network_shape)
    controller.tick()
    assert_shape_file(cloud, FAKE_NETWORKS_SHAPE)


def tick_with_the_shape_directory_blocked(cloud):
    """Put a plain file where the `networks` directory goes, so the write must fail."""
    controller = cloud.controller()
    assert controller.launch("r1")["outcome"] == "launched"
    (cloud.root / "networks").write_text("in the way\n")
    controller.tick()
    assert (cloud.root / "networks").read_text() == "in the way\n"


def test_a_shape_that_cannot_be_written_does_not_stop_the_install(cloud):
    tick_with_the_shape_directory_blocked(cloud)
    assert cloud.ledger.get("r1").worker_started_at is not None
    assert cloud.transport.steps() == cloud.install_steps()
    assert_the_run_file_adds_only_its_kinds_fields(cloud)


def test_a_shape_that_cannot_be_written_does_not_stop_a_teardown(cloud):
    cloud.provider.no_public_ipv4 = True
    tick_with_the_shape_directory_blocked(cloud)
    cloud.assert_torn_down("r1", "no_public_ipv4")
    assert_the_run_file_adds_only_its_kinds_fields(cloud)


def test_the_reconciler_takes_a_run_with_a_shape_file_through_expiry(cloud):
    launched_and_ticked(cloud, 1)
    kept = stored_file(cloud).read_bytes()
    cloud.clock.advance(3 * 3600)
    cloud.reconcile()
    record = cloud.assert_torn_down("r1", "worker_deadline")
    assert [move.reason for move in record.history if move.state == "tearing_down"] == [
        "worker_deadline"]
    assert stored_file(cloud).read_bytes() == kept
    assert_the_run_file_adds_only_its_kinds_fields(cloud)


def test_a_cancel_during_the_install_tears_down(cloud):
    cloud.transport.statuses = [worker_status("running", "dependencies")]
    controller = launched_and_ticked(cloud, 2)
    assert cloud.ledger.get("r1").state == "provisioning"
    controller.cancel("r1")
    controller.tick()
    cloud.assert_torn_down("r1", "cancelled")


def test_the_boot_timeout_covers_the_install(cloud):
    cloud.transport.statuses = [worker_status("running", "packages")]
    controller = launched_and_ticked(cloud, 1)
    cloud.clock.advance(200)
    controller.tick()
    assert cloud.ledger.get("r1").state == "provisioning"
    cloud.clock.advance(101)
    controller.tick()
    cloud.assert_torn_down("r1", "boot_failed")


def test_a_restart_while_the_worker_installs_tears_the_run_down(cloud):
    cloud.transport.statuses = [worker_status("running", "game")]
    launched_and_ticked(cloud, 2)
    assert cloud.ledger.get("r1").state == "provisioning"
    cloud.restarted().recover()
    cloud.assert_torn_down("r1", "restart_while_provisioning")


def test_the_bundle_push_may_take_only_what_is_left_of_the_boot_timeout(cloud):
    cloud.transport.refusals = ["unreachable"]
    controller = launched_and_ticked(cloud, 1)
    cloud.clock.advance(100)
    controller.tick()
    pushes = calls_for(cloud, "push_bundle")
    assert len(pushes) == 1
    _, _, stdin, timeout = pushes[0]
    assert (stdin, timeout) == (cloud.bundle_path, 200)


def timed_cloud(tmp_path, kind="play", **settings):
    """The documented 1,200-second boot timeout, for SSH calls that take time on the clock."""
    return Cloud(tmp_path / "cloud", kind=kind,
                 settings=cloud_settings(boot_timeout_seconds=1200, **settings))


def ticked_at(cloud, seconds):
    """Launch, then tick once `seconds` after the create."""
    controller = launched_and_ticked(cloud, 0)
    cloud.clock.advance(seconds)
    controller.tick()
    return controller


def timeouts(cloud):
    return [call[3] for call in cloud.transport.calls]


def states(record):
    return [transition.state for transition in record.history]


def test_no_install_step_starts_once_no_time_is_left_in_the_tick(tmp_path, job_kind):
    # Ten seconds are left when the install starts. The probe and the first push take five
    # each, so the second push would start at the boot deadline with none left.
    cloud = timed_cloud(tmp_path, job_kind)
    cloud.transport.durations = {"probe": 5, "push_worker": 5}
    ticked_at(cloud, 1190)
    assert cloud.transport.steps() == ["probe", "push_worker"]
    assert timeouts(cloud) == [10, 5]
    record = cloud.assert_torn_down("r1", "boot_failed")
    assert record.worker_started_at is None and "running" not in states(record)


def test_an_earlier_run_deadline_stops_the_install_in_the_tick(tmp_path, job_kind):
    # The run deadline falls at t=900, before the boot deadline at t=1,200.
    cloud = timed_cloud(tmp_path, job_kind, max_run_hours=0.25)
    cloud.transport.durations = {"probe": 5, "push_worker": 5}
    ticked_at(cloud, 890)
    assert cloud.transport.steps() == ["probe", "push_worker"]
    assert timeouts(cloud) == [10, 5]
    # No game was started, so its limit is its worker's deadline, and the controller names it
    # as it always did.
    record = cloud.assert_torn_down("r1", "deadline")
    assert record.worker_started_at is None and "running" not in states(record)


def test_each_step_may_take_only_the_time_left_when_it_starts(tmp_path):
    # Each call takes five seconds. The install runs from t=1,125 to t=1,185, and the next
    # tick's read from t=1,190 to t=1,195, before the boot deadline.
    cloud = timed_cloud(tmp_path, poll_seconds=5)
    cloud.transport.durations = dict.fromkeys([*STEPS, "push_harness", "push_certificate"], 5)
    controller = ticked_at(cloud, 1125)
    cloud.clock.advance(cloud.settings.poll_seconds)
    controller.tick()
    assert cloud.transport.steps() == [*cloud.install_steps(), "status"]
    assert timeouts(cloud) == [60, 60, 60, 60, 55, 50, 45, 40, 35, 30, 25, 20, 10]
    assert cloud.ledger.get("r1").state == "running"


@pytest.mark.parametrize("returns_at", [1201, 1200])
def test_a_play_report_read_by_the_boot_deadline_does_not_count(tmp_path, job_kind, returns_at):
    cloud = timed_cloud(tmp_path, job_kind)
    cloud.transport.durations = {"status": returns_at - 1199}
    controller = launched_and_ticked(cloud, 1)
    cloud.clock.advance(1199)
    controller.tick()
    record = cloud.assert_torn_down("r1", "boot_failed")
    assert "running" not in states(record)
    assert calls_for(cloud, "status")[0][3] == 1


def test_a_play_report_read_in_time_runs_from_when_the_read_returns(tmp_path, job_kind):
    cloud = timed_cloud(tmp_path, job_kind)
    cloud.transport.durations = {"status": 5}
    controller = launched_and_ticked(cloud, 1)
    cloud.clock.advance(1190)
    controller.tick()
    record = cloud.ledger.get("r1")
    returned = record.created_at + timedelta(seconds=1195)
    assert (record.state, cloud.game().grace_from, record.history[-1].at) == (
        "running", returned, returned)


@pytest.mark.parametrize("path", ["tick", "reconcile"])
def test_the_boot_deadline_holds_from_its_instant_on_both_paths(tmp_path, job_kind, path):
    cloud = timed_cloud(tmp_path, job_kind)
    cloud.provider.boot = False
    controller = launched_and_ticked(cloud, 1)
    cloud.clock.advance(1200)
    if path == "tick":
        controller.tick()
    else:
        cloud.reconcile()
    cloud.assert_torn_down("r1", "boot_failed")


def test_a_probe_cut_off_with_no_time_left_keeps_the_host_key_mismatch(tmp_path, job_kind):
    # Five seconds are left, less than the SSH connect timeout, so the last probe times out
    # at its cap before it could meet the other host key again.
    cloud = timed_cloud(tmp_path, job_kind)
    cloud.transport.refusals = ["host_key_mismatch", "host_key_mismatch"]
    cloud.transport.failures = {"probe": "timed_out"}
    controller = launched_and_ticked(cloud, 2)
    cloud.clock.advance(1195)
    controller.tick()
    cloud.assert_torn_down("r1", "host_key_mismatch")
    assert timeouts(cloud) == [60, 60, 5]


def slow_reads(cloud, seconds, errors=()):
    """Each read of a Droplet by ID takes `seconds` on the clock. The first reads then
    raise `errors`, one each, instead of answering."""
    read, pending = cloud.provider.get_droplet, list(errors)

    def get_droplet(droplet_id, **limit):
        cloud.clock.advance(seconds)
        if pending:
            raise ProviderError(pending.pop(0))
        return read(droplet_id, **limit)

    cloud.provider.get_droplet = get_droplet


@pytest.mark.parametrize("answer", ["not_active", "failed"])
def test_a_droplet_read_that_returns_after_the_boot_deadline_ends_the_boot_in_that_tick(
        tmp_path, job_kind, answer):
    # The read starts a second before the boot deadline and returns two seconds later with
    # no progress: the Droplet is not active yet, or the read failed.
    cloud = timed_cloud(tmp_path, job_kind)
    cloud.provider.boot = answer == "failed"
    slow_reads(cloud, 2, errors=["TRANSPORT_ERROR"] if answer == "failed" else ())
    ticked_at(cloud, 1199)
    record = cloud.assert_torn_down("r1", "boot_failed")
    assert record.teardown_started_at - record.created_at == timedelta(seconds=1201)


def http_cloud(tmp_path, kind):
    """A timed cloud over the real client and the fake HTTP API, on one clock. The client's
    waits before a retry go on that clock and into the API's log."""
    cloud = timed_cloud(tmp_path, kind)
    stub = DigitalOceanStub(cloud.settings)
    stub.clock = cloud.clock
    cloud.provider = DigitalOceanClient("test-token", transport=httpx.MockTransport(stub),
                                        sleep=stub.wait)
    return cloud, stub


def read_by_id(kind, item):
    return kind == "request" and item.method == "GET" and item.url.path.split("/")[-1].isdigit()


@pytest.mark.parametrize(("status", "headers"), [(503, {}), (429, {"retry-after": "4"})],
                         ids=["503", "429"])
def test_a_provisioning_read_in_an_outage_spends_only_the_time_left(tmp_path, job_kind, status, headers):
    # The read starts 10 seconds before the boot deadline, and the API answers every read
    # by ID with an error that the client retries.
    cloud, stub = http_cloud(tmp_path, job_kind)
    stub.read_status, stub.read_headers = status, headers
    controller = launched_and_ticked(cloud, 0)
    since = len(stub.log)
    cloud.clock.advance(1190)
    controller.tick()
    record = cloud.ledger.get("r1")
    deadline = record.created_at + timedelta(seconds=1200)
    reads, waits = [], []
    # The boot's read ends where the teardown begins, with its listing.
    for kind, at, item in stub.log[since:]:
        if kind == "request" and item.url.path == "/v2/droplets":
            break
        if read_by_id(kind, item):
            reads.append((at, item.extensions["timeout"]["read"]))
        if kind == "wait":
            waits.append((at, item))
    assert len(reads) > 1
    for at, timeout in reads:
        assert at < deadline and timeout <= (deadline - at).total_seconds()
    for at, seconds in waits:
        assert seconds <= (deadline - at).total_seconds()
    assert (record.teardown_reason, record.teardown_started_at) == ("boot_failed", deadline)


def test_a_cleanup_read_keeps_its_full_retry_policy_past_the_boot_deadline(tmp_path, job_kind):
    # The boot deadline holds when the tick begins, so the first read by ID is the
    # teardown's, in an outage that lasts.
    cloud, stub = http_cloud(tmp_path, job_kind)
    stub.read_status = 503
    controller = launched_and_ticked(cloud, 0)
    since = len(stub.log)
    cloud.clock.advance(1200)
    controller.tick()
    record = cloud.ledger.get("r1")
    log = stub.log[since:]
    reads = [((at - record.created_at).total_seconds(), item.extensions["timeout"]["read"])
             for kind, at, item in log if read_by_id(kind, item)]
    waits = [seconds for kind, _, seconds in log if kind == "wait"]
    assert reads[:5] == [(1200, 30), (1201, 30), (1203, 30), (1207, 30), (1215, 30)]
    assert waits[:4] == [1, 2, 4, 8]
    assert record.teardown_reason == "boot_failed"


def test_the_worker_starts_with_the_bundle_descriptor_and_the_run_deadline(cloud):
    launched_and_ticked(cloud, 1)
    starts = calls_for(cloud, "start")
    assert len(starts) == 1
    outer, setup, game = worker_invocations(starts[0][1][-1])
    deadline = cloud.ledger.get("r1").deadline
    # One unit, named for the game, that systemd stops at the run's deadline.
    unit = outer[outer.index("systemd-run"):outer.index("/bin/sh")]
    assert unit == ["systemd-run", "--unit=bh-worker-r1", "--collect", "--property=UMask=0077",
                    f"--property=RuntimeMaxSec={int((deadline - cloud.clock()).total_seconds())}"]
    assert setup == ["setup", "--worker-id", "r1"]
    assert game[:7] == ["game", "--game-id", "r1", "--assignment", "1", "--worker-id", "r1"]
    # The game memory settings, from the cloud settings' defaults.
    reserve = game.index("--game-memory-reserve-mib")
    assert game[reserve:reserve + 4] == ["--game-memory-reserve-mib", "2048",
                                         "--host-memory-floor-mib", "256"]
    assert game[game.index("--bundle-name"):] == [
        "--bundle-name", BUNDLE_NAME, "--bundle-bytes", str(len(BUNDLE_BYTES)),
        "--bundle-sha256", BUNDLE_SHA256, "--deadline", deadline.isoformat()]


def test_every_ssh_call_uses_the_pinned_host_key_and_the_access_key(cloud):
    launched_and_ticked(cloud, 2)
    address = getattr(cloud.ledger.get("r1"), "address", None)
    pin = cloud.root / "known_hosts" / "r1"
    assert cloud.transport.calls and address
    for _, argv, _, timeout in cloud.transport.calls:
        options = argv[1:argv.index("--")]
        assert (argv[0], argv[argv.index("--") + 1], timeout > 0) == (
            "ssh", f"root@{address}", True)
        assert options[options.index("-i") + 1] == str(cloud.key_path)
        assert {f'UserKnownHostsFile="{pin}"', "StrictHostKeyChecking=yes",
                "BatchMode=yes"} <= set(options)


def test_the_address_is_kept_for_ssh_but_never_shown_in_status(cloud):
    launched_and_ticked(cloud, 1)
    address = getattr(cloud.ledger.get("r1"), "address", None)
    assert address and address.startswith("192.0.2.")
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    assert address not in json.dumps(report)


def test_the_create_carries_the_registered_key_and_user_data_with_only_the_host_key(cloud):
    cloud.controller().launch("r1")
    specs = getattr(cloud.provider, "specs", [])
    assert len(specs) == 1
    assert getattr(specs[0], "ssh_key", None) == FINGERPRINT
    assert specs[0].user_data.startswith("#cloud-config\n")
    assert json.loads(specs[0].user_data.removeprefix("#cloud-config\n")) == {
        "ssh_deletekeys": True,
        "ssh_genkeytypes": [],
        "ssh_keys": {"ed25519_private": "stand-in private half\n", "ed25519_public": PINNED_KEY},
        "runcmd": [["systemctl", "try-restart", "ssh.service"]],
    }


def test_the_host_key_is_pinned_owner_only_and_its_private_half_is_gone(cloud):
    cloud.controller().launch("r1")
    pin = cloud.root / "known_hosts" / "r1"
    assert pin.is_file() and pin.read_text() == f"* {PINNED_KEY}\n"
    assert stat.S_IMODE(pin.stat().st_mode) == 0o600
    assert stat.S_IMODE(pin.parent.stat().st_mode) == 0o700
    assert len(cloud.transport.key_directories) == 1
    assert not cloud.transport.key_directories[0].exists()


def test_a_host_key_that_cannot_be_made_refuses_before_anything_is_recorded(cloud):
    cloud.transport.keygen_failure = True
    assert cloud.controller().launch("r1") == {
        "outcome": "refused", "run_id": "r1", "reasons": ["HOST_KEY_UNAVAILABLE"]}
    assert cloud.ledger.get("r1") is None and cloud.creates() == []


def test_through_the_ssh_channel_an_unreadable_worker_is_no_news(cloud):
    controller = cloud.launched(controller=cloud.controller(channel=None))
    cloud.transport.refusals = ["unreachable"] * 5
    cloud.clock.advance(100)
    controller.tick()
    assert cloud.transport.steps() == [*cloud.install_steps(), "status", "status"]
    assert cloud.ledger.get("r1").state == "running"
    cloud.clock.advance(21)
    controller.tick()
    cloud.assert_torn_down("r1", "heartbeat_lost")


@pytest.mark.parametrize("returns_at", [7201, 7200])
def test_through_the_ssh_channel_a_finished_report_read_by_the_run_deadline_does_not_succeed(
        cloud, returns_at):
    # The run deadline falls at t=7,200, and the read starts a second before it.
    cloud.transport.statuses = [worker_status(), worker_status("finished", beats=9,
                                                               evidence=EPISODE_ARCHIVE)]
    controller = cloud.launched(controller=cloud.controller(channel=None))
    cloud.transport.durations = {"status": returns_at - 7199}
    cloud.clock.advance(7199)
    controller.tick()
    assert cloud.transport.steps() == [*cloud.install_steps(), "status", "status"]
    cloud.assert_torn_down("r1", "deadline")
    record = cloud.game()
    assert (record.results_copy, record.store_import) == (None, None)


def test_through_the_ssh_channel_the_heartbeat_grace_is_judged_when_the_read_returns(cloud):
    # The read starts 115 seconds into the 120-second grace and takes ten seconds to find
    # the host unreachable, which is no news.
    controller = cloud.launched(controller=cloud.controller(channel=None))
    cloud.transport.refusals = ["unreachable"]
    cloud.transport.durations = {"status": 10}
    cloud.clock.advance(115)
    controller.tick()
    assert cloud.transport.steps() == [*cloud.install_steps(), "status", "status"]
    cloud.assert_torn_down("r1", "heartbeat_lost")

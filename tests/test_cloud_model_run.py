"""A model run on the controller, offline: the launch's checks of the episode choice, the
install's token push and tunnel, the proxy and tunnel stopping on every teardown path, the
spend in the record and the status, how a proxy refusal ends the run, and a scan for the
key and the token. A fake provider stands behind every proxy, the fake transport and git
stand in for SSH and the checkout, and nothing connects but a unix socket under the
test's directory.
"""

import argparse
import dataclasses
import functools
import gzip
import io
import json
import math
import os
import re
import shlex
import stat
import tarfile

import httpx
import pytest
from cloud_support import (
    EPISODE_ARCHIVE,
    HEAD_FILES,
    Cloud,
    FakeGit,
    FakeTransport,
    admit_preflight,
    cloud_settings,
    packed,
    seed_certificate,
    step_of,
    worker_status,
)
from model_support import (
    FAKE_KEY,
    FAKE_TOKEN,
    LUNA,
    Provider,
    allow_unix_sockets,
    code_of,
    harness_body,
    luna_config,
    model_reply,
    paid,
    post_to,
    stand_in_proxy,
)
from worker_support import PINS

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cli.parser import build_parser
from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.fake import FakeProvider
from balatro_horizons.cloud.harness import Checkout
from balatro_horizons.cloud.ledger import Ledger, ModelRun, ModelSpend
from balatro_horizons.cloud.model_run import EpisodeChoice, ModelLinks, socket_path
from balatro_horizons.cloud.model_spend import read_spend, spend_path, totals
from balatro_horizons.cloud.provider import WorkerReport
from balatro_horizons.cloud.reconcile import reconcile
from balatro_horizons.cloud.settings import load_settings
from balatro_horizons.cloud.status import status_report
from balatro_horizons.cloud.worker import episode, harness_setup, worker
from balatro_horizons.config import ROOT
from balatro_horizons.harness.transport.openai import OpenAIResponsesRuntime

KEYED = {"OPENAI_API_KEY": FAKE_KEY}
PREFLIGHT_READS = {"list", "ssh_key", "firewall", "sizes"}
MODEL = EpisodeChoice("luna6", LUNA, True, 1.0, 5.0)
MODEL_RUN = ModelRun(agent="luna6", model="gpt-6-luna", max_episode_cost_usd=1.0,
                     max_batch_cost_usd=5.0)
WORKER_SCRIPT = "/var/lib/bh-worker/worker.py"
COUNT_PATH = "/v1/responses/input_tokens"
LUNA_TEXT = (ROOT / LUNA).read_text()


@pytest.fixture(autouse=True)
def unix_sockets(monkeypatch):
    allow_unix_sockets(monkeypatch)


@pytest.fixture
def play(tmp_path):
    return Cloud(tmp_path / "cloud")


@pytest.fixture
def upstream():
    return Provider()


@pytest.fixture
def make_links(play, upstream):
    """The model links a launch's process holds, with the key in its environment and the
    fake provider behind each proxy. Any proxy and tunnel still running stop afterwards."""
    made = []

    def make(environ=KEYED, cloud=None):
        cloud = cloud or play
        links = ModelLinks(cloud.root, cloud.transport,
                           AccessSettings.model_validate(cloud.access_file()), environ=environ,
                           upstream=httpx.Client(transport=httpx.MockTransport(upstream)))
        made.append(links)
        return links

    yield make
    for links in made:
        links.close_all()


@pytest.fixture
def links(make_links):
    return make_links()


def model(**changes):
    return dataclasses.replace(MODEL, **changes)


def luna_with(old, new):
    assert old in LUNA_TEXT
    return LUNA_TEXT.replace(old, new).encode()


def calls_for(play, step):
    return [call for call in play.transport.calls if call[0] == step]


def started(play, controller, choice=MODEL):
    """Launch r1 with `choice` and tick until its worker reports the episode started."""
    assert controller.launch("r1", choice=choice)["outcome"] == "launched"
    for _ in range(5):
        controller.tick()
        if play.ledger.get("r1").state != "provisioning":
            break
    assert play.ledger.get("r1").state == "running"
    return controller


def left_files(play):
    """The files a refused launch may leave: none of the run's."""
    return {path.name for path in play.root.rglob("*") if path.is_file()
            and "certified" not in path.parts and path.name != "selected.json"}


def run_status(play):
    (run,) = status_report(Ledger(play.root), play.settings, play.clock())["runs"]
    return run


def luna_request():
    config = luna_config(ROOT / "absent")
    return harness_body(config.models["luna6"], paid(config.budgets))


def test_a_model_launch_records_its_agent_model_caps_and_config_and_never_its_key_or_token(
        play, links, upstream):
    controller = play.controller(models=links)
    assert controller.launch("r1", choice=MODEL)["outcome"] == "launched"
    record = play.ledger.get("r1")
    assert (record.config, record.model_run) == (LUNA, MODEL_RUN)
    # Only this process holds the key and the run's token. Nothing went upstream, and the
    # proxy's spend file waits for the install.
    assert links.holds("r1") and upstream.requests == []
    saved = (play.root / "runs" / "r1.json").read_text()
    assert FAKE_KEY not in saved and links.token("r1") not in saved
    assert not spend_path(play.root, "r1").exists()


def linked_config(play, upstream, make_links):
    """The named config is a link in the packed checkout."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, data in HEAD_FILES.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        member = tarfile.TarInfo("configs/linked.yaml")
        member.type, member.linkname = tarfile.SYMTYPE, "gpt6-luna-smoke.yaml"
        archive.addfile(member)
    play.git.archive = stream.getvalue()
    return play.controller(models=make_links())


def packing(files):
    """The checkout packs `files` beside its own."""

    def arrange(play, upstream, make_links):
        play.git.archive = packed(HEAD_FILES | files)
        return play.controller(models=make_links())

    return arrange


def keyed(play, upstream, make_links):
    return play.controller(models=make_links())


def keyless(environ):
    return lambda play, upstream, make_links: play.controller(models=make_links(environ))


def unlinked(play, upstream, make_links):
    return play.controller()




def luna_without_a_window(effort):
    """Luna as a config may name it without its window and long-context tier, as a model
    saved from the dashboard is."""
    return f"""environment:
  stake: WHITE
models:
  luna6:
    provider: openai
    model: gpt-6-luna
    input_usd_per_million: 0.10
    cached_input_usd_per_million: 0.01
    cache_write_input_usd_per_million: 0.125
    output_usd_per_million: 0.50
    pricing_date: "2026-12-04"
    settings:
      reasoning_effort: {effort}
""".encode()


ANTHROPIC = b"""environment:
  stake: WHITE
models:
  luna6:
    provider: anthropic
    model: stand-in
    input_usd_per_million: 1
    output_usd_per_million: 5
    pricing_date: "2026-12-04"
"""
REFUSALS = {
    "not-paid": (keyed, model(allow_paid=False), "MODEL_RUN_NOT_PAID"),
    "no-episode-cap": (keyed, model(max_episode_cost_usd=None), "MODEL_RUN_NOT_PAID"),
    "no-batch-cap": (keyed, model(max_batch_cost_usd=None), "MODEL_RUN_NOT_PAID"),
    "batch-below-episode": (keyed, model(max_batch_cost_usd=0.5), "MODEL_RUN_NOT_PAID"),
    "heuristic-paid": (keyed, EpisodeChoice(allow_paid=True), "MODEL_RUN_NOT_PAID"),
    "heuristic-capped": (keyed, EpisodeChoice(max_episode_cost_usd=1.0, max_batch_cost_usd=5.0),
                         "MODEL_RUN_NOT_PAID"),
    "zero-cap": (keyed, model(max_episode_cost_usd=0.0), "PAID_EXECUTION_NOT_AUTHORIZED"),
    "infinite-caps": (keyed, model(max_episode_cost_usd=math.inf, max_batch_cost_usd=math.inf),
                      "PAID_EXECUTION_NOT_AUTHORIZED"),
    "nan-cap": (keyed, model(max_episode_cost_usd=math.nan), "PAID_EXECUTION_NOT_AUTHORIZED"),
    "cap-over-the-limit": (keyed, model(max_batch_cost_usd=2e6),
                           "PAID_EXECUTION_NOT_AUTHORIZED"),
    "unknown-agent": (keyed, model(agent="luna7"), "MODEL_AGENT_UNKNOWN"),
    "agent-not-a-name": (keyed, model(agent="luna6;true"), "MODEL_AGENT_UNKNOWN"),
    "not-openai": (packing({"configs/other.yaml": ANTHROPIC}),
                   model(config="configs/other.yaml"), "MODEL_AGENT_UNKNOWN"),
    "parent-path": (keyed, model(config="../configs/gpt6-luna-smoke.yaml"),
                    "CONFIG_OUTSIDE_HARNESS"),
    "absolute-path": (keyed, model(config="/etc/hosts"), "CONFIG_OUTSIDE_HARNESS"),
    "hidden-path": (keyed, model(config=".git/config"), "CONFIG_OUTSIDE_HARNESS"),
    "not-in-the-harness": (keyed, model(config="configs/missing.yaml"),
                           "CONFIG_OUTSIDE_HARNESS"),
    "a-link": (linked_config, model(config="configs/linked.yaml"), "CONFIG_OUTSIDE_HARNESS"),
    "oversized": (packing({"configs/big.yaml": b"#" * (1 << 20) + b"\n"}),
                  model(config="configs/big.yaml"), "CONFIG_OUTSIDE_HARNESS"),
    "heuristic-outside": (keyed, EpisodeChoice(config="../smoke.yaml"),
                          "CONFIG_OUTSIDE_HARNESS"),
    "not-yaml": (packing({"configs/other.yaml": b"models: [unclosed\n"}),
                 model(config="configs/other.yaml"), "CONFIG_INVALID"),
    "not-a-config": (packing({"configs/other.yaml": b"budgets: 7\n"}),
                     model(config="configs/other.yaml"), "CONFIG_INVALID"),
    "uncapped-config": (packing({"configs/other.yaml": luna_with(
        "max_episode_cost_usd: 1", "max_episode_cost_usd: uncapped")}),
                        model(config="configs/other.yaml"), "CONFIG_INVALID"),
    "no-key": (keyless({}), MODEL, "MODEL_KEY_MISSING"),
    "empty-key": (keyless({"OPENAI_API_KEY": ""}), MODEL, "MODEL_KEY_MISSING"),
    "no-links": (unlinked, MODEL, "MODEL_KEY_MISSING"),
    "cap-below-the-harness-reservation": (keyed, model(max_episode_cost_usd=0.01),
                                          "EPISODE_CAP_BELOW_RESERVATION"),
    "cap-below-the-ceiling": (keyed, model(max_episode_cost_usd=0.287075),
                              "EPISODE_CAP_BELOW_RESERVATION"),
    "no-ceiling": (packing({"configs/other.yaml": luna_without_a_window("medium")}),
                   model(config="configs/other.yaml"), "MODEL_REASONING_REPLAY_UNBOUNDED"),
    "another-deck": (packing({"configs/other.yaml": luna_with("  stake: WHITE",
                                                               "  deck: NOT_A_DECK\n  stake: WHITE")}),
                     model(config="configs/other.yaml"), "CERTIFICATE_CONFIGURATION_MISSING"),
    "another-stake": (packing({"configs/other.yaml": luna_with("stake: WHITE", "stake: NOT_A_STAKE")}),
                      model(config="configs/other.yaml"), "CERTIFICATE_CONFIGURATION_MISSING"),
}


@pytest.mark.parametrize(("arrange", "choice", "code"), REFUSALS.values(), ids=REFUSALS)
def test_a_launch_choice_that_cannot_run_is_refused_with_nothing_recorded_or_sent(
        play, upstream, make_links, arrange, choice, code):
    controller = arrange(play, upstream, make_links)
    calls = len(play.provider.calls)
    assert controller.launch("r1", choice=choice) == {"outcome": "refused", "run_id": "r1",
                                                      "reasons": [code]}
    # Nothing recorded, created or sent upstream: at most the preflight read the account.
    # The packed harness and any link are gone.
    assert play.ledger.get("r1") is None
    assert {call[0] for call in play.provider.calls[calls:]} <= PREFLIGHT_READS
    assert left_files(play) <= {"inventory.json", "ledger.lock"}
    assert upstream.requests == [] and not (play.root / "model").exists()
    if controller.models is not None:
        assert not controller.models.holds("r1")


def test_a_certify_run_takes_no_episode_choice(play, links):
    controller = play.controller(models=links)
    for choice in (MODEL, EpisodeChoice(config=LUNA)):
        assert controller.launch("r1", "certify", choice) == {
            "outcome": "refused", "run_id": "r1", "reasons": ["EPISODE_OPTIONS_NEED_PLAY"]}
    assert play.ledger.get("r1") is None and play.creates() == []


@pytest.mark.parametrize("extra", [0, 1], ids=["107-bytes", "108-bytes"])
def test_the_proxys_socket_path_must_fit_a_unix_socket(tmp_path, upstream, extra):
    # The socket's path is the ledger root and model/r1/proxy.sock, 20 bytes more.
    pad = 107 - 20 - len(os.fsencode(tmp_path)) - 1 + extra
    play = Cloud(tmp_path / ("p" * pad))
    assert len(os.fsencode(socket_path(play.root, "r1"))) == 107 + extra
    links = ModelLinks(play.root, play.transport,
                       AccessSettings.model_validate(play.access_file()), environ=KEYED,
                       upstream=httpx.Client(transport=httpx.MockTransport(upstream)))
    controller = play.controller(models=links)
    try:
        result = controller.launch("r1", choice=MODEL)
        if extra:
            assert result == {"outcome": "refused", "run_id": "r1",
                              "reasons": ["MODEL_SOCKET_PATH_TOO_LONG"]}
            assert play.ledger.get("r1") is None and play.creates() == []
        else:
            # The longest path binds: the install opens the proxy on it.
            assert result["outcome"] == "launched"
            controller.tick()
            assert socket_path(play.root, "r1").is_socket()
    finally:
        links.close_all()


PLAIN = luna_without_a_window("none")
ADMITTED = {
    "at-the-ceiling": ({}, model(max_episode_cost_usd=0.287076)),
    "reasoning-off-without-a-ceiling": ({"configs/plain.yaml": PLAIN},
                                        model(config="configs/plain.yaml")),
}


@pytest.mark.parametrize(("files", "choice"), ADMITTED.values(), ids=ADMITTED)
def test_an_episode_cap_at_the_ceiling_or_reasoning_off_without_one_is_launched(
        play, links, files, choice):
    play.git.archive = packed(HEAD_FILES | files)
    controller = play.controller(models=links)
    assert controller.launch("r1", choice=choice)["outcome"] == "launched"
    record = play.ledger.get("r1")
    assert record.config == choice.config
    assert record.model_run.max_episode_cost_usd == choice.max_episode_cost_usd


def test_a_heuristic_run_may_name_its_config_and_its_start_carries_it(play):
    play.git.archive = packed(HEAD_FILES | {"configs/other.yaml": HEAD_FILES[
        "configs/smoke.yaml"]})
    controller = started(play, play.controller(), EpisodeChoice(config="configs/other.yaml"))
    (start,) = calls_for(play, "start")
    command = shlex.split(start[1][-1])
    assert command[command.index("--certificate-sha256") + 2:command.index("--bundle-name")] == [
        "--config", "configs/other.yaml"]
    job = worker.parse_job(command[command.index(WORKER_SCRIPT) + 1:])
    assert (job.config, job.agent, job.max_episode_cost_usd) == (
        "configs/other.yaml", "heuristic", None)
    record = play.ledger.get("r1")
    assert (record.config, record.model_run) == ("configs/other.yaml", None)
    assert "push_token" not in play.transport.steps() and play.transport.tunnels == []
    assert "model" not in run_status(play)
    controller.cancel("r1", now=True)


def test_a_model_runs_install_pushes_its_token_on_stdin_then_opens_its_tunnel_and_starts(
        play, links, upstream):
    controller = play.controller(models=links)
    controller.launch("r1", choice=MODEL)
    controller.tick()
    steps = [*play.install_steps()[:-1], "push_token", "tunnel", "start"]
    assert play.transport.steps()[:len(steps)] == steps
    (push,) = calls_for(play, "push_token")
    token = push[2]
    assert re.fullmatch(rb"[0-9a-f]{64}", token) and token.decode() == links.token("r1")
    assert shlex.split(push[1][-1])[-1] == "/var/lib/bh-worker/model-token"
    # The token is only ever on that push's stdin.
    assert [call[0] for call in play.transport.calls
            if token.decode() in json.dumps(call[1])] == []
    # The tunnel: the probe's pinned options and host, no command, the worker's socket
    # forwarded to the proxy's, and an exit if the forward fails.
    probe = calls_for(play, "probe")[0][1]
    split = probe.index("--")
    proxy_socket = socket_path(play.root, "r1")
    assert [tunnel.argv for tunnel in play.transport.tunnels] == [[
        "ssh", *probe[1:split], "-N", "-o", "ExitOnForwardFailure=yes",
        "-R", f"/var/lib/bh-worker/model.sock:{proxy_socket}", "--", probe[split + 1]]]
    # The proxy listens there, owner-only, over its fresh spend file.
    assert stat.S_ISSOCK(proxy_socket.lstat().st_mode)
    assert stat.S_IMODE(proxy_socket.lstat().st_mode) == 0o600
    assert stat.S_IMODE(proxy_socket.parent.stat().st_mode) == 0o700
    spend = read_spend(spend_path(play.root, "r1"))
    assert (spend.run_id, spend.model, spend.cap_micro_usd, spend.attempts, spend.final) == (
        "r1", "gpt-6-luna", 1_000_000, {}, False)
    assert upstream.requests == []
    (start,) = calls_for(play, "start")
    command = shlex.split(start[1][-1])
    assert command[command.index("--certificate-sha256") + 2:command.index("--bundle-name")] == [
        "--config", LUNA, "--agent", "luna6", "--max-episode-cost-usd", "1.0",
        "--max-batch-cost-usd", "5.0"]
    job = worker.parse_job(command[command.index(WORKER_SCRIPT) + 1:])
    assert (job.config, job.agent, job.max_episode_cost_usd, job.max_batch_cost_usd) == (
        LUNA, "luna6", 1.0, 5.0)


def no_tunnel(play):
    def refuse(argv):
        raise OSError("ssh could not start")

    play.transport.start = refuse


def blocked_model_folder(play):
    play.root.mkdir(parents=True, exist_ok=True)
    (play.root / "model").write_text("in the way\n")


@pytest.mark.parametrize("arrange", [no_tunnel, blocked_model_folder],
                         ids=["tunnel-cannot-start", "proxy-cannot-start"])
def test_a_link_that_cannot_open_stops_the_run_before_its_worker_starts(play, links, arrange):
    arrange(play)
    controller = play.controller(models=links)
    controller.launch("r1", choice=MODEL)
    controller.tick()
    play.assert_torn_down("r1", "model_link_unavailable")
    assert "start" not in play.transport.steps() and play.transport.tunnels == []
    assert not links.holds("r1") and not socket_path(play.root, "r1").exists()


@pytest.mark.parametrize("models", ["none", "others"])
def test_only_the_process_that_recorded_a_model_run_can_start_its_worker(play, links,
                                                                         make_links, models):
    play.provider.boot = False
    play.controller(models=links).launch("r1", choice=MODEL)
    play.provider.boot = True
    other = play.restarted(models=None if models == "none" else make_links())
    other.tick()
    play.assert_torn_down("r1", "model_link_unavailable")
    assert [step for step in play.transport.steps() if step in ("push_token", "tunnel",
                                                                 "start")] == []


def test_a_tunnel_that_exits_is_noted_and_the_run_ends_as_its_worker_reports(play, links):
    controller = started(play, play.controller(models=links))
    assert len(play.transport.tunnels) == 1
    (tunnel,) = play.transport.tunnels
    tunnel.returncode = 255
    controller.tick()
    record = play.ledger.get("r1")
    assert (record.state, record.model_link) == ("running", "lost")
    assert run_status(play)["model"]["link"] == "lost"
    # Its next model request fails, so its worker reports the episode failed.
    play.channel.reports["r1"] = WorkerReport(failure="worker_failed:episode")
    controller.tick()
    record = play.assert_torn_down("r1", "worker_failed:episode")
    assert record.model_link == "lost" and tunnel.signals == [] and record.model_spend.final


def finished(play, controller):
    started(play, controller)
    play.channel.finish("r1")
    controller.tick()
    return play.finished_reason


def worker_failed(play, controller):
    started(play, controller)
    play.channel.reports["r1"] = WorkerReport(failure="worker_failed:episode")
    controller.tick()
    return "worker_failed:episode"


def heartbeat_lost(play, controller):
    started(play, controller)
    play.clock.advance(play.settings.heartbeat_grace_seconds + 1)
    controller.tick()
    return "heartbeat_lost"


def deadline(play, controller):
    started(play, controller)
    play.clock.advance(2 * 3600)
    controller.tick()
    return "deadline"


def cancelled(play, controller):
    started(play, controller)
    controller.cancel("r1")
    controller.tick()
    return "cancelled"


def cancelled_now(play, controller):
    started(play, controller)
    controller.cancel("r1", now=True)
    return "cancelled"


def controller_error(play, controller):
    started(play, controller)

    def broken(run_id, timeout):
        raise RuntimeError("channel exploded")

    play.channel.report = broken
    with pytest.raises(RuntimeError):
        controller.supervise()
    return "controller_error"


def cancelled_elsewhere(play, controller):
    """`bh cloud cancel` runs in a process of its own, which holds no link; the launch's
    process stops the link at its next tick."""
    started(play, controller)
    play.restarted().cancel("r1", now=True)
    controller.tick()
    return "cancelled"


def start_failed(play, controller):
    play.transport.failures["start"] = "failed"
    controller.launch("r1", choice=MODEL)
    controller.tick()
    return "ssh_failed:start"


TEARDOWNS = [finished, worker_failed, heartbeat_lost, deadline, cancelled, cancelled_now,
             controller_error, cancelled_elsewhere, start_failed]


@pytest.mark.parametrize("path", TEARDOWNS, ids=[path.__name__ for path in TEARDOWNS])
def test_every_teardown_path_stops_the_proxy_then_the_tunnel_and_keeps_the_final_spend(
        play, links, path):
    reason = path(play, play.controller(models=links))
    record = play.assert_torn_down("r1", reason)
    assert [tunnel.signals for tunnel in play.transport.tunnels] == [["terminate"]]
    assert not links.holds("r1") and not socket_path(play.root, "r1").exists()
    spend = read_spend(spend_path(play.root, "r1"))
    assert spend.final and record.model_spend == totals(spend)


def create_failed(play, controller):
    play.provider.fail_create = True
    controller.launch("r1", choice=MODEL)
    return "create_failed"


def boot_failed(play, controller):
    play.provider.boot = False
    controller.launch("r1", choice=MODEL)
    controller.tick()
    play.clock.advance(301)
    controller.tick()
    return "boot_failed"


@pytest.mark.parametrize("path", [create_failed, boot_failed],
                         ids=["create-failed", "boot-failed"])
def test_a_run_that_ends_before_its_link_opens_drops_its_key_and_token(play, links, path):
    reason = path(play, play.controller(models=links))
    record = play.assert_torn_down("r1", reason)
    # The run keeps its model, though it never ran.
    assert record.model_run == MODEL_RUN
    assert not links.holds("r1") and play.transport.tunnels == []
    assert record.model_spend is None and not spend_path(play.root, "r1").exists()


def crashed(links):
    """The launch's process dies: each proxy stops serving and writes nothing more, and the
    key, the token and the links go with the process."""
    for link in links.links.values():
        link.proxy._listener.close()
        link.proxy.book._write = lambda: None
    links.links.clear()
    links.prepared.clear()


# r1's spend once its one open attempt, reserved at 16,397 micro-dollars, is exposure.
SEALED = ModelSpend(cap_usd=1.0, measured_usd=0, exposure_usd=0.016397, open_usd=0,
                    paid_calls=1, count_calls=0, final=True)


def died_with_an_attempt_open(play, links):
    """r1's launch's process records an attempt as dispatched, then dies without closing its
    links: the spend file stays as the dead proxy left it, open, with no proxy running."""
    started(play, play.controller(models=links))
    assert play.ledger.get("r1").model_run == MODEL_RUN
    book = links.links["r1"].proxy.book
    book.admit("a" * 32, 16_397)
    book.dispatched("a" * 32)
    crashed(links)
    spend = read_spend(spend_path(play.root, "r1"))
    assert not spend.final and spend.attempts["a" * 32].state == "dispatched"


def assert_sealed(play):
    """r1's spend file is final with its open attempt as exposure at its whole reservation,
    and the record and the status hold the file's totals."""
    spend = read_spend(spend_path(play.root, "r1"))
    assert spend.final and spend.attempts["a" * 32].state == "exposure"
    assert play.ledger.get("r1").model_spend == totals(spend) == SEALED
    assert run_status(play)["model"]["spend"] == SEALED.model_dump(mode="json")


def test_after_a_restart_the_teardown_finalizes_the_spend_file_and_keeps_it_on_the_record(
        play, links, make_links, upstream):
    died_with_an_attempt_open(play, links)
    restarted = play.restarted(models=make_links())
    restarted.recover()
    # The restarted process never starts the run's proxy or tunnel again.
    assert play.ledger.get("r1").model_link == "lost" and len(play.transport.tunnels) == 1
    restarted.cancel("r1", now=True)
    play.assert_torn_down("r1", "cancelled")
    assert_sealed(play)
    assert upstream.requests == []


class Watched(Ledger):
    """A command's ledger, which notes how many provider calls had been made by the time
    anything took the controller lock."""

    def __init__(self, root, provider):
        super().__init__(root)
        self.provider, self.calls_at_lock = provider, None

    def controller_lock(self):
        self.calls_at_lock = len(self.provider.calls)
        return super().controller_lock()


def elsewhere(play, monkeypatch, capsys, command):
    """`bh cloud reconcile`, or `bh cloud cancel r1`, with the provider flag, as a process of
    its own runs it: with no links, on the test's clock. Its exit status, its output, and
    its ledger."""
    clocked = {"clock": play.clock, "sleep": play.clock.advance}
    monkeypatch.setattr(cloud_cli, "reconcile",
                        functools.partial(reconcile, **clocked, wait_seconds=0))
    monkeypatch.setattr(cloud_cli, "Controller", functools.partial(Controller, **clocked))
    ledger = Watched(play.root, play.provider)
    status = cloud_cli.OPERATIONS[command](argparse.Namespace(run_id="r1"), ledger,
                                           play.settings, play.provider)
    return status, json.loads(capsys.readouterr().out), ledger


@pytest.mark.parametrize(("command", "reason"), [("reconcile", "deadline"),
                                                 ("cancel", "cancelled")])
def test_a_command_that_tears_down_a_dead_launchs_run_then_seals_its_spend(
        play, links, upstream, monkeypatch, capsys, command, reason):
    died_with_an_attempt_open(play, links)
    # The reconciler tears down only a run past its deadline.
    play.clock.advance(2 * 3600)
    status, result, ledger = elsewhere(play, monkeypatch, capsys, command)
    play.assert_torn_down("r1", reason)
    assert_sealed(play)
    assert status == 0 and result.get("model_spend") == {"sealed": ["r1"], "unsealed": []}
    # The seal adds no provider call, and nothing goes upstream.
    assert ledger.calls_at_lock == len(play.provider.calls)
    assert upstream.requests == []


def test_a_new_controllers_recovery_seals_a_torn_down_runs_open_spend_once(
        play, links, make_links, upstream):
    died_with_an_attempt_open(play, links)
    play.clock.advance(2 * 3600)
    # The reconciler's own pass, which seals nothing, tears the run down.
    play.reconcile()
    play.assert_torn_down("r1", "deadline")
    restarted = play.restarted(models=make_links())
    restarted.recover()
    assert_sealed(play)
    files = (spend_path(play.root, "r1"), play.root / "runs" / "r1.json")
    sealed = [(os.stat(path).st_ino, os.stat(path).st_mtime_ns, path.read_bytes())
              for path in files]
    restarted.recover()
    assert [(os.stat(path).st_ino, os.stat(path).st_mtime_ns, path.read_bytes())
            for path in files] == sealed
    assert upstream.requests == []


def test_a_command_that_finds_a_controller_skips_the_seal_and_that_controllers_tick_seals(
        play, links, make_links, monkeypatch, capsys):
    died_with_an_attempt_open(play, links)
    path = spend_path(play.root, "r1")
    written = path.read_bytes()
    play.clock.advance(2 * 3600)
    holder = play.restarted(models=make_links())
    with play.ledger.controller_lock():
        status, result, _ = elsewhere(play, monkeypatch, capsys, "reconcile")
        assert status == 0 and result.get("model_spend") == {"skipped": "CONTROLLER_BUSY"}
        play.assert_torn_down("r1", "deadline")
        assert path.read_bytes() == written and play.ledger.get("r1").model_spend is None
        holder.tick()
    assert_sealed(play)


def test_a_supervised_run_with_no_link_in_this_process_is_never_sealed(
        play, links, make_links, monkeypatch, capsys):
    died_with_an_attempt_open(play, links)
    path = spend_path(play.root, "r1")
    written = path.read_bytes()
    play.restarted(models=make_links()).tick()
    elsewhere(play, monkeypatch, capsys, "reconcile")
    record = play.ledger.get("r1")
    assert (record.state, record.model_spend) == ("running", None)
    assert path.read_bytes() == written


def test_a_spend_write_that_fails_during_the_fence_stops_neither_the_fence_nor_the_teardown(
        play, links, upstream):
    controller = started(play, play.controller(models=links))
    link = links.links["r1"]
    book = link.proxy.book
    book.admit("a" * 32, 16_397)
    write, writes = book._write, []

    def full_once():
        """The disk is full for the fence's first write, the one that releases r1's
        reserved attempt, and has room again after it."""
        writes.append((book.spend.attempts["a" * 32].state, book.spend.final))
        if len(writes) == 1:
            raise OSError("No space left on device")
        write()

    book._write = full_once
    controller.cancel("r1", now=True)
    # The release never reached the file, yet the proxy still took its final snapshot,
    # which holds the release, and still closed its listener and its socket.
    assert writes == [("released", False), ("released", True)]
    spend = read_spend(spend_path(play.root, "r1"))
    assert spend.final and spend.attempts["a" * 32].state == "released"
    assert link.proxy._listener.fileno() == -1 and not socket_path(play.root, "r1").exists()
    # The tunnel stopped and the teardown went on. The teardown's hook kept no spend on
    # the record, since the proxy's stop raised the write's error.
    assert [tunnel.signals for tunnel in play.transport.tunnels] == [["terminate"]]
    record = play.assert_torn_down("r1", "cancelled")
    assert not links.holds("r1") and record.model_spend is None
    # The next tick seals the run, and nothing went upstream.
    controller.tick()
    assert play.ledger.get("r1").model_spend == totals(spend)
    assert upstream.requests == []


def test_the_status_shows_measured_spend_and_exposure_apart_from_the_file_then_the_record(
        play, links, upstream):
    controller = started(play, play.controller(models=links))
    # Before any request, the proxy's fresh file.
    assert run_status(play).get("model") == {
        "agent": "luna6", "model": "gpt-6-luna", "cap_usd": 1.0, "link": None,
        "spend": {"cap_usd": 1.0, "measured_usd": 0.0, "exposure_usd": 0.0, "open_usd": 0.0,
                  "paid_calls": 0, "count_calls": 0, "refusals": {},
                  "reservation_exceeded": False, "final": False}}
    proxy_socket, token = socket_path(play.root, "r1"), links.token("r1")
    assert post_to(proxy_socket, luna_request(), token=token).status_code == 200
    # The next dispatch loses its connection mid-read: the whole reservation is held.
    upstream.replies = [httpx.ReadError("connection lost")]
    assert code_of(post_to(proxy_socket, luna_request(), token=token)) == (
        502, {"code": "MODEL_UPSTREAM_LOST"})
    spend = {"cap_usd": 1.0, "measured_usd": 200 / 1e6, "exposure_usd": 16_397 / 1e6,
             "open_usd": 0.0, "paid_calls": 2, "count_calls": 2,
             "refusals": {"MODEL_UPSTREAM_LOST": 1}, "reservation_exceeded": False,
             "final": False}
    assert run_status(play).get("model") == {"agent": "luna6", "model": "gpt-6-luna",
                                             "cap_usd": 1.0, "link": None, "spend": spend}
    controller.cancel("r1", now=True)
    assert run_status(play)["model"]["spend"] == spend | {"final": True}
    assert play.ledger.get("r1").model_spend.final


@pytest.mark.parametrize(("code", "status", "outcome"), [
    ("MODEL_RUN_CAP", 0, "BUDGET_EXHAUSTED"),
    ("MODEL_RUN_CLOSED", 1, "INFRASTRUCTURE_FAILURE")],
    ids=["cap-ends-budget-exhausted-exit-0", "closed-ends-infrastructure-failure-exit-1"])
def test_a_proxy_cap_refusal_ends_the_episode_budget_exhausted_and_any_other_a_failure(
        tmp_path, monkeypatch, capsys, code, status, outcome):
    proxy_socket = tmp_path / "proxy.sock"
    server = stand_in_proxy(proxy_socket, 403, code)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_TOKEN)
    monkeypatch.setenv("BH_MODEL_PROXY_SOCKET", str(proxy_socket))
    try:
        exit_status = main(["--data-dir", str(tmp_path / "store"), "run",
                            "--config", str(ROOT / LUNA), "--agent", "luna6", "--allow-paid",
                            "--max-episode-cost-usd", "1", "--max-batch-cost-usd", "5",
                            "--offline"])
    finally:
        server.shutdown()
        server.server_close()
    result = json.loads(capsys.readouterr().out)
    assert (exit_status, result["outcome"], result["reason"]) == (status, outcome, code)


class Droplet:
    """The worker's side of a model run, in this process: its layout under `root` with the
    token the install pushed, the tunnel's far end as a link to the proxy's socket, and its
    episode `bh run` offline, with the harness's configs read from this checkout."""

    def __init__(self, root, play, monkeypatch):
        (start,) = calls_for(play, "start")
        command = shlex.split(start[1][-1])
        self.layout = worker.Layout(worker=root / "worker", home=root / "player",
                                    display_socket=root / "X99", owner=os.getuid())
        self.layout.worker.mkdir(parents=True, mode=0o700)
        (push,) = calls_for(play, "push_token")
        token_file = self.layout.worker / episode.TOKEN_NAME
        token_file.write_bytes(push[2])
        token_file.chmod(0o600)
        os.link(socket_path(play.root, "r1"), self.layout.worker / episode.SOCKET_NAME)
        self.runner = worker.Worker(self, self.layout)
        self.runner.job = worker.parse_job(command[command.index(WORKER_SCRIPT) + 1:])
        self.runner.pins = PINS
        self.stages = episode.KindStages(self.runner, worker,
                                         harness_setup.HarnessSetup(self.runner, worker))
        self.monkeypatch = monkeypatch
        self.watched = []

    def watch(self, argv, *, env, cwd, beat):
        self.watched.append((list(argv), dict(env), cwd))
        arguments = list(argv[1:])
        config = arguments.index("--config") + 1
        arguments[config] = str(ROOT / os.path.relpath(arguments[config], cwd))
        for name in ("OPENAI_API_KEY", "BH_MODEL_PROXY_SOCKET"):
            self.monkeypatch.setenv(name, env[name])
        beat()
        return main([*arguments, "--offline"])

    def run(self):
        """The model link's check, the episode and the pack; the episode stage's failure,
        if it failed, and the archive."""
        self.stages.model_link()
        failure = None
        try:
            self.stages.episode()
        except worker.StageFailed as failed:
            failure = str(failed)
        assert self.stages.pack() is None
        return failure, (self.layout.worker / harness_setup.EVIDENCE_NAME).read_bytes()


def test_a_model_run_whose_proxy_cap_trips_ends_episode_incomplete_after_its_import(
        play, links, upstream, tmp_path, monkeypatch, capsys):
    # Each response costs 3,100 micro-dollars. Each request that sends reasoning back holds
    # the ceiling, 287,076: the third such request doesn't fit under the 0.3 cap.
    upstream.reply = model_reply(usage={
        "input_tokens": 30_000, "output_tokens": 200,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 150}})
    controller = started(play, play.controller(models=links, channel=None),
                         model(max_episode_cost_usd=0.3))
    assert play.transport.steps().count("push_token") == 1
    droplet = Droplet(tmp_path / "droplet", play, monkeypatch)
    failure, archive = droplet.run()
    result = json.loads(capsys.readouterr().out)
    assert (failure, result["outcome"], result["reason"]) == (
        None, "BUDGET_EXHAUSTED", "MODEL_RUN_CAP")
    spend = read_spend(spend_path(play.root, "r1"))
    assert (spend.refusals, spend.upstream_calls["paid"]) == ({"MODEL_RUN_CAP": 1}, 5)
    play.transport.evidence = archive
    play.transport.statuses = [worker_status("finished", beats=2, evidence=archive)]
    controller.tick()
    # The teardown comes before the import, and the spend is final by then.
    torn = play.assert_torn_down("r1", "import_pending")
    assert torn.store_import is None
    assert torn.model_spend.final and torn.model_spend.measured_usd == 5 * 3_100 / 1e6
    controller.supervise()
    record = play.assert_torn_down("r1", "episode_incomplete")
    assert (record.store_import, record.episode_summary.outcome) == (
        "imported", "BUDGET_EXHAUSTED")
    assert [(entry.state, entry.reason) for entry in record.history[-2:]] == [
        ("torn_down", "import_pending"), ("torn_down", "episode_incomplete")]
    assert record.model_spend == torn.model_spend


def test_a_model_run_whose_proxy_closed_admission_ends_worker_failed_at_its_episode(
        play, links, upstream, tmp_path, monkeypatch, capsys):
    upstream.reply = model_reply()

    def closing(request):
        # The proxy's own count for the first paid request: admission closes meanwhile.
        links.links["r1"].proxy.book.close()
        return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 100})

    upstream.counts = [100, closing]
    controller = started(play, play.controller(models=links, channel=None))
    assert play.transport.steps().count("push_token") == 1
    droplet = Droplet(tmp_path / "droplet", play, monkeypatch)
    failure, archive = droplet.run()
    result = json.loads(capsys.readouterr().out)
    assert (failure, result["outcome"]) == ("bh run exit 1", "INFRASTRUCTURE_FAILURE")
    spend = read_spend(spend_path(play.root, "r1"))
    assert (spend.refusals, spend.upstream_calls["paid"]) == ({"MODEL_RUN_CLOSED": 1}, 0)
    play.transport.evidence = archive
    play.transport.statuses = [worker_status("failed", reason="bh run exit 1", beats=2,
                                             evidence=archive)]
    controller.tick()
    # The teardown comes before the import, and the spend is final by then.
    torn = play.assert_torn_down("r1", "worker_failed:episode")
    assert torn.store_import is None and torn.model_spend.final
    controller.supervise()
    # The reason was final at the teardown: the import keeps it and adds no history.
    record = play.assert_torn_down("r1", "worker_failed:episode")
    assert (record.store_import, record.episode_summary.outcome) == (
        "imported", "INFRASTRUCTURE_FAILURE")
    assert record.history == torn.history and record.model_spend == torn.model_spend


class WorkerBeside(FakeTransport):
    """The fake transport with the worker beside it: at its first status read after the
    start, the worker sends a count and a paid request through the proxy's socket with the
    token the install pushed, then a paid one with a token of its own."""

    def __init__(self, root):
        super().__init__()
        self.socket = socket_path(root, "r1")
        self.answers = None
        self.statuses = [worker_status(beats=1),
                         worker_status("finished", beats=2, evidence=EPISODE_ARCHIVE)]

    def run(self, argv, *, stdin=None, stdout=None, timeout):
        if (self.answers is None and argv[0] == "ssh" and "start" in self.steps()
                and step_of(argv[-1], stdin) == "status"):
            (push,) = [call for call in self.calls if call[0] == "push_token"]
            token, body = push[2].decode(), luna_request()
            self.answers = [
                code_of(post_to(self.socket, OpenAIResponsesRuntime.count_payload(body),
                                path=COUNT_PATH, token=token)),
                post_to(self.socket, body, token=token).status_code,
                code_of(post_to(self.socket, body, token="0" * 64))]
        return super().run(argv, stdin=stdin, stdout=stdout, timeout=timeout)


def contents(path):
    """A file's bytes, and a gzipped file's unpacked bytes too."""
    data = path.read_bytes()
    return data + (gzip.decompress(data) if data[:2] == b"\x1f\x8b" else b"")


def test_the_key_and_token_appear_nowhere_a_model_launch_writes_pushes_or_prints(
        tmp_path, monkeypatch, capsys, upstream):
    settings = cloud_settings(heartbeat_grace_seconds=1, poll_seconds=0.05,
                              max_run_hours=0.001, cleanup_verify_seconds=2,
                              retry_base_seconds=0.1, retry_max_seconds=0.5)
    config = tmp_path / "cloud.yaml"
    config.write_text(json.dumps(settings.model_dump()))
    provider = FakeProvider()
    admit_preflight(provider, settings)
    access = tmp_path / "cloud-access.yaml"
    access.write_text(json.dumps(Cloud(tmp_path / "operator").access_file()))
    transport = WorkerBeside(tmp_path / "cloud")
    git = FakeGit()
    monkeypatch.setattr(cloud_cli, "OpenSsh", lambda: transport)
    monkeypatch.setattr(cloud_cli, "Controller", lambda *arguments, **wiring: Controller(
        *arguments, **wiring, checkout=Checkout(tmp_path / "checkout", run=git)))
    monkeypatch.setattr(cloud_cli, "ModelLinks", lambda *arguments: ModelLinks(
        *arguments, environ=KEYED,
        upstream=httpx.Client(transport=httpx.MockTransport(upstream))))
    seed_certificate(tmp_path / "cloud")
    try:
        args = build_parser().parse_args([
            "cloud", "launch", "r1", "--agent", "luna6", "--config", LUNA, "--allow-paid",
            "--max-episode-cost-usd", "1", "--max-batch-cost-usd", "5",
            "--access-config", str(access), "--data-dir", str(tmp_path),
            "--cloud-config", str(config)])
    except SystemExit as refused:
        args = refused.code
    # The launch is called as `bh cloud launch` calls it, without the provider flag.
    assert isinstance(args, argparse.Namespace) and not args.allow_provider_calls
    ledger = Ledger(tmp_path / "cloud")
    assert cloud_cli.launch_command(args, ledger, load_settings(config), provider) == 0
    printed = capsys.readouterr()
    first, _, rest = printed.out.partition("\n")
    assert json.loads(first)["outcome"] == "launched"
    (run,) = json.loads(rest)["runs"]
    assert transport.answers == [
        (200, {"object": "response.input_tokens", "input_tokens": 100}), 200,
        (401, {"code": "MODEL_TOKEN_REFUSED"})]
    assert run["model"]["spend"] == {
        "cap_usd": 1.0, "measured_usd": 200 / 1e6, "exposure_usd": 0.0, "open_usd": 0.0,
        "paid_calls": 1, "count_calls": 2, "refusals": {"MODEL_TOKEN_REFUSED": 1},
        "reservation_exceeded": False, "final": True}
    # The launch tears the run down with its import pending, then imports its store: the
    # run ends as its import finds the episode.
    record = ledger.get("r1")
    assert record.teardown_reason == "succeeded"
    assert [(entry.state, entry.reason) for entry in record.history[-2:]] == [
        ("torn_down", "import_pending"), ("torn_down", "succeeded")]
    (push,) = [call for call in transport.calls if call[0] == "push_token"]
    token = push[2]
    # The key went upstream, in place of the token, and nowhere else.
    assert {request.headers["authorization"] for request in upstream.requests} == {
        "Bearer " + FAKE_KEY}
    secrets = (FAKE_KEY.encode(), token)
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    written = {str(path): contents(path) for path in files}
    argvs = [json.dumps(call[1]) for call in transport.calls]
    stdins = [call[2] if isinstance(call[2], bytes) else contents(call[2])
              for call in transport.calls if call[2] is not None
              and call[0] != "push_token" and (isinstance(call[2], bytes) or call[2].exists())]
    sent = [printed.out, printed.err, json.dumps(provider.calls, default=str),
            json.dumps(git.commands), *argvs]
    found = [name for name, data in written.items() if any(s in data for s in secrets)]
    found += [text for text in sent if any(s.decode() in text for s in secrets)]
    found += [data for data in stdins if any(s in data for s in secrets)]
    assert FAKE_KEY.encode() not in token and found == []
    with capsys.disabled():
        print(f"\nleak scan: {len(files)} files, {len(argvs)} argument lists, "
              f"{len(stdins)} pushes, {len(printed.out) + len(printed.err)} characters "
              f"printed, the provider's and git's calls: key and token in none")

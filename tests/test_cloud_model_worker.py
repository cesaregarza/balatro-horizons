"""A model run's play job on a fake machine: the job's episode options, the model link's
checks of the tunnel's socket and the pushed token, and the episode's command and
environment. The worker runs as its unit runs it, from its arguments, with the fake
machine's episode; the socket is a real one under the test's directory, and nothing
connects to it.
"""

import json
import os
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from worker_support import PINS, Clock, FakeMachine, job_arguments, layout_in, set_up

from balatro_horizons.cloud.ledger import WorkerStatus
from balatro_horizons.cloud.worker import worker

TOKEN = "5e" * 32
LUNA = "configs/gpt6-luna-smoke.yaml"
CAPS = ["--max-episode-cost-usd", "0.3", "--max-batch-cost-usd", "5.0"]
MODEL_EPISODE = ["--config", LUNA, "--agent", "luna6", *CAPS]
PLAY_STAGES = ["packages", "dependencies", "reset", "bundle", "harness", "user", "display",
               "lock", "certificate"]


@pytest.fixture
def layout(tmp_path):
    layout = layout_in(tmp_path)
    # The worker runs as root on the Droplet; here, as the test's user.
    layout.owner = os.getuid()
    return layout


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


@pytest.fixture
def linked(layout):
    """The tunnel's socket, owner-only as sshd binds it, and the pushed token."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)
    try:
        listener.bind(str(layout.game_dir / "model.sock"))
    finally:
        os.umask(previous)
    token = layout.game_dir / "model-token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    yield listener
    listener.close()


def ran(machine, layout, monkeypatch, episode=MODEL_EPISODE, kind="play"):
    """Run the worker as its unit does, from the controller's arguments with `episode`; the
    exit status and the status file."""
    monkeypatch.setattr(worker, "tomllib", SimpleNamespace(loads=lambda text: PINS))
    deadline = datetime.now(UTC) + timedelta(hours=2)
    assert set_up(machine, layout) == 0
    code = worker.main(["game", *job_arguments(deadline, kind, list(episode))],
                       machine=machine, layout=layout)
    return code, json.loads(layout.status.read_text())


def machine_variables(layout):
    return {"BH_LINUX_DISPLAY": ":99", "BH_LINUX_RUN_HOME": str(layout.home),
            "BH_LINUX_PROTON_RUNNER": str(layout.runners / "GE-Proton11-14-x86_64"),
            "BH_LINUX_WINE_PREFIX": str(layout.prefix),
            "BH_LINUX_GAME_MEMORY_MAX": str(6656 << 20)}


def test_a_model_runs_stages_check_its_link_between_the_certificate_and_the_episode(
        machine, layout, linked, monkeypatch):
    begun = []
    monkeypatch.setattr(worker, "log", lambda message: begun.append(message))
    code, status = ran(machine, layout, monkeypatch)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        0, "finished", "episode", None)
    assert [message.removeprefix("stage ") for message in begun
            if message.startswith("stage ")] == [*PLAY_STAGES, "model_link", "episode"]
    WorkerStatus.model_validate(status)


def test_a_model_episode_runs_paid_with_its_caps_and_the_token_and_socket_beside_the_machine(
        machine, layout, linked, monkeypatch):
    code, status = ran(machine, layout, monkeypatch)
    harness, store = layout.worker / "harness", layout.game_dir / "store"
    assert code == 0 and machine.watched == [(
        [str(harness / ".venv/bin/bh"), "--data-dir", str(store), "run",
         "--config", str(harness / LUNA), "--agent", "luna6", "--allow-paid", *CAPS],
        machine_variables(layout) | {"OPENAI_API_KEY": TOKEN,
                                     "BH_MODEL_PROXY_SOCKET": str(layout.game_dir / "model.sock")},
        harness)]
    assert "evidence_archive" in status


def test_selected_effort_reaches_the_harness(machine, layout, linked, monkeypatch):
    episode = [*MODEL_EPISODE, "--reasoning-effort", "low"]
    assert ran(machine, layout, monkeypatch, episode=episode)[0] == 0
    arguments, _, _ = machine.watched[0]
    assert arguments[arguments.index("--reasoning-effort") + 1] == "low"


def test_the_token_reaches_only_the_episodes_environment(machine, layout, linked, monkeypatch):
    logged = []
    monkeypatch.setattr(worker, "log", lambda message: logged.append(message))
    code, status = ran(machine, layout, monkeypatch)
    assert code == 0 and [env.get("OPENAI_API_KEY") for _, env, _ in machine.watched] == [TOKEN]
    assert TOKEN not in json.dumps([argv for argv, _, _ in machine.watched])
    assert TOKEN not in json.dumps(machine.commands) and TOKEN not in json.dumps(status)
    assert TOKEN not in "\n".join(logged)


def test_a_heuristic_episode_runs_the_config_its_job_names_with_no_token(machine, layout,
                                                                         monkeypatch):
    code, _ = ran(machine, layout, monkeypatch, ["--config", "configs/other.yaml"])
    harness = layout.worker / "harness"
    assert code == 0 and [(argv[argv.index("--config"):], env) for argv, env, _ in
                          machine.watched] == [
        (["--config", str(harness / "configs/other.yaml"), "--agent", "heuristic"],
         machine_variables(layout))]


def no_socket(layout, listener):
    listener.close()
    (layout.game_dir / "model.sock").unlink()


def a_file(layout, listener):
    no_socket(layout, listener)
    (layout.game_dir / "model.sock").write_text("not a socket\n")


def a_link_to_the_socket(layout, listener):
    (layout.game_dir / "model.sock").rename(layout.game_dir / "elsewhere.sock")
    (layout.game_dir / "model.sock").symlink_to(layout.game_dir / "elsewhere.sock")


def another_owner(layout, listener):
    layout.owner = os.getuid() + 1


def open_to_others(layout, listener):
    (layout.game_dir / "model.sock").chmod(0o660)


def no_token(layout, listener):
    (layout.game_dir / "model-token").unlink()


def a_link_to_a_token(layout, listener):
    (layout.game_dir / "model-token").rename(layout.game_dir / "elsewhere-token")
    (layout.game_dir / "model-token").symlink_to(layout.game_dir / "elsewhere-token")


def token(text):
    return lambda layout, listener: (layout.game_dir / "model-token").write_text(text)


LINK_REFUSALS = {
    "no-socket": (no_socket, "model socket missing"),
    "a-file": (a_file, "model socket not a socket"),
    "a-link-to-the-socket": (a_link_to_the_socket, "model socket not a socket"),
    "another-owner": (another_owner, "model socket owner wrong"),
    "open-to-others": (open_to_others, "model socket open to others"),
    "no-token": (no_token, "model token missing"),
    "a-link-to-a-token": (a_link_to_a_token, "model token missing"),
    "not-hex": (token("not a token at all, though it is sixty-four characters long....."),
                "model token malformed"),
    "short": (token("5e" * 31), "model token malformed"),
    "uppercase": (token("5E" * 32), "model token malformed"),
}


@pytest.mark.parametrize(("arrange", "reason"), LINK_REFUSALS.values(), ids=LINK_REFUSALS)
def test_a_link_the_worker_cannot_trust_fails_its_stage_and_no_episode_runs(
        machine, layout, linked, monkeypatch, arrange, reason):
    arrange(layout, linked)
    code, status = ran(machine, layout, monkeypatch)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "model_link", reason)
    assert machine.watched == [] and "evidence_archive" not in status


def parsed(*episode, kind="play"):
    """The job the worker parses from the controller's arguments with `episode`, or the
    failure that refuses them."""
    try:
        return worker.parse_job(job_arguments(kind=kind, episode=list(episode)))
    except worker.StageFailed as failure:
        return str(failure)


REFUSED_JOBS = {
    "model-without-caps": ("--agent", "luna6"),
    "model-with-one-cap": ("--agent", "luna6", "--max-episode-cost-usd", "1"),
    "heuristic-with-caps": tuple(CAPS),
    "zero-cap": ("--agent", "luna6", "--max-episode-cost-usd", "0",
                 "--max-batch-cost-usd", "5"),
    "infinite-cap": ("--agent", "luna6", "--max-episode-cost-usd", "inf",
                     "--max-batch-cost-usd", "inf"),
    "nan-cap": ("--agent", "luna6", "--max-episode-cost-usd", "nan",
                "--max-batch-cost-usd", "5"),
    "config-outside": ("--config", "../configs/smoke.yaml"),
    "config-absolute": ("--config", "/etc/hosts"),
    "config-hidden": ("--config", "configs/.hidden.yaml"),
    "agent-not-a-name": ("--agent", "luna 6", *CAPS),
}


def test_a_play_job_names_its_config_and_agent_and_a_model_both_its_caps():
    job = parsed(*MODEL_EPISODE)
    assert not isinstance(job, str)
    assert (job.config, job.agent, job.max_episode_cost_usd, job.max_batch_cost_usd) == (
        LUNA, "luna6", 0.3, 5.0)
    default = parsed()
    assert (default.config, default.agent, default.max_episode_cost_usd,
            default.max_batch_cost_usd) == ("configs/smoke.yaml", "heuristic", None, None)
    refused = {name: parsed(*episode) for name, episode in REFUSED_JOBS.items()}
    assert refused == dict.fromkeys(REFUSED_JOBS, "bad arguments")
    # A certify job takes no episode options.
    assert [parsed(*episode, kind="certify") for episode in
            (("--config", LUNA), ("--agent", "luna6", *CAPS))] == ["bad arguments"] * 2

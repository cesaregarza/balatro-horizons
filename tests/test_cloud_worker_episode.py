"""The worker's play job on a fake machine: no root, apt, network, display, game or episode.

The fake machine's episode leaves a store holding one episode, as a real `bh run` names
its files, so these tests pin the play stages, the certificate's install, the episode's
command and environment, the heartbeat and the pack of the episode's store. The fake
machine lives in `worker_support`.
"""

import hashlib
import inspect
import json
import os
import stat
import tarfile
from pathlib import Path

import pytest
from worker_support import (
    CERTIFICATE,
    EPISODE_ID,
    GAME_ID,
    WORKER_ID,
    Clock,
    FakeMachine,
    episode_files,
    layout_in,
    run,
)

from balatro_horizons.cloud import install, model_run, stores
from balatro_horizons.cloud.ledger import WorkerStatus
from balatro_horizons.cloud.worker import episode, worker
from balatro_horizons.evidence import certification
from balatro_horizons.game.linux_bridge import GAME_MEMORY_VARIABLE, MACHINE_VARIABLES

# Setup's stages, then the game's.
SETUP_STAGES = ["packages", "dependencies"]
PLAY_STAGES = [*SETUP_STAGES, "reset", "bundle", "harness", "user", "display", "lock",
               "certificate", "episode"]
# What the archive holds after the fake episode: the files of the episode's folders but
# its lock, then its exposure log.
# The episode's own files, the core pack, then the capture's record after them.
CORE = [f"public_runs/{EPISODE_ID}/events.jsonl", f"public_runs/{EPISODE_ID}/manifest.json",
        f"public_runs/{EPISODE_ID}/summary.json", f"private_runs/{EPISODE_ID}/checkpoint-0.json",
        f"private_runs/{EPISODE_ID}/manifest.json", f"review/{EPISODE_ID}-exposure.jsonl"]
CAPTURED = f"private_runs/{EPISODE_ID}/game-capture.json"
PACKED = [*CORE, CAPTURED]


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def installed(layout):
    return layout.worker / "harness" / episode.INSTALLED


def archived(layout):
    with tarfile.open(layout.game_dir / "evidence.tar.gz") as archive:
        return archive.getmembers()


def after_the_episode(machine, change):
    """`change` the store once the fake episode has written it."""
    watch = machine.watch

    def changed(argv, **arguments):
        code = watch(argv, **arguments)
        change(Path(argv[argv.index("--data-dir") + 1]))
        return code

    machine.watch = changed


def test_the_play_stages_run_in_order_each_written_before_its_commands(machine, layout,
                                                                       monkeypatch):
    begun = []
    monkeypatch.setattr(worker, "log", lambda message: begun.append(message))
    code, status, _ = run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        0, "finished", "episode", None)
    assert [message.removeprefix("stage ") for message in begun
            if message.startswith("stage ")] == PLAY_STAGES
    first = {}
    for command, stage in machine.stages:
        first.setdefault(stage, command)
    # The certificate stage runs no command; the episode's one command is `bh`.
    assert list(first.items()) == [
        ("packages", "cloud-init"), ("dependencies", "apt-get"), ("reset", "getent"),
        ("bundle", "tar"), ("harness", "tar"), ("user", "groupadd"), ("display", "systemd-run"),
        ("lock", "chown"), ("episode", "bh")]
    # The game's status names its own stages; setup's are in setup's.
    assert set(status["started_at"]) == set(PLAY_STAGES) - set(SETUP_STAGES)
    assert [c for c in machine.commands if "--unit=bh-game" in c] == []
    WorkerStatus.model_validate(status)


def test_the_certificate_is_installed_root_only_where_the_run_gate_reads_it(machine, layout):
    seen = []
    watch = machine.watch

    def episode_sees(argv, **arguments):
        seen.append(installed(layout).read_bytes())
        return watch(argv, **arguments)

    machine.watch = episode_sees
    code, _, _ = run(machine, layout)
    assert code == 0 and seen == [CERTIFICATE] == [installed(layout).read_bytes()]
    assert stat.S_IMODE(installed(layout).stat().st_mode) == 0o600
    assert sorted(path.name for path in installed(layout).parent.iterdir()) == [
        "capability-certificate.json", "environment.lock.json", "machine.yaml"]
    # The run gate reads exactly this file, under the harness it runs from.
    assert f'ROOT / "{episode.INSTALLED}"' in inspect.getsource(
        certification.require_environment_certificate)
    assert episode.CERTIFICATE_NAME == install.CERTIFICATE_NAME


@pytest.mark.parametrize("data,reason", [(CERTIFICATE + b"!", "certificate.json size mismatch"),
                                         (CERTIFICATE[::-1], "certificate.json sha256 mismatch")])
def test_a_certificate_unlike_its_descriptor_fails_its_stage_and_no_episode_runs(machine,
                                                                                layout, data,
                                                                                reason):
    (layout.game_dir / "certificate.json").write_bytes(data)
    code, status, _ = run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "certificate", reason)
    assert machine.watched == [] and not installed(layout).exists()
    assert "evidence_archive" not in status and "game_units" not in status["observed"]


def test_the_installed_certificate_replaces_a_link_never_writing_through_it(machine, layout):
    outside = layout.worker.parent / "outside.json"
    outside.write_text("kept\n")
    extract = machine.extract

    def with_a_link(argv):
        extract(argv)
        destination = Path(next(a for a in argv if a.startswith("--directory="))[12:])
        if destination.name == "harness":
            (destination / "private").mkdir()
            (destination / episode.INSTALLED).symlink_to(outside)

    machine.extract = with_a_link
    code, _, _ = run(machine, layout)
    assert code == 0 and outside.read_text() == "kept\n"
    assert not installed(layout).is_symlink() and installed(layout).read_bytes() == CERTIFICATE


def test_the_episode_is_one_bh_run_with_exactly_the_machine_variables(machine, layout):
    _, status, runner = run(machine, layout)
    harness = layout.worker / "harness"
    store = layout.game_dir / "store"
    variables = {"BH_LINUX_DISPLAY": ":99", "BH_LINUX_RUN_HOME": str(layout.home),
                 "BH_LINUX_PROTON_RUNNER": str(layout.runners / "GE-Proton11-14-x86_64"),
                 "BH_LINUX_WINE_PREFIX": str(layout.prefix),
                 "BH_LINUX_GAME_MEMORY_MAX": str(6656 << 20)}
    # No calibration, no paid agent and no seed file: the run gate holds and the seed is
    # fresh.
    assert machine.watched == [([str(harness / ".venv/bin/bh"), "--data-dir", str(store), "run",
                                 "--config", str(harness / "configs/smoke.yaml"),
                                 "--agent", "heuristic"], variables, harness)]
    assert set(variables) == {*MACHINE_VARIABLES.values(), GAME_MEMORY_VARIABLE}
    assert machine.counts_at_beat == [1, 2] and status["beats"] == 2
    assert stat.S_IMODE(store.stat().st_mode) == 0o700
    assert all(runner.token not in json.dumps(command) for command in machine.commands)


def test_the_worker_names_what_the_controller_names():
    # The worker imports nothing from the controller's package, so each name it shares is
    # its own copy: the default episode, a model run's token and socket.
    assert (worker.SMOKE_CONFIG, worker.HEURISTIC) == (model_run.DEFAULT_CONFIG,
                                                       model_run.DEFAULT_AGENT)
    assert worker.CONFIG_PATH.pattern == model_run.CONFIG_PATH.pattern
    assert worker.AGENT.pattern == model_run.AGENT.pattern
    assert episode.TOKEN_NAME == install.TOKEN_NAME
    assert (f"{install.GAMES_DIR}/r1/{episode.SOCKET_NAME}" == install.model_socket("r1")
            == f"{install.game_directory('r1')}/{episode.SOCKET_NAME}")


def test_final_report_counts_moves_since_last_heartbeat(machine, layout):
    machine.store_files[f"public_runs/{EPISODE_ID}/events.jsonl"] = (
        '{"type":"action_commit"}\n{"type":"terminal"}\n')
    code, status, _ = run(machine, layout)
    assert code == 0 and WorkerStatus.model_validate(status).actions == 1


def test_the_archive_holds_the_episodes_files_and_its_exposure_log_alone(machine, layout):
    code, status, _ = run(machine, layout)
    members = archived(layout)
    assert code == 0 and [member.name for member in members] == PACKED
    assert all(member.isfile() for member in members)
    # Every name is one the controller's import accepts.
    assert all(stores.MEMBER.fullmatch(member.name) for member in members)
    archive = layout.game_dir / "evidence.tar.gz"
    # The archive names the game it is from, as the status does.
    assert status["evidence_archive"] == {
        "bytes": archive.stat().st_size, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "game_id": GAME_ID, "assignment": 1, "worker_id": WORKER_ID}
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    WorkerStatus.model_validate(status)


def test_the_pack_allows_exactly_the_names_the_import_allows():
    assert (episode.NAME.pattern, episode.EPISODE.pattern) == (stores.NAME, stores.EPISODE)
    assert episode.FOLDERS == stores.FOLDERS


def test_an_episode_without_an_exposure_log_is_packed_without_one(machine, layout):
    machine.store_files = {name: text for name, text in episode_files().items()
                           if not name.endswith("-exposure.jsonl")}
    code, _, _ = run(machine, layout)
    assert code == 0 and [member.name for member in archived(layout)] == [*CORE[:-1], CAPTURED]


def test_a_failed_episode_packs_its_store_before_its_final_status(machine, layout,
                                                                  monkeypatch):
    archive = layout.game_dir / "evidence.tar.gz"
    seen = []
    write = worker.write_private
    game_status = layout.status

    def recording(path, text):
        if path == game_status and json.loads(text)["state"] != "running":
            seen.append((json.loads(text)["state"], archive.exists()))
        write(path, text)

    monkeypatch.setattr(worker, "write_private", recording)
    machine.episode_exit = 1
    code, status, _ = run(machine, layout)
    assert (code, status["reason"], seen) == (1, "bh run exit 1", [("failed", True)])
    assert [member.name for member in archived(layout)] == PACKED
    assert status["evidence_archive"]["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()


@pytest.mark.parametrize(("files", "problem"), [
    ({"index.sqlite3": "stand-in index"}, "no_episode"),
    (episode_files() | episode_files("f0" * 16), "several_episodes"),
    (episode_files() | {f"private_runs/{'f0' * 16}/manifest.json": "{}"}, "several_episodes"),
], ids=["none", "two", "two-across-folders"])
def test_a_store_without_exactly_one_episode_fails_the_pack_by_name(machine, layout, files,
                                                                    problem):
    machine.store_files = files
    code, status, _ = run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "episode", f"evidence not packed: {problem}")
    assert "evidence_archive" not in status
    assert not (layout.game_dir / "evidence.tar.gz").exists()


def test_a_failed_episode_keeps_its_own_reason_when_nothing_can_be_packed(machine, layout):
    machine.store_files = {}
    machine.episode_exit = 1
    code, status, _ = run(machine, layout)
    assert (code, status["stage"], status["reason"]) == (1, "episode", "bh run exit 1")
    assert "evidence_archive" not in status


def linked_file(store):
    (store / f"public_runs/{EPISODE_ID}/linked.json").symlink_to(store / "index.sqlite3")


def linked_exposure(store):
    exposure = store / f"review/{EPISODE_ID}-exposure.jsonl"
    exposure.unlink()
    exposure.symlink_to(store / "index.sqlite3")


def linked_folder(store):
    folder = store / f"private_runs/{EPISODE_ID}"
    folder.rename(store / "elsewhere")
    folder.symlink_to(store / "elsewhere")


def stray_directory(store):
    (store / f"private_runs/{EPISODE_ID}/nested").mkdir()


def stray_pipe(store):
    os.mkfifo(store / f"public_runs/{EPISODE_ID}/pipe")


def bad_file_name(store):
    (store / f"private_runs/{EPISODE_ID}/two words.json").write_text("{}")


def bad_episode_name(store):
    for folder in ("public_runs", "private_runs"):
        (store / folder / EPISODE_ID).rename(store / folder / "not-an-episode")


@pytest.mark.parametrize(("change", "problem"), [
    (linked_file, "unexpected_entry"), (linked_exposure, "unexpected_entry"),
    (linked_folder, "unexpected_entry"), (stray_directory, "unexpected_entry"),
    (stray_pipe, "unexpected_entry"), (bad_file_name, "bad_member_name"),
    (bad_episode_name, "bad_member_name"),
], ids=["linked-file", "linked-exposure", "linked-folder", "directory", "pipe", "file-name",
        "episode-name"])
def test_an_entry_the_import_would_refuse_fails_the_pack_by_name(machine, layout, change,
                                                                 problem):
    after_the_episode(machine, change)
    code, status, _ = run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "episode", f"evidence not packed: {problem}")
    assert not (layout.game_dir / "evidence.tar.gz").exists()


def test_a_store_that_cannot_be_packed_fails_a_finished_episode(machine, layout):
    (layout.game_dir / "evidence.tar.gz.part").mkdir()
    code, status, _ = run(machine, layout)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "episode", "evidence not packed: EISDIR")
    assert "evidence_archive" not in status

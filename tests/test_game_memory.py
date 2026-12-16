"""The game unit's memory and the host's, sampled off the decision path and kept privately."""

import json
import threading
import time
from functools import partial
from types import SimpleNamespace

from runner_support import episode_spending
from test_harness_memory import WorkingScript, select

from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness import game_memory
from balatro_horizons.harness.loop import Runner

INSTANCE = "1a" * 16
UNIT = f"bh-game-{INSTANCE}.service"
# A figure no other part of an episode would hold.
MARK = "987654321987"


def linux_game(game=None):
    game = game or SimpleNamespace()
    game.environment = SimpleNamespace(platform="linux")
    game.bridge = SimpleNamespace(instance_id=INSTANCE)
    return game


def host(tmp_path, unit_files):
    cgroup = tmp_path / "cgroup"
    group = cgroup / game_memory.SLICE / UNIT
    group.mkdir(parents=True)
    for name, text in unit_files.items():
        (group / name).write_text(text)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable:    2000 kB\nSwapTotal:   1000 kB\nSwapFree:  250 kB\n")
    return cgroup, meminfo


def test_a_linux_game_unit_and_the_host_are_read_in_bytes(tmp_path):
    cgroup, meminfo = host(tmp_path, {
        "memory.current": f"{MARK}\n", "memory.peak": "6000000000\n",
        "memory.events": "low 0\nmax 3\noom 1\noom_kill 1\n", "cgroup.procs": "10\n11\n12\n"})
    assert game_memory.sample(linux_game(), cgroup, meminfo) == {
        "unit_memory_current": MARK, "unit_memory_peak": "6000000000", "unit_oom_kill": "1",
        "unit_processes": "3", "host_memory_available": str(2000 * 1024),
        "host_swap_used": str(750 * 1024)}


def test_a_value_that_cannot_be_read_is_unavailable(tmp_path):
    cgroup, _ = host(tmp_path, {"memory.current": "not a number\n"})
    found = game_memory.sample(linux_game(), cgroup, tmp_path / "missing")
    assert set(found.values()) == {game_memory.UNAVAILABLE}


def test_a_game_with_no_unit_keeps_no_sample(tmp_path):
    windows = linux_game()
    windows.environment.platform = "windows"
    unlaunched = linux_game()
    unlaunched.bridge.instance_id = None
    for game in (windows, unlaunched, SimpleNamespace()):
        assert game_memory.sample(game, tmp_path, tmp_path / "meminfo") is None


# The scripted agent's own ending after its one action, as for a run with no sampler: no
# sample, slow, missing or broken, may change it.
SCRIPT_ENDING = ("AGENT_ABORT", "AGENT_ABORT", 1)


def unit_game(monkeypatch):
    """A fake game taken to run in a unit. The game itself is left as it is, since each
    decision's checkpoint records it; only the unit lookup is answered."""
    monkeypatch.setattr(game_memory, "linux", lambda game: True)
    monkeypatch.setattr(game_memory, "unit_instance", lambda game: INSTANCE)
    return FakeGame()


def played(store, config, monkeypatch, policy=None):
    """A finished fake run on a game with a unit: its result and its samples' folder."""
    policy = policy or WorkingScript(select)
    result = Runner(store, config, unit_game(monkeypatch), policy,
                    episode_spending(store, config)).run()
    ending = (result["outcome"], result["reason"], result["committed_actions"])
    assert ending == SCRIPT_ENDING
    return result, store.root / game_memory.DIAGNOSTICS / result["episode_id"]


def kept_samples(folder):
    path = folder / game_memory.SAMPLES
    return [json.loads(line) for line in path.read_text().split("\n") if line] \
        if path.exists() else []


def test_each_decision_keeps_its_sample_privately_and_nowhere_else(store, config, tmp_path,
                                                                   monkeypatch):
    cgroup, meminfo = host(tmp_path, {"memory.current": f"{MARK}\n"})
    monkeypatch.setattr(game_memory, "sample",
                        partial(game_memory.sample, cgroup_root=cgroup, meminfo=meminfo))
    policy = WorkingScript(select)
    result, folder = played(store, config, monkeypatch, policy)
    eid = result["episode_id"]
    private = store.episode_path(eid, True)
    samples = kept_samples(folder)
    assert [s["decision"] for s in samples] == list(range(len(list(private.glob("raw-*.json")))))
    assert samples and samples[0]["unit_memory_current"] == MARK
    assert (folder / game_memory.SAMPLES).stat().st_mode & 0o777 == 0o600
    assert folder.stat().st_mode & 0o777 == folder.parent.stat().st_mode & 0o777 == 0o700
    # Outside both episode folders, so a worker's core pack never holds it; never in the
    # public journal or anything the agent was given.
    for episode_folder in (private, store.episode_path(eid)):
        assert not any(MARK in f.read_text(errors="replace") for f in episode_folder.iterdir())
    assert policy.contexts
    assert not any(MARK in repr(dict(context)) for context in policy.contexts)


def test_a_slow_sampler_never_holds_play_back(store, config, monkeypatch):
    """Sampling blocks until the run is over: play finishes at its own pace, the end waits
    only its bounded close, and the samples are a gap."""
    release = threading.Event()
    monkeypatch.setattr(game_memory, "sample", lambda game: release.wait(30) and None)
    monkeypatch.setattr(game_memory, "CLOSE_SECONDS", 0.2)
    began = time.monotonic()
    _, folder = played(store, config, monkeypatch)
    release.set()
    assert time.monotonic() - began < 10
    assert kept_samples(folder) == []


def test_an_unavailable_cgroup_keeps_samples_of_unavailable_values(store, config, tmp_path,
                                                                     monkeypatch):
    monkeypatch.setattr(game_memory, "sample", partial(
        game_memory.sample, cgroup_root=tmp_path / "none", meminfo=tmp_path / "none"))
    _, folder = played(store, config, monkeypatch)
    values = {value for s in kept_samples(folder) for key, value in s.items()
              if key not in ("decision", "at_ms")}
    assert values == {game_memory.UNAVAILABLE}


def test_an_unexpected_sampler_failure_leaves_a_gap_and_the_run_finishes(store, config,
                                                                         monkeypatch):
    def broken(game):
        raise RuntimeError("the sampler broke")

    monkeypatch.setattr(game_memory, "sample", broken)
    _, folder = played(store, config, monkeypatch)
    assert kept_samples(folder) == []


def test_a_sampler_that_cannot_start_never_stops_the_game(store, config, monkeypatch):
    def refused(*arguments):
        raise OSError("no folder")

    monkeypatch.setattr(game_memory, "Sampler", refused)
    played(store, config, monkeypatch)


def test_a_full_queue_drops_samples_without_waiting(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(game_memory, "sample",
                        lambda game: release.wait(30) and {"unit_memory_current": "1"})
    sampler = game_memory.Sampler(tmp_path, "e", object())
    began = time.monotonic()
    for decision in range(20):
        sampler.offer(decision)
    # One sample in hand, a full queue waiting, and every later one dropped at once.
    assert time.monotonic() - began < 1
    assert sampler.dropped >= 20 - game_memory.WAITING - 1
    release.set()
    sampler.close(timeout=10)
    kept = kept_samples(tmp_path / game_memory.DIAGNOSTICS / "e")
    assert [s["decision"] for s in kept] == sorted(s["decision"] for s in kept)
    assert len(kept) == 20 - sampler.dropped


def test_the_samples_kept_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(game_memory, "sample", lambda game: {"unit_memory_current": "1"})
    monkeypatch.setattr(game_memory, "SAMPLES_KEPT", 3)
    sampler = game_memory.Sampler(tmp_path, "e", object())
    for decision in range(8):
        sampler.offer(decision)
        time.sleep(0.05)
    sampler.close(timeout=10)
    assert len(kept_samples(tmp_path / game_memory.DIAGNOSTICS / "e")) == 3


def test_a_sample_file_that_cannot_be_written_is_a_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(game_memory, "sample", lambda game: {"unit_memory_current": "1"})
    folder = tmp_path / game_memory.DIAGNOSTICS / "e"
    folder.mkdir(parents=True)
    (tmp_path / "elsewhere").write_text("")
    (folder / game_memory.SAMPLES).symlink_to(tmp_path / "elsewhere")
    sampler = game_memory.Sampler(tmp_path, "e", object())
    sampler.offer(0)
    sampler.close(timeout=10)
    assert (sampler.gaps, (tmp_path / "elsewhere").read_text()) == (1, "")


def test_no_review_read_shows_a_sample_or_a_capture(store, config, tmp_path, monkeypatch):
    """The review API reads only the private files it names, so neither the memory
    samples nor what a cloud game keeps of its process reach a reviewer."""
    from fastapi.testclient import TestClient

    from balatro_horizons.api.app import create_app

    cgroup, meminfo = host(tmp_path, {"memory.current": f"{MARK}\n"})
    monkeypatch.setattr(game_memory, "sample",
                        partial(game_memory.sample, cgroup_root=cgroup, meminfo=meminfo))
    result, folder = played(store, config, monkeypatch)
    eid = result["episode_id"]
    private = store.episode_path(eid, True)
    assert MARK in (folder / game_memory.SAMPLES).read_text()
    for name in ("game-capture.json", "game-request-ledger.txt", "game-log-tail.txt"):
        (private / name).write_text(MARK)
    with TestClient(create_app(store.root, config)) as client:
        operator = {"X-BH-Operator": client.get("/api/bootstrap").json()["operator_token"]}
        opened = client.post("/api/explore/sessions", headers=operator, json={
            "episode_id": eid, "retrospective": True, "include_view": True})
        review = {"X-Review-Token": opened.json()["review_token"]}
        decisions = client.get("/api/explore/decisions", headers=review)
        read = [client.get("/api/episodes", headers=operator), opened, decisions,
                client.get("/api/explore/export/jsonl", headers=review)]
        for decision in range(len(list(private.glob("raw-*.json")))):
            read += [client.get(f"/api/explore/decisions/{decision}", headers=review),
                     client.get(f"/api/explore/decisions/{decision}/trace", headers=review)]
    assert len(read) > 4 and all(response.status_code == 200 for response in read)
    assert not any(MARK in response.text for response in read)


def test_the_sampler_starts_with_play_before_the_first_decision(store, config, monkeypatch):
    """Its folder and its thread are made as play begins, never on a decision's path."""
    made = []

    class Watched(game_memory.Sampler):
        def __init__(self, root, episode, game):
            made.append(len(list(store.episode_path(episode, True).glob("raw-*.json"))))
            super().__init__(root, episode, game)

    monkeypatch.setattr(game_memory, "Sampler", Watched)
    played(store, config, monkeypatch)
    assert made == [0]


def test_a_stuck_writer_never_holds_the_end_past_its_bound(tmp_path, monkeypatch):
    """The end tells the sampler to stop and waits only its short bound; what was not
    written is a gap."""
    stuck = threading.Event()
    monkeypatch.setattr(game_memory, "sample", lambda game: {"unit_memory_current": "1"})
    monkeypatch.setattr(game_memory.Sampler, "_write", lambda self: stuck.wait(30))
    sampler = game_memory.Sampler(tmp_path, "e", object())
    sampler.offer(0)
    began = time.monotonic()
    sampler.close()
    assert time.monotonic() - began < game_memory.CLOSE_SECONDS + 0.5
    assert game_memory.CLOSE_SECONDS <= 0.25
    stuck.set()

"""The game unit's memory and the host's, sampled at each decision and kept privately."""

import json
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


def test_each_decision_keeps_its_sample_privately_and_nowhere_else(store, config, tmp_path,
                                                                   monkeypatch):
    cgroup, meminfo = host(tmp_path, {"memory.current": f"{MARK}\n"})
    monkeypatch.setattr(game_memory, "sample",
                        partial(game_memory.sample, cgroup_root=cgroup, meminfo=meminfo))
    policy = WorkingScript(select)
    result = Runner(store, config, linux_game(FakeGame()), policy,
                    episode_spending(store, config)).run()
    eid = result["episode_id"]
    private = store.episode_path(eid, True)
    kept = sorted(private.glob("memory-*.json"))
    assert len(kept) == len(sorted(private.glob("raw-*.json"))) >= 1
    assert json.loads(kept[0].read_text())["unit_memory_current"] == MARK
    # Never in the public journal or anything the agent was given.
    assert MARK not in (store.episode_path(eid) / "events.jsonl").read_text()
    assert MARK not in json.dumps(policy.contexts)


def test_no_review_read_shows_a_sample_or_a_capture(store, config, tmp_path, monkeypatch):
    """The review API reads only the private files it names, so neither the per-decision
    samples nor what a cloud game keeps of its process reach a reviewer."""
    from fastapi.testclient import TestClient

    from balatro_horizons.api.app import create_app

    cgroup, meminfo = host(tmp_path, {"memory.current": f"{MARK}\n"})
    monkeypatch.setattr(game_memory, "sample",
                        partial(game_memory.sample, cgroup_root=cgroup, meminfo=meminfo))
    eid = Runner(store, config, linux_game(FakeGame()), WorkingScript(select),
                 episode_spending(store, config)).run()["episode_id"]
    private = store.episode_path(eid, True)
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


def test_a_sample_that_cannot_be_written_never_stops_the_game(store, config, monkeypatch):
    monkeypatch.setattr(game_memory, "sample", lambda game: {"unit_memory_current": MARK})
    written = store.private_json

    def refusing(eid, name, value):
        if name.startswith("memory-"):
            raise OSError("disk full")
        return written(eid, name, value)

    monkeypatch.setattr(store, "private_json", refusing)
    result = Runner(store, config, FakeGame(), WorkingScript(select),
                    episode_spending(store, config)).run()
    assert result["committed_actions"] == 1

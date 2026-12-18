"""The game unit's memory and the host's, sampled off the decision path and kept privately."""

import json
import threading
import time
from functools import partial
from types import SimpleNamespace

import pytest
from runner_support import episode_spending
from test_harness_memory import WorkingScript, select

from balatro_horizons.game.environment import GAME_EXECUTABLE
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


# The unit's memory by kind, as the kernel writes `memory.stat`; `file` counts `shmem`.
STAT = ("anon 3000000000\nfile 900000000\nkernel 50000000\nshmem 400000000\n"
        "file_mapped 200000000\nfile_dirty 0\n")
# Each process's status, as the kernel writes it, the sizes in kB.
STATUS = ("Name:\t{name}\nUmask:\t0022\nState:\tS (sleeping)\nPid:\t{pid}\n"
          "VmPeak:\t 9000000 kB\nVmRSS:\t {rss} kB\nRssAnon:\t {anon} kB\n"
          "RssFile:\t {file} kB\nRssShmem:\t {shmem} kB\nThreads:\t4\n")


def processes(tmp_path, table):
    """A process tree: each pid's status, and a command line no sample may read."""
    root = tmp_path / "proc"
    for pid, (name, rss, anon, file, shmem) in table.items():
        folder = root / str(pid)
        folder.mkdir(parents=True)
        (folder / "status").write_text(STATUS.format(name=name, pid=pid, rss=rss, anon=anon,
                                                     file=file, shmem=shmem))
        (folder / "cmdline").write_text(f"{name}\0--seed\0{MARK}\0")
    return root


def test_a_linux_game_unit_and_the_host_are_read_in_bytes(tmp_path):
    cgroup, meminfo = host(tmp_path, {
        "memory.current": f"{MARK}\n", "memory.peak": "6000000000\n", "memory.stat": STAT,
        "memory.events": "low 0\nmax 3\noom 1\noom_kill 1\n", "cgroup.procs": "10\n11\n12\n"})
    proc = processes(tmp_path, {10: ("game.exe", 3000, 2500, 400, 100),
                                11: ("wineserver", 200, 150, 50, 0),
                                12: ("wineserver", 100, 60, 30, 10)})
    assert game_memory.sample(linux_game(), cgroup, meminfo, proc) == {
        "unit_memory_current": MARK, "unit_memory_peak": "6000000000", "unit_oom_kill": "1",
        "unit_processes": "3", "host_memory_available": str(2000 * 1024),
        "host_swap_used": str(750 * 1024),
        "unit_memory_anon": "3000000000", "unit_memory_file": "900000000",
        "unit_memory_shmem": "400000000", "unit_memory_file_mapped": "200000000",
        # Each name's processes summed, in bytes; the largest resident first.
        "unit_process_memory": {
            "game.exe": {"count": "1", "vm_rss": str(3000 * 1024),
                            "rss_anon": str(2500 * 1024), "rss_file": str(400 * 1024),
                            "rss_shmem": str(100 * 1024)},
            "wineserver": {"count": "2", "vm_rss": str(300 * 1024),
                           "rss_anon": str(210 * 1024), "rss_file": str(80 * 1024),
                           "rss_shmem": str(10 * 1024)}},
        "unit_processes_vanished": "0",
        # No process in this unit is the game's.
        "game_process_maps": game_memory.UNAVAILABLE}


def test_a_process_sample_reads_names_and_never_a_command_line(tmp_path, monkeypatch):
    """A command line can carry paths and seed arguments, so only each status is read, and a
    name keeps only the characters a kernel process name is expected to hold."""
    cgroup, meminfo = host(tmp_path, {"cgroup.procs": "10\n"})
    proc = processes(tmp_path, {10: (f"odd/name {MARK}", 10, 10, 0, 0)})
    opened, open_path = [], type(proc).open

    def recording(path, *arguments, **keywords):
        opened.append(path.name)
        return open_path(path, *arguments, **keywords)

    monkeypatch.setattr(type(proc), "open", recording)
    found = game_memory.sample(linux_game(), cgroup, meminfo, proc)
    assert "cmdline" not in opened and "status" in opened
    # A kernel name holds at most 15 characters.
    assert list(found["unit_process_memory"]) == [f"odd_name_{MARK}"[:15]]


def test_a_process_gone_between_the_listing_and_its_read_is_counted_and_skipped(
        tmp_path, monkeypatch):
    """One process is gone before its status opens; another goes while it is read, as the
    kernel answers a read of an exited process's status. Neither is an error."""
    cgroup, meminfo = host(tmp_path, {"cgroup.procs": "10\n11\n12\n"})
    proc = processes(tmp_path, {10: ("game.exe", 3000, 2500, 400, 100),
                                12: ("wineserver", 200, 150, 50, 0)})
    open_path = type(proc).open

    class Exited:
        def __enter__(self):
            return self

        def __exit__(self, *details):
            return False

        def read(self, size=-1):
            raise ProcessLookupError(3, "No such process")

    def exiting(path, *arguments, **keywords):
        if path == proc / "12" / "status":
            return Exited()
        return open_path(path, *arguments, **keywords)

    monkeypatch.setattr(type(proc), "open", exiting)
    found = game_memory.sample(linux_game(), cgroup, meminfo, proc)
    assert found["unit_processes"] == "3" and found["unit_processes_vanished"] == "2"
    assert list(found["unit_process_memory"]) == ["game.exe"]


def test_kernel_files_are_read_whatever_size_they_report(tmp_path, monkeypatch):
    """procfs and cgroupfs report a size of 0 for files that hold text, so nothing is
    judged by a file's size."""
    cgroup, meminfo = host(tmp_path, {"memory.stat": STAT, "cgroup.procs": "10\n"})
    proc = processes(tmp_path, {10: ("game.exe", 3000, 2500, 400, 100)})
    stat_path = type(proc).stat

    def empty(path, *arguments, **keywords):
        real = stat_path(path, *arguments, **keywords)
        return SimpleNamespace(**{name: getattr(real, name) for name in dir(real)
                                  if name.startswith("st_")} | {"st_size": 0})

    monkeypatch.setattr(type(proc), "stat", empty)
    monkeypatch.setattr(game_memory.os.path, "getsize", lambda path: 0)
    found = game_memory.sample(linux_game(), cgroup, meminfo, proc)
    assert found["unit_memory_anon"] == "3000000000"
    assert found["unit_process_memory"]["game.exe"]["vm_rss"] == str(3000 * 1024)


def test_a_value_that_cannot_be_read_is_unavailable(tmp_path):
    cgroup, _ = host(tmp_path, {"memory.current": "not a number\n"})
    found = game_memory.sample(linux_game(), cgroup, tmp_path / "missing", tmp_path / "none")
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
    monkeypatch.setattr(game_memory, "sample", lambda game, **_: release.wait(30) and None)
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
                        lambda game, **_: release.wait(30) and {"unit_memory_current": "1"})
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
    monkeypatch.setattr(game_memory, "sample", lambda game, **_: {"unit_memory_current": "1"})
    monkeypatch.setattr(game_memory, "SAMPLES_KEPT", 3)
    sampler = game_memory.Sampler(tmp_path, "e", object())
    for decision in range(8):
        sampler.offer(decision)
        time.sleep(0.05)
    sampler.close(timeout=10)
    assert len(kept_samples(tmp_path / game_memory.DIAGNOSTICS / "e")) == 3


def test_a_sample_file_that_cannot_be_written_is_a_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(game_memory, "sample", lambda game, **_: {"unit_memory_current": "1"})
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
    monkeypatch.setattr(game_memory, "sample", lambda game, **_: {"unit_memory_current": "1"})
    monkeypatch.setattr(game_memory.Sampler, "_write", lambda self: stuck.wait(30))
    sampler = game_memory.Sampler(tmp_path, "e", object())
    sampler.offer(0)
    began = time.monotonic()
    sampler.close()
    assert time.monotonic() - began < game_memory.CLOSE_SECONDS + 0.5
    assert game_memory.CLOSE_SECONDS <= 0.25
    stuck.set()


# The game process's memory maps, as the kernel writes `smaps_rollup` and `smaps`, sizes in
# kB. Each mapping names its address range and, for a file, a path holding the mark; no
# sample may keep either.
LOW = 1 << 31
ROLLUP = ("00010000-7fff0000 ---p 00000000 00:00 0 [rollup]\nRss:  6000000 kB\n"
          "Pss:  5900000 kB\nAnonymous:  5800000 kB\nPrivate_Dirty:  5700000 kB\n"
          "AnonHugePages:  2048 kB\nSwap:  0 kB\n")


def mapping(start, end, anonymous, path=""):
    size = (end - start) // 1024
    return (f"{start:08x}-{end:08x} rw-p 00000000 00:00 0 {path}\nSize: {size:>12} kB\n"
            f"Rss: {anonymous:>12} kB\nAnonymous: {anonymous:>12} kB\nSwap: 0 kB\n"
            f"VmFlags: rd wr mr mw me ac\n")


# Three mappings wholly below 2 GiB, one across it, and the rest wholly above; one a file's
# with a few anonymous pages, one the stack with none, and the smallest left out of the
# five largest by anonymous size.
MAPPINGS = [
    (0x10000000, 0x30000000, 400000), (0x40000000, 0x50000000, 200000),
    (0x60000000, 0x70000000, 100, f"/srv/{MARK}/lua51.dll"),
    (LOW - 0x8000000, LOW + 0x8000000, 300000),
    (LOW + 0x10000000, LOW + 0x90000000, 2000000), (0x7f0000000000, 0x7f0040000000, 1000000),
    (0x7f1000000000, 0x7f1004000000, 65536), (0x7f2000000000, 0x7f2000100000, 0, "[stack]"),
    (0x7f3000000000, 0x7f3000010000, 8), (0x7f4000000000, 0x7f4000010000, 4),
]


def game_process(tmp_path, rollup=ROLLUP, mappings=MAPPINGS):
    """A unit of the game and one helper; the game process's rollup and maps beside its
    status."""
    cgroup, meminfo = host(tmp_path, {"cgroup.procs": "10\n11\n"})
    proc = processes(tmp_path, {10: (GAME_EXECUTABLE, 6000000, 5800000, 100000, 1000),
                                11: ("wineserver", 200, 150, 50, 0)})
    if rollup is not None:
        (proc / "10" / "smaps_rollup").write_text(rollup)
    if mappings is not None:
        (proc / "10" / "smaps").write_text("".join(mapping(*found) for found in mappings))
    return cgroup, meminfo, proc


def kib(value):
    return str(value * 1024)


def maps_of(found):
    """A sample's maps, its collection's timing checked and set aside."""
    maps = dict(found["game_process_maps"])
    collection = maps.pop("collection")
    assert collection["started_at_ms"].isdigit()
    assert collection["milliseconds"].isdigit() or (
        maps.get("reason") in (game_memory.IN_FLIGHT, game_memory.TIMEOUT)
        and collection["milliseconds"] == game_memory.UNAVAILABLE)
    if maps.get("reason") == game_memory.TARGET_CHANGED:
        assert set(maps.values()) == {game_memory.UNAVAILABLE, game_memory.TARGET_CHANGED}
    return maps


def settle(maps):
    """Wait, in the test only, until the collector's collection has finished."""
    deadline = time.monotonic() + 5
    while maps.ready is None and time.monotonic() < deadline:
        time.sleep(0.01)


def collected(cgroup, meminfo, proc):
    """A sample holding the maps the collector finished: the first sample starts the
    collection and never waits for it, and the next one takes its result."""
    maps = game_memory.MapCollector()
    first = game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps)
    assert maps_of(first)["reason"] == game_memory.IN_FLIGHT
    settle(maps)
    return game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps)


def test_the_game_process_maps_are_placed_against_2_gib_and_the_five_largest_kept(tmp_path):
    cgroup, meminfo, proc = game_process(tmp_path)
    found = collected(cgroup, meminfo, proc)
    assert maps_of(found) == {
        "rss": kib(6000000), "anonymous": kib(5800000), "private_dirty": kib(5700000),
        "anon_huge_pages": kib(2048), "swap": "0",
        "anonymous_mappings": {
            # The file's mapping counts by its anonymous pages; the stack has none.
            "count": "9", "total": kib(3965648),
            # Each mapping is placed whole: the one across the line is neither side.
            "below_2gib": kib(600100), "crossing_2gib": kib(300000),
            "above_2gib": kib(3065548),
            "largest": [
                {"size": kib(0x80000000 // 1024), "anonymous": kib(2000000),
                 "placement": "above"},
                {"size": kib(0x40000000 // 1024), "anonymous": kib(1000000),
                 "placement": "above"},
                {"size": kib(0x20000000 // 1024), "anonymous": kib(400000),
                 "placement": "below"},
                {"size": kib(0x10000000 // 1024), "anonymous": kib(300000),
                 "placement": "crossing"},
                {"size": kib(0x10000000 // 1024), "anonymous": kib(200000),
                 "placement": "below"},
            ]}}


def test_no_path_address_or_mapping_name_reaches_a_sample(tmp_path):
    cgroup, meminfo, proc = game_process(tmp_path)
    found = collected(cgroup, meminfo, proc)
    text = json.dumps(found | {"game_process_maps": maps_of(found)})
    assert MARK not in text and "/" not in text and "[" not in text.replace("[{", "")
    for start, end, *_ in MAPPINGS:
        assert f"{start:08x}" not in text and f"{end:08x}" not in text


def test_a_game_process_gone_before_its_maps_are_read_leaves_them_unavailable(tmp_path):
    """The process exits between its status and its maps: the files are gone, or read empty
    as the kernel answers for an exited process. The rest of the sample stands."""
    cgroup, meminfo, proc = game_process(tmp_path, rollup=None, mappings=None)
    found = collected(cgroup, meminfo, proc)
    assert maps_of(found) == {
        key: game_memory.UNAVAILABLE for key in (
            "rss", "anonymous", "private_dirty", "anon_huge_pages", "swap",
            "anonymous_mappings")}
    assert found["unit_process_memory"][GAME_EXECUTABLE]["vm_rss"] == kib(6000000)
    cgroup, meminfo, proc = game_process(tmp_path / "empty", rollup="", mappings=[])
    found = collected(cgroup, meminfo, proc)
    assert maps_of(found)["anonymous_mappings"] == game_memory.UNAVAILABLE


def test_a_maps_read_the_process_exits_during_is_unavailable(tmp_path, monkeypatch):
    cgroup, meminfo, proc = game_process(tmp_path)
    open_path = type(proc).open

    def exiting(path, *arguments, **keywords):
        if path.name == "smaps":
            raise ProcessLookupError(3, "No such process")
        return open_path(path, *arguments, **keywords)

    monkeypatch.setattr(type(proc), "open", exiting)
    maps = maps_of(collected(cgroup, meminfo, proc))
    assert maps["anonymous_mappings"] == game_memory.UNAVAILABLE
    assert maps["rss"] == kib(6000000)


def test_a_maps_read_past_its_size_is_unavailable(tmp_path, monkeypatch):
    cgroup, meminfo, proc = game_process(tmp_path)
    monkeypatch.setattr(game_memory, "MAPS_BYTES", 200)
    found = collected(cgroup, meminfo, proc)
    assert maps_of(found)["anonymous_mappings"] == game_memory.UNAVAILABLE


def test_only_the_game_process_maps_are_read(tmp_path, monkeypatch):
    cgroup, meminfo, proc = game_process(tmp_path)
    (proc / "11" / "smaps").write_text(mapping(0x10000000, 0x20000000, 1))
    opened, open_path = [], type(proc).open

    def recording(path, *arguments, **keywords):
        opened.append((path.parent.name, path.name))
        return open_path(path, *arguments, **keywords)

    monkeypatch.setattr(type(proc), "open", recording)
    maps = game_memory.MapCollector()
    game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps)
    settle(maps)
    assert [found for found in opened if found[1].startswith("smaps")] == [
        ("10", "smaps_rollup"), ("10", "smaps")]


class Stalling:
    """A kernel file whose read does not return until `gate` opens: in its one whole read,
    after its first line, or on the final read that would give end of file."""

    def __init__(self, data, gate, where):
        self.data, self.gate, self.where = data, gate, where

    def __enter__(self):
        return self

    def __exit__(self, *details):
        return False

    def read(self, size=-1):
        self.gate.wait(30)
        return self.data

    def __iter__(self):
        lines = self.data.splitlines(keepends=True)
        if self.where == "line":
            yield lines[0]
            self.gate.wait(30)
            yield from lines[1:]
            return
        yield from lines
        self.gate.wait(30)


STALLS = {"rollup read": ("smaps_rollup", "read"), "smaps read": ("smaps", "line"),
          "end-of-file read": ("smaps", "end")}


def stalled(proc, monkeypatch, name="smaps_rollup", where="read"):
    """Stall the game process's `name` read at `where` until the returned gate opens; the
    list records each collection's start."""
    gate, started, open_path = threading.Event(), [], type(proc).open

    def stalling(path, *arguments, **keywords):
        if path.name == "smaps_rollup":
            started.append(path)
        if path.name == name and not gate.is_set():
            return Stalling(open_path(path, "rb").read(), gate, where)
        return open_path(path, *arguments, **keywords)

    monkeypatch.setattr(type(proc), "open", stalling)
    return gate, started


@pytest.mark.parametrize("stall", STALLS)
def test_a_stuck_maps_read_never_holds_the_sample_or_starts_a_second(stall, tmp_path,
                                                                    monkeypatch):
    """A kernel read can't be interrupted, so the maps are collected in their own thread
    and no sample waits for it: while it runs, each sample's maps are unavailable, for
    `in_flight` and then, once it is older than the timeout, for `timeout`, and no
    sample starts a second. The sample after it finishes takes its result."""
    cgroup, meminfo, proc = game_process(tmp_path)
    gate, started = stalled(proc, monkeypatch, *STALLS[stall])
    monkeypatch.setattr(game_memory, "MAPS_SECONDS", 0.2)
    maps = game_memory.MapCollector()
    for reason in (game_memory.IN_FLIGHT, game_memory.IN_FLIGHT, game_memory.TIMEOUT):
        if reason == game_memory.TIMEOUT:
            time.sleep(0.3)
        began = time.monotonic()
        found = game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps)
        assert time.monotonic() - began < 0.1
        assert found["unit_process_memory"][GAME_EXECUTABLE]["vm_rss"] == kib(6000000)
        stuck = maps_of(found)
        assert stuck["reason"] == reason
        assert stuck["rss"] == stuck["anonymous_mappings"] == game_memory.UNAVAILABLE
        assert len(started) == 1
    gate.set()
    settle(maps)
    after = maps_of(game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps))
    assert "reason" not in after and after["rss"] == kib(6000000)


def test_a_stuck_maps_read_never_holds_the_end_or_its_buffered_rows(tmp_path, monkeypatch):
    """The end never touches the collector: a collection still running is dropped, and
    every row already taken is written within the end's own short wait."""
    cgroup, meminfo, proc = game_process(tmp_path)
    gate, started = stalled(proc, monkeypatch)
    taking = game_memory.sample
    monkeypatch.setattr(game_memory, "sample", lambda game, maps: taking(
        game, cgroup, meminfo, proc, maps=maps))
    sampler = game_memory.Sampler(tmp_path, "e", linux_game())
    sampler.offer(0)
    sampler.offer(1)
    began = time.monotonic()
    sampler.close()
    assert time.monotonic() - began < game_memory.CLOSE_SECONDS + 0.5
    rows = [json.loads(line) for line in sampler.path.read_text().split("\n") if line]
    assert [row["decision"] for row in rows] == [0, 1]
    for row in rows:
        assert row["unit_process_memory"][GAME_EXECUTABLE]["vm_rss"] == kib(6000000)
        assert maps_of(row)["anonymous_mappings"] == game_memory.UNAVAILABLE
    assert len(started) == 1
    gate.set()


# A recovery restarts the game in a unit of its own while the episode's collector carries on.
RESTARTED = "2b" * 16


def restarted_game(tmp_path, cgroup, proc):
    """The game after a restart: a new unit instance, holding a new game process whose
    resident total tells its maps apart from the first game's."""
    group = cgroup / game_memory.SLICE / f"bh-game-{RESTARTED}.service"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("20\n")
    folder = proc / "20"
    folder.mkdir()
    (folder / "status").write_text(STATUS.format(name=GAME_EXECUTABLE, pid=20, rss=7000000,
                                                 anon=6900000, file=100000, shmem=1000))
    (folder / "smaps_rollup").write_text(ROLLUP.replace("Rss:  6000000", "Rss:  7000000"))
    (folder / "smaps").write_text("".join(mapping(*found) for found in MAPPINGS))
    game = linux_game()
    game.bridge.instance_id = RESTARTED
    return game


def test_a_result_for_an_earlier_game_is_thrown_away_and_the_new_games_used_once(
        tmp_path, monkeypatch):
    """The first game's collection finishes after the restart: the new game's first
    sample throws it away as `target_changed` and starts the new game's collection, whose
    result the next sample takes, and only that one."""
    cgroup, meminfo, proc = game_process(tmp_path)
    restarted = restarted_game(tmp_path, cgroup, proc)
    gate, started = stalled(proc, monkeypatch)
    gate.set()
    maps = game_memory.MapCollector()
    first = maps_of(game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps))
    assert first["reason"] == game_memory.IN_FLIGHT
    settle(maps)
    stale = maps_of(game_memory.sample(restarted, cgroup, meminfo, proc, maps=maps))
    assert stale["reason"] == game_memory.TARGET_CHANGED and stale["rss"] == game_memory.UNAVAILABLE
    assert [path.parent.name for path in started] == ["10", "20"]
    settle(maps)
    # The collection the next sample starts is held, so the one after it can only read
    # that collection running, never the result taken already.
    gate.clear()
    taken = maps_of(game_memory.sample(restarted, cgroup, meminfo, proc, maps=maps))
    assert "reason" not in taken and taken["rss"] == kib(7000000)
    again = maps_of(game_memory.sample(restarted, cgroup, meminfo, proc, maps=maps))
    assert again["reason"] == game_memory.IN_FLIGHT and len(started) == 3
    gate.set()


def test_the_earlier_games_running_collection_holds_the_new_game_to_in_flight(
        tmp_path, monkeypatch):
    """While the first game's collection still runs, the new game's samples read
    `in_flight` and start none of their own; once it ends it is thrown away, and only then
    does the new game's collection start."""
    cgroup, meminfo, proc = game_process(tmp_path)
    restarted = restarted_game(tmp_path, cgroup, proc)
    gate, started = stalled(proc, monkeypatch)
    maps = game_memory.MapCollector()
    game_memory.sample(linux_game(), cgroup, meminfo, proc, maps=maps)
    for _ in range(2):
        held = maps_of(game_memory.sample(restarted, cgroup, meminfo, proc, maps=maps))
        assert held["reason"] == game_memory.IN_FLIGHT and len(started) == 1
    gate.set()
    settle(maps)
    stale = maps_of(game_memory.sample(restarted, cgroup, meminfo, proc, maps=maps))
    assert stale["reason"] == game_memory.TARGET_CHANGED
    assert [path.parent.name for path in started] == ["10", "20"]
    settle(maps)
    taken = maps_of(game_memory.sample(restarted, cgroup, meminfo, proc, maps=maps))
    assert "reason" not in taken and taken["rss"] == kib(7000000)


def test_no_sample_names_the_game_or_unit_its_maps_came_from(tmp_path):
    cgroup, meminfo, proc = game_process(tmp_path)
    taken = collected(cgroup, meminfo, proc)
    text = json.dumps(taken)
    assert INSTANCE not in text and "/10" not in text and str(proc) not in text

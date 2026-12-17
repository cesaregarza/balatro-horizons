"""The reset before every game, and a second game on the same machine, on the fake
machine.

Setup runs once; each game then starts with its reset. The reset looks the game user up by
name and by its pinned number, fails closed on a lookup it can't read or an account that
isn't the game user, ends the pinned UID's processes and stops if any is left, refuses a
mount point at or under anything it plans to delete whole before deleting anything, then
deletes the account and its group, the home, harness and staging by path,
every entry the pinned UID or GID owns on the mounts it sweeps, its SysV IPC objects, the
display's socket and lock, the harness and the bundle's staging, and empties each earlier
game's directory but its status and its reset record; the game's own stages rebuild the
rest from their checked archives. It proves each is gone, and that the UID holds no kernel
key, and writes its record, root-only, in the game's directory. A reset that proves less
fails the game at its first stage, which the controller treats as retiring the worker.

The fake machine's game user is pinned to the test's own IDs, so the reset's sweep finds
what a test leaves in the mounts the layout's table lists, which are the test's own
directories, and in its SysV IPC and key tables, which are the test's own files.
"""

import hashlib
import json
import os
import stat
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from worker_support import (
    BUNDLE,
    IPC_HEADERS,
    START,
    Clock,
    FakeMachine,
    bind,
    harness_leaves,
    layout_in,
    mounted,
    plant_ipc,
    run,
    write_table,
)

from balatro_horizons.cloud.worker import check, harness_setup, reset, worker
from balatro_horizons.game.linux_bridge import MACHINE_VARIABLES

DEADLINE = START + timedelta(seconds=3000, microseconds=5)


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path, game_id="g1")


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def record_of(layout):
    path = layout.game_dir / reset.RECORD_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return json.loads(path.read_text())


def leave_what_a_game_user_could_write(machine, layout):
    """What a game, and its user, leave behind: files in its home, an entry on each mount
    the reset sweeps, the message queues' among them, its runtime directory, a running
    process, a SysV IPC object of each kind, and the display's socket and lock. Each path is
    returned."""
    roots = [root for root, kind in mounted(layout).items() if kind != "proc"]
    left = [layout.home / ".wine-leftover", layout.prefix / "drive_c" / "save.dat",
            *(root / f"bh-left-{n}" for n, root in enumerate(roots)),
            roots[0] / "nested" / "deep.txt",
            layout.worker.parent / "run" / "user" / str(layout.run_uid) / "bus",
            layout.display_socket, layout.display_lock]
    for path in left:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("left by the last game")
    machine.processes = True
    for n, kind in enumerate(IPC_HEADERS, start=7):
        plant_ipc(layout, kind, n)
    return left


def lingering(paths):
    return [path for path in paths if path.exists()
            and path.read_text() == "left by the last game"]


def ipc_keys(layout):
    """The ID of every SysV IPC object left in the layout's tables."""
    return sorted(row.split()[1] for kind in IPC_HEADERS
                  for row in (layout.sysvipc / kind).read_text().split("\n")[1:] if row.strip())


def next_game(machine, layout, game_id, **arguments):
    """Bind the layout to the next game, as the controller's push does, and run it."""
    bind(layout, game_id)
    return run(machine, layout, game_id=game_id, **arguments)


def test_a_second_game_on_the_same_machine_starts_clean_and_runs(machine, layout):
    code, first, _ = run(machine, layout, deadline=DEADLINE)
    assert (code, first["state"]) == (0, "finished")
    first_dir, first_lock = layout.game_dir, (layout.harness / "private/environment.lock.json")
    first_environment = machine.watched[-1][1]
    left = leave_what_a_game_user_could_write(machine, layout)
    code, second, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, second["state"], second["stage"]) == (0, "finished", "episode")
    assert (second["game_id"], second["assignment"], second["worker_id"]) == ("g2", 1, "g2")
    # Setup ran once; the reset ran before each game.
    assert [c for c in machine.commands if c[:2] == ["cloud-init", "status"]] == [
        ["cloud-init", "status", "--wait"], ["cloud-init", "status", "--long"]]
    assert second["started_at"]["reset"] and first["started_at"]["reset"]
    # Nothing the last game's user could write survived to this game: the paths it left
    # are gone, or made anew by this game's own stages.
    assert not lingering(left) and ipc_keys(layout) == []
    assert machine.processes is False
    record = record_of(layout)
    assert record["result"] == "clean" and all(record["proofs"].values())
    uid, gid = str(layout.run_uid), str(layout.run_gid)
    assert record["game_user"] == {
        "uid": layout.run_uid, "gid": layout.run_gid, "machine": "reused",
        "lookups": {"passwd player": "found", f"passwd {uid}": "found",
                    "group player": "found", f"group {gid}": "found"}}
    # The first game's reset found no account, on a machine no game had run on.
    first_record = json.loads((first_dir / reset.RECORD_NAME).read_text())
    assert first_record["game_user"]["machine"] == "fresh"
    assert set(first_record["game_user"]["lookups"].values()) == {"absent"}
    # This game's user has the pinned numbers again.
    assert machine.passwd["player"][2:4] == [uid, gid] and machine.group["player"][2] == gid
    assert any(c[:2] == ["pkill", "--signal"] for c in machine.commands)
    # The earlier game keeps only its status and its reset record.
    assert sorted(p.name for p in first_dir.iterdir()) == ["reset.json", "status.json"]
    # The certified inputs and the runtime contract are the same: the harness and its native
    # lock, the runtime's copy and the machine's variables keep their paths.
    # The lock was written afresh, by this game's own `bh native lock`, at the same path.
    assert layout.harness / "private/environment.lock.json" == first_lock
    assert record["removed"]["harness"] == "deleted"
    assert json.loads(first_lock.read_text()) == {"lock": hashlib.sha256(BUNDLE).hexdigest()}
    variables = MACHINE_VARIABLES.values()
    assert {name: first_environment[name] for name in variables} == {
        name: machine.watched[-1][1][name] for name in variables}
    assert machine.watched[-1][1] == first_environment


def test_the_reset_ends_every_unit_and_rebuilds_the_user_and_harness(machine, layout):
    run(machine, layout, deadline=DEADLINE)
    del machine.commands[:], machine.stages[:]
    next_game(machine, layout, "g2", deadline=DEADLINE)
    reset_commands = [c for c, (_, stage) in zip(machine.commands, machine.stages, strict=True)
                      if stage == "reset"]
    uid, gid = str(layout.run_uid), str(layout.run_gid)
    # The packages the game starts with are read first; they change nothing.
    assert reset_commands[:6] == [
        ["dpkg-query", "-W", "-f", "${binary:Package}=${Version}\\n"],
        ["getent", "passwd", "player"], ["getent", "passwd", uid],
        ["getent", "group", "player"], ["getent", "group", gid],
        ["systemctl", "stop", *reset.UNITS]]
    # The home goes by path, after the plan cleared it, never by `userdel --remove`.
    assert ["userdel", worker.RUN_USER] in reset_commands
    assert not [c for c in reset_commands if "--remove" in c]
    # The user, the runner and the harness are made again from their checked archives, the
    # user and its group at the pinned numbers.
    made = [c for c in machine.commands if c[0] in ("groupadd", "useradd", "tar")]
    assert [c[0] for c in made] == ["tar", "tar", "groupadd", "useradd", "tar"]
    assert made[2:4] == [
        ["groupadd", "--gid", gid, "player"],
        ["useradd", "--uid", uid, "--gid", gid, "--home-dir", str(layout.home),
         "--create-home", "--shell", "/bin/bash", "player"]]


@pytest.mark.parametrize(("break_it", "unproved"), [
    (lambda machine, layout: setattr(machine, "listed_units", "bh-game-1a.service\n"), "units"),
    (lambda machine, layout: machine.exits.update({"userdel": 1}), "user"),
    (lambda machine, layout: machine.exits.update({"ipcrm": 1}), "sysv_objects"),
    (lambda machine, layout: layout.key_users.write_text(
        f"    0:    10 9/9\n{layout.run_uid:>5}:     1 1/1 1/200 9/20000\n"), "kernel_keys"),
    (lambda machine, layout: write_table(layout, {
        root: kind for root, kind in mounted(layout).items() if kind != "mqueue"}),
     "message_queues"),
], ids=["unit-survives", "user-survives", "ipc-survives",
        "key-held", "no-queue-mount"])
def test_a_reset_that_proves_less_fails_the_game_at_its_first_stage(machine, layout,
                                                                    break_it, unproved):
    run(machine, layout, deadline=DEADLINE)
    leave_what_a_game_user_could_write(machine, layout)
    break_it(machine, layout)
    del machine.watched[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["state"], status["stage"], status["reason"]) == (
        1, "failed", "reset", f"reset unproved: {unproved}")
    record = record_of(layout)
    assert record["result"] == "unproved" and record["proofs"][unproved] is False
    # Nothing of the game ran.
    assert machine.watched == [] and "bundle" not in status["started_at"]


def test_a_reset_that_cannot_check_fails_the_game_and_still_writes_its_record(machine,
                                                                             layout):
    run(machine, layout, deadline=DEADLINE)
    machine.processes = True
    machine.exits["pgrep"] = 2
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["stage"], status["reason"]) == (1, "reset", "pgrep exit 2")
    assert record_of(layout)["result"] == "failed"


def test_the_display_the_game_units_and_the_worker_end_by_the_games_deadline(machine,
                                                                            layout):
    run(machine, layout, deadline=DEADLINE)
    display = machine.started("bh-display-g1")
    timer = machine.started("bh-deadline-g1")
    # Whole seconds left at the display's stage, as the controller gives the worker's unit.
    assert "--property=RuntimeMaxSec=3000" in display
    assert timer[timer.index("--on-active=3000")] and "--timer-property=AccuracySec=1s" in timer
    # The timer stops every game unit the Linux bridge starts, which it leaves unbounded.
    assert timer[-3:] == ["systemctl", "stop", "bh-game-*.service"]
    # The next game's reset stops the earlier game's display and deadline as well.
    assert {"bh-display-*.service", "bh-deadline-*.timer"} <= set(reset.UNITS)


def test_the_reset_never_follows_a_link_out_of_a_swept_mount(machine, layout, tmp_path):
    run(machine, layout, deadline=DEADLINE)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the game user's to lose")
    (layout.worker.parent / "var-tmp" / "link").symlink_to(outside, target_is_directory=True)
    code, _, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert code == 0 and (outside / "keep.txt").read_text() == "not the game user's to lose"


def test_the_paths_a_certificate_and_its_lock_name_are_the_ones_before_games_had_their_own():
    # The lock binds the game's executable, its injector and mod tree under the runtime, and
    # the harness's private lock; the runtime contract names the home, the runner and the
    # prefix. Each keeps its path, rebuilt in place, as these literals pin.
    layout = worker.Layout()
    assert (layout.worker, layout.harness, layout.home, layout.game, layout.runners,
            layout.prefix, layout.evidence) == (
        Path("/var/lib/bh-worker"), Path("/var/lib/bh-worker/harness"), Path("/srv/player"),
        Path("/srv/player/game"), Path("/srv/player/runners"), Path("/srv/player/prefix"),
        Path("/srv/player/evidence"))
    setup = harness_setup.HarnessSetup(worker.Worker(None, layout), worker)
    assert (setup.harness, setup.bh, setup.uv, setup.archive) == (
        layout.harness, layout.harness / ".venv/bin/bh", Path("/var/lib/bh-worker/uv/uv"),
        Path("/var/lib/bh-worker/harness.tar.gz"))
    # Only what a game reports, and the files it alone reads, moved to its own directory.
    layout.bind("g1")
    assert (layout.status, layout.log, setup.evidence) == (
        Path("/var/lib/bh-worker/games/g1/status.json"),
        Path("/var/lib/bh-worker/games/g1/worker.log"),
        Path("/var/lib/bh-worker/games/g1/evidence.tar.gz"))


@pytest.mark.parametrize(("argv", "stage"), [
    (["game", "--game-id", "../g1"], "packages"),
    (["setup"], "packages"),
], ids=["bad-game", "bad-setup"])
def test_arguments_that_do_not_parse_are_reported_in_setups_status(tmp_path, argv, stage):
    # Before its arguments parse a game has no directory of its own, so its failure is
    # written where setup's is, with no identity: the controller then refuses it as no
    # status of the run's.
    layout = layout_in(tmp_path)
    layout.status, layout.log, layout.game_dir = layout.setup_status, layout.worker / "x", None
    machine = FakeMachine(layout, Clock())
    assert worker.main(argv, machine=machine, layout=layout) == 1
    status = json.loads(layout.setup_status.read_text())
    assert (status["state"], status["stage"], status["reason"]) == ("failed", stage,
                                                                    "bad arguments")
    # No game directory was made: only the one the layout was made with is there.
    assert "worker_id" not in status
    assert [path.name for path in layout.games.iterdir()] == ["run-1"]


def test_the_fake_machine_refuses_the_real_tables_and_roots(tmp_path):
    with pytest.raises(AssertionError):
        FakeMachine(worker.Layout(worker=tmp_path / "w", home=tmp_path / "h"), Clock())


def test_a_game_reports_setups_cloud_init_status(machine, layout):
    _, status, _ = run(machine, layout, deadline=DEADLINE)
    assert status["observed"]["cloud_init"] == "exit 0: status: done\nerrors: []\n"
    assert "packages" not in status["started_at"]
    setup = json.loads(layout.setup_status.read_text())
    assert (setup["state"], setup["worker_id"], "game_id" in setup) == ("finished", "g1", False)


def test_the_harness_leaves_are_swept_with_the_harness(machine, layout):
    harness_leaves(machine, layout, harness=[("private/linux-game/0123.stop.json", "{}")])
    run(machine, layout, deadline=DEADLINE)
    assert (layout.harness / "private/linux-game/0123.stop.json").exists()
    next_game(machine, layout, "g2", deadline=DEADLINE)
    # The second game's own episode leaves it again; the first's copy went with the reset.
    assert record_of(layout)["removed"]["harness"] == "deleted"


@pytest.mark.parametrize("code", [1, 3], ids=["getent-error", "getent-enumeration"])
def test_a_lookup_that_neither_finds_nor_rules_out_the_user_fails_before_removing(
        machine, layout, code):
    run(machine, layout, deadline=DEADLINE)
    left = leave_what_a_game_user_could_write(machine, layout)
    machine.exits["getent"] = code
    code_, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code_, status["stage"], status["reason"]) == (1, "reset", f"getent exit {code}")
    record = record_of(layout)
    assert record["result"] == "failed"
    assert record["game_user"]["lookups"] == {"passwd player": f"exit {code}"}
    # Nothing was removed: a failed lookup never reads as no account.
    assert lingering(left) == left and machine.processes


@pytest.mark.parametrize(("accounts", "mismatch"), [
    (lambda machine, uid, gid: machine.add_account("player", uid + 1, gid), "passwd player"),
    (lambda machine, uid, gid: machine.add_account("player", uid, gid + 1, group=False),
     "passwd player"),
    (lambda machine, uid, gid: machine.add_account("someone", uid, gid, group=False),
     "passwd {uid}"),
    (lambda machine, uid, gid: machine.group.update(player=["player", "x", str(gid + 1), ""]),
     "group player"),
    (lambda machine, uid, gid: machine.group.update(staff=["staff", "x", str(gid), ""]),
     "group {gid}"),
], ids=["user-at-another-uid", "user-in-another-group", "uid-under-another-name",
        "group-at-another-gid", "gid-under-another-name"])
def test_an_account_that_is_not_the_pinned_game_user_fails_the_reset(machine, layout,
                                                                     accounts, mismatch):
    run(machine, layout, deadline=DEADLINE)
    left = leave_what_a_game_user_could_write(machine, layout)
    machine.passwd.clear(), machine.group.clear()
    accounts(machine, layout.run_uid, layout.run_gid)
    del machine.commands[:], machine.stages[:]
    mismatch = mismatch.format(uid=layout.run_uid, gid=layout.run_gid)
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["stage"], status["reason"]) == (
        1, "reset", f"game user mismatch: {mismatch}")
    assert record_of(layout)["game_user"]["lookups"][mismatch] == "mismatch"
    # Nothing of another account's was touched.
    assert lingering(left) == left and machine.processes
    assert not [c for c in machine.commands if c[0] in ("userdel", "groupdel", "pkill", "ipcrm")
                or c[:2] == ["systemctl", "stop"]]


def test_a_missing_account_still_has_what_its_uid_left_removed(machine, layout):
    # The account went without its files (userdel without --remove): the reset finds what
    # it left by the pinned number.
    run(machine, layout, deadline=DEADLINE)
    left = leave_what_a_game_user_could_write(machine, layout)
    machine.passwd.clear(), machine.group.clear()
    del machine.commands[:], machine.stages[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["state"]) == (0, "finished")
    assert not lingering(left) and ipc_keys(layout) == [] and machine.processes is False
    assert ["pkill", "--signal", "KILL", "--uid", str(layout.run_uid)] in machine.commands
    record = record_of(layout)
    assert record["result"] == "clean"
    assert set(record["game_user"]["lookups"].values()) == {"absent"}
    assert record["game_user"]["machine"] == "reused"
    assert not any(c[0] in ("userdel", "groupdel") for c in machine.commands)


def test_the_reset_removes_the_sysv_objects_the_game_user_made_or_owns_and_no_other(
        machine, layout):
    run(machine, layout, deadline=DEADLINE)
    other = (layout.run_uid + 1, layout.run_gid + 1)
    plant_ipc(layout, "shm", 11)
    plant_ipc(layout, "sem", 12, owner=other)
    plant_ipc(layout, "msg", 13, creator=other)
    plant_ipc(layout, "shm", 14, owner=other, creator=other)
    code, _, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert code == 0 and ipc_keys(layout) == ["14"]
    assert [c for c in machine.commands if c[0] == "ipcrm"] == [
        ["ipcrm", "--shmem-id", "11"], ["ipcrm", "--semaphore-id", "12"],
        ["ipcrm", "--queue-id", "13"]]
    assert record_of(layout)["removed"]["sysv_objects"] == 3


def test_the_sweep_covers_every_mount_but_the_kernels_views(machine, layout):
    # A mount beyond /tmp, /var/tmp and /dev/shm, and the message queues', are swept; a
    # pseudo filesystem is left out by its type, whatever it holds.
    run(machine, layout, deadline=DEADLINE)
    under = layout.worker.parent
    swept = [under / "data" / "srv" / "left.txt", under / "mqueue" / "bh-queue"]
    view = under / "kernel-view" / "left.txt"
    for path in [*swept, view]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("left by the last game")
    code, _, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert code == 0 and not lingering(swept) and lingering([view]) == [view]
    assert not (under / "data" / "srv").exists()


def test_the_game_user_is_made_at_the_pinned_number_unless_a_test_moves_it(machine, layout):
    # 2000, not 1000, which cloud-init may give an image's default account.
    pinned = worker.Layout()
    assert (type(pinned.run_uid), pinned.run_uid, type(pinned.run_gid), pinned.run_gid) == (
        int, 2000, int, 2000)
    # The layout's own numbers, not the test's: what a worker's user stage runs.
    layout.run_uid, layout.run_gid = pinned.run_uid, pinned.run_gid
    run(machine, layout, deadline=DEADLINE)
    assert [c for c in machine.commands if c[0] in ("groupadd", "useradd")] == [
        ["groupadd", "--gid", "2000", "player"],
        ["useradd", "--uid", "2000", "--gid", "2000", "--home-dir", str(layout.home),
         "--create-home", "--shell", "/bin/bash", "player"]]


def test_an_image_account_at_1000_is_neither_a_mismatch_nor_swept(machine, layout):
    # An image's default account, such as cloud-init's `ubuntu` at 1000, is no concern of
    # the reset's: it looks up only `player` and the pinned number. The test's own files
    # stand for that account's, at a number the layout no longer pins.
    machine.add_account("ubuntu", layout.run_uid, layout.run_gid)
    kept = layout.worker.parent / "tmp" / "ubuntu-file"
    kept.write_text("the image account's")
    layout.run_uid, layout.run_gid = worker.Layout().run_uid, worker.Layout().run_gid
    run(machine, layout, deadline=DEADLINE)
    del machine.commands[:], machine.stages[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["state"]) == (0, "finished")
    assert record_of(layout)["result"] == "clean"
    assert kept.read_text() == "the image account's" and "ubuntu" in machine.passwd
    assert not [c for c in machine.commands if c[:2] == ["getent", "passwd"]
                and c[2] not in ("player", "2000")]


def test_an_entry_that_goes_while_the_sweep_reads_it_is_skipped(tmp_path, monkeypatch):
    # A live machine's /run or /tmp changes under the walk: what went is not left, and
    # never fails the reset.
    assert reset.entries_of(tmp_path / "never-there") == []
    (tmp_path / "stays").write_text("x")
    real = reset.os.scandir

    @contextmanager
    def scandir(path):
        with real(path) as entries:
            yield [*entries, Gone(str(tmp_path / "goes"))]

    monkeypatch.setattr(reset.os, "scandir", scandir)
    assert [Path(path).name for _, path in reset.entries_of(tmp_path)] == ["stays"]


class Gone:
    """An entry listed, then deleted before its status is read."""

    def __init__(self, path):
        self.path = path

    def stat(self, *, follow_symlinks=True):
        raise FileNotFoundError(self.path)


def test_a_failed_unit_is_cleared_so_the_next_reset_proves_none_listed(machine, layout):
    # A game unit that failed stays listed after its stop until its failure is cleared.
    run(machine, layout, deadline=DEADLINE)
    machine.failed_units = {"bh-game-1a.service", "bh-display-g1.service"}
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["state"]) == (0, "finished")
    assert record_of(layout)["proofs"]["units"] is True and machine.failed_units == set()
    assert ["systemctl", "reset-failed", *reset.UNITS] in machine.commands


def assert_no_delete_started(machine, planted):
    """Every planted file is still there, and no account, group or IPC object went."""
    assert lingering(planted) == planted
    assert not [c for c in machine.commands if c[0] in ("userdel", "groupdel", "ipcrm")]


@pytest.mark.parametrize(("where", "refusal"), [
    (lambda layout: layout.home, "mount under home"),
    (lambda layout: layout.home / "m", "mount under home"),
    (lambda layout: layout.harness / "m", "mount under harness"),
    (lambda layout: layout.staging / "m", "mount under staging"),
    (lambda layout: layout.worker.parent / "data" / "left" / "m", "mount under owned"),
    (lambda layout: layout.games / "g1" / "kept" / "m", "mount under earlier"),
    (lambda layout: layout.worker.parent / "data" / "m", "owned mount"),
], ids=["home-is-one", "under-home", "under-harness", "under-staging", "under-owned",
        "under-earlier", "owned-mount"])
def test_a_mount_at_or_under_anything_planned_refuses_the_reset_before_any_delete(
        machine, layout, where, refusal):
    # Each mount point here is a plain directory on the test's own filesystem: one the table
    # lists is a boundary all the same, as a bind mount on the same device would be.
    run(machine, layout, deadline=DEADLINE)
    point = where(layout)
    planted = [*leave_what_a_game_user_could_write(machine, layout), point / "inside.txt",
               point.parent / "beside.txt"]
    for path in planted[-2:]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("left by the last game")
    write_table(layout, {**mounted(layout), point: "ext4"})
    del machine.commands[:], machine.stages[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert_no_delete_started(machine, planted)
    assert (code, status["stage"], status["reason"]) == (
        1, "reset", f"reset boundary: {refusal}")
    record = record_of(layout)
    assert (record["result"], record["drain"], record["refused"]) == (
        "failed", "clean", f"reset boundary: {refusal}")
    assert record["planned"]["mounts"] == len(mounted(layout)) + 1
    assert "removed" not in record


def test_a_directory_at_the_display_socket_refuses_the_reset_before_any_delete(machine,
                                                                               layout):
    # The display's socket and lock are unlinked, never deleted as trees.
    run(machine, layout, deadline=DEADLINE)
    left = leave_what_a_game_user_could_write(machine, layout)
    layout.display_socket.unlink()
    layout.display_socket.mkdir()
    inside = layout.display_socket / "inside.txt"
    inside.write_text("left by the last game")
    planted = [path for path in left if path != layout.display_socket] + [inside]
    del machine.commands[:], machine.stages[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert_no_delete_started(machine, planted)
    assert (code, status["stage"], status["reason"]) == (
        1, "reset", "reset boundary: display not a file")
    assert record_of(layout)["refused"] == "reset boundary: display not a file"


def earlier_mounted(layout, tmp_path):
    write_table(layout, {**mounted(layout), layout.games / "g1": "ext4"})


def earlier_linked(layout, tmp_path):
    (layout.games / "g1").rename(tmp_path / "g1-target")
    (layout.games / "g1").symlink_to(tmp_path / "g1-target", target_is_directory=True)


def games_mounted(layout, tmp_path):
    write_table(layout, {**mounted(layout), layout.games: "ext4"})


@pytest.mark.parametrize("break_it", [
    earlier_mounted, earlier_linked,
    lambda layout, tmp_path: (layout.games / "stray.txt").write_text("stray"),
    games_mounted,
], ids=["earlier-game-is-a-mount", "earlier-game-is-a-link", "stray-file", "games-mounted"])
def test_an_earlier_game_that_is_not_a_plain_directory_refuses_before_any_delete(
        machine, layout, tmp_path, break_it):
    run(machine, layout, deadline=DEADLINE)
    kept = layout.games / "g1" / "kept" / "x.txt"
    kept.parent.mkdir()
    kept.write_text("left by the last game")
    planted = leave_what_a_game_user_could_write(machine, layout)
    break_it(layout, tmp_path)
    # The link's target holds the earlier game's files once it is linked.
    planted.append((layout.games / "g1").resolve() / "kept" / "x.txt")
    del machine.commands[:], machine.stages[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert_no_delete_started(machine, planted)
    assert (code, status["stage"], status["reason"]) == (
        1, "reset", "reset boundary: earlier game not a plain directory")
    assert record_of(layout)["refused"] == status["reason"]


def test_a_mount_that_only_shares_a_prefix_with_the_home_is_not_beneath_it(machine,
                                                                          layout):
    assert not reset.beneath("/srv/player2", "/srv/player")
    assert reset.beneath("/srv/player/m", "/srv/player") and reset.beneath("/srv", "/srv")
    run(machine, layout, deadline=DEADLINE)
    beside = layout.home.parent / (layout.home.name + "2")
    beside.mkdir()
    write_table(layout, {**mounted(layout), beside: "ext4"})
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["state"]) == (0, "finished")
    assert record_of(layout)["result"] == "clean" and beside.is_dir()


def test_a_drain_that_never_empties_stops_the_reset_before_any_delete(machine, layout):
    run(machine, layout, deadline=DEADLINE)
    planted = leave_what_a_game_user_could_write(machine, layout)
    machine.stubborn = True
    del machine.commands[:], machine.stages[:]
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert_no_delete_started(machine, planted)
    assert ipc_keys(layout) != [] and machine.processes
    assert (code, status["stage"], status["reason"]) == (
        1, "reset", "reset drain failed: processes")
    record = record_of(layout)
    assert (record["result"], record["drain"]) == ("failed", "processes remain")
    assert not {"planned", "removed", "proofs"} & set(record)


def test_a_process_that_appears_after_the_drain_fails_the_processes_proof(machine, layout):
    run(machine, layout, deadline=DEADLINE)
    real = machine.run

    def respawning(argv, **arguments):
        if argv[0] == "userdel":
            machine.processes = True
        return real(argv, **arguments)

    machine.run = respawning
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["reason"]) == (1, "reset unproved: processes")
    assert record_of(layout)["drain"] == "clean"


@pytest.mark.parametrize("reason", [
    "reset drain failed: processes", "reset boundary: owned mount",
    "reset boundary: mount under home", "reset boundary: mount under earlier",
    "reset boundary: display not a file",
    "reset boundary: earlier game not a plain directory",
    "reset unproved: kernel_keys", "game user mismatch: passwd player",
    "game user mismatch: group 2000"])
def test_a_reset_failure_keeps_its_name_in_a_closed_status(reason):
    assert check.closed(reason) == reason
    assert check.closed("reset boundary: mount under /srv") == check.FALLBACK


def test_the_message_queue_proof_reads_the_table_again(machine, layout):
    # The queues' mount is in the table the plan reads, and gone from the one read for the
    # proofs: the proof must fail.
    run(machine, layout, deadline=DEADLINE)
    plant_ipc(layout, "msg", 21)
    real = machine.run

    def unmounting(argv, **arguments):
        if argv[0] == "ipcrm":
            write_table(layout, {root: kind for root, kind in mounted(layout).items()
                                 if kind != "mqueue"})
        return real(argv, **arguments)

    machine.run = unmounting
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert (code, status["reason"]) == (1, "reset unproved: message_queues")
    assert record_of(layout)["proofs"]["message_queues"] is False


def test_the_walk_neither_takes_nor_enters_a_listed_mount_point_or_a_pruned_path(
        tmp_path, monkeypatch):
    root = tmp_path / "root"
    for path in (root / "home" / "deep", root / "mnt" / "inner", root / "other" / "deep"):
        path.mkdir(parents=True)
    seen, scandir = [], os.scandir

    def watched(path):
        seen.append(str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", watched)
    entries, mount_points = reset.owned(
        [str(root)], os.getuid(), os.getgid(), {str(root), str(root / "mnt")},
        pruned={str(root / "home")})
    monkeypatch.undo()
    # The owned directory goes whole; the mount point is held apart; neither the mount point
    # nor the pruned home is entered.
    assert (entries, mount_points) == ([str(root / "other")], [str(root / "mnt")])
    assert seen == [str(root)]


@pytest.mark.parametrize(("polls", "held"), [(3, False), (None, True)],
                         ids=["collected-after-polls", "never-collected"])
def test_the_key_count_is_read_again_until_the_kernel_collects_it(machine, layout, polls,
                                                                  held):
    # The kernel drops an ended process's keys a little after it ends: the proof waits for
    # the UID's row to go, up to 15 seconds, then fails closed.
    run(machine, layout, deadline=DEADLINE)
    counted = layout.key_users.read_text()
    layout.key_users.write_text(counted + f"{layout.run_uid:>5}:     1 1/1 1/200 9/20000\n")
    sleeps, sleep = [], machine.sleep

    def counting(seconds):
        sleeps.append(seconds)
        if polls is not None and len(sleeps) == polls:
            layout.key_users.write_text(counted)
        sleep(seconds)

    machine.sleep = counting
    code, status, _ = next_game(machine, layout, "g2", deadline=DEADLINE)
    assert record_of(layout)["proofs"]["kernel_keys"] is not held
    if held:
        assert (code, status["reason"]) == (1, "reset unproved: kernel_keys")
        assert sum(sleeps) >= 15
    else:
        assert (code, status["state"]) == (0, "finished") and len(sleeps) >= polls


def test_reset_refusal_reaches_controller_without_game_failure_handling(machine, layout, capsys):
    assert run(machine, layout, deadline=DEADLINE)[0] == 0
    machine.listed_units = "bh-game-1a.service\n"
    capsys.readouterr()
    result = worker.main(["reset", "g2", "1", "g1", "g1"], machine=machine, layout=layout)
    assert result == 1
    assert capsys.readouterr().out.splitlines()[-1] == "RESET_PROOF_UNITS"
    assert set(record_of(layout)["proofs"]) == set(reset.PROOFS)


@pytest.mark.parametrize("tamper", [False, True])
def test_controller_reset_before_inputs_and_bound_proof(machine, layout, capsys, tamper):
    assert run(machine, layout, deadline=DEADLINE)[0] == 0
    left = leave_what_a_game_user_could_write(machine, layout)
    controller_reset = worker.Worker(machine, layout, machine.clock)
    assert worker.reset_for_next(controller_reset, ["g2", "1", "g1", "g1"]) == 0
    proof = capsys.readouterr().out.strip().splitlines()[-1]
    assert not lingering(left)
    assert not (layout.game_dir / "certificate.json").exists()
    assert proof == hashlib.sha256((layout.game_dir / "reset.json").read_bytes()).hexdigest()
    bind(layout, "g2")
    if tamper:
        (layout.game_dir / "reset.json").write_text("{}")
    code, final, _ = run(machine, layout, setup=False, worker_id="g1", deadline=DEADLINE,
                         episode=["--reset-sha256", proof])
    if tamper:
        assert code != 0 and final["stage"] == "reset"
    else:
        assert (code, final["state"]) == (0, "finished")

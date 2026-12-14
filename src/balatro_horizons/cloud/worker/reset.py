"""The reset before every game: whatever the game's user could write is removed and proved
gone, and what an earlier game left as root is cleared, before this game's own stages
rebuild the home, the runtime, the runner and the harness from their checked archives.

Only the packages and the checked downloads that setup installed persist. The game user
always has the layout's pinned UID and GID, so the reset finds what an earlier game left by
that number, whether or not the account is still there. It first looks the user and its
group up by name and by number: an account found must be the game user at the pinned
numbers, and a lookup that neither finds nor rules out an account fails the reset. It then
stops every game, display and deadline unit and ends every process of the pinned UID; if
any is left, it stops there. It then reads the mount table once and plans what it deletes:
the home, the harness, which holds the native lock, and the bundle's staging by path, and
every entry the pinned UID or GID owns on every mounted filesystem but the kernel's views.
Every mount point is a boundary: one the user owns, or one at or under anything planned for
deletion, refuses the reset before a thing is deleted. It then deletes the account and its
group, everything planned, the display's socket and lock and every SysV IPC object either
made or owns, and empties each earlier game's directory but its status and its own reset
record. It then proves each is gone, and that the pinned UID holds no kernel key,
and writes its record, root-only in this game's directory: the lookups, what it removed
and what it proved. A reset that fails, or proves anything less than all of it, fails the
game's first stage, and the controller retires the worker.

The worker loads this file by its path for every game and hands it the worker and the
worker's module. It uses only the standard library and imports nothing from the
controller's package.
"""

import json
import os
import re
import shutil
import stat
from pathlib import Path

# A game's units: the Linux bridge's game units, its display, and its deadline's timer and
# the stop that timer starts.
UNITS = ("bh-game-*.service", "bh-display-*.service", "bh-deadline-*.timer",
         "bh-deadline-*.service")
# How long the game user's processes may take to end once killed.
PROCESS_SECONDS = 30
# How long the kernel may take to collect the keys of the processes that ended.
KEY_SECONDS = 15
RECORD_NAME = "reset.json"
# What an earlier game's directory keeps: what it reported and how its reset went.
KEPT = ("status.json", RECORD_NAME)
# `getent` finds the key (0) or finds no such key (2); any other exit fails the reset.
FOUND, ABSENT = 0, 2
# The filesystem types the owner sweep leaves out, and why nothing the game user leaves
# there outlives the game or needs the sweep. Every other mount is swept, the POSIX message
# queues' (mqueue) among them.
NOT_SWEPT = {
    "proc": "a view of the processes, which the processes proof covers",
    "sysfs": "the kernel's objects, which only root writes",
    "securityfs": "the security modules' interface, which only root writes",
    "debugfs": "the kernel's debug interface, which only root writes",
    "tracefs": "the kernel's tracing interface, which only root writes",
    "configfs": "the kernel's configuration interface, which only root writes",
    "pstore": "the kernel's crash records, which only the kernel writes",
    "efivarfs": "the firmware's variables, which only root writes",
    "bpf": "pinned BPF objects, which only root may pin",
    "fusectl": "FUSE's control files, which only root writes",
    "binfmt_misc": "the kernel's executable formats, which only root registers",
    "cgroup": "the units' control groups, which the units proof covers",
    "cgroup2": "the units' control groups, which the units proof covers",
    "devpts": "the processes' terminals, which end with the processes",
    "autofs": "a mount trigger; what it mounts is listed and swept on its own",
    "squashfs": "a read-only image",
}
# Each SysV IPC kind's file under the layout's sysvipc directory: its ID column and the
# `ipcrm` option that removes it.
SYSV = {"shm": ("shmid", "--shmem-id"), "sem": ("semid", "--semaphore-id"),
        "msg": ("msqid", "--queue-id")}
ESCAPED = re.compile(r"\\([0-7]{3})")


# The controller and the standalone worker share this closed vocabulary. Never
# persist remote console output, paths, account names or exception text.
PROOFS = ("units", "processes", "user", "group", "home", "harness", "staging",
          "owned_entries", "owned_mounts", "message_queues", "sysv_objects", "kernel_keys",
          "display_socket", "display_lock", "earlier_games")
REFUSALS = {
    **{f"reset unproved: {name}": f"RESET_PROOF_{name.upper()}" for name in PROOFS},
    "reset drain failed: processes": "RESET_PROCESSES_REMAIN",
    "reset boundary: owned mount": "RESET_OWNED_MOUNT",
    "reset boundary: display not a file": "RESET_DISPLAY_BOUNDARY",
    "reset boundary: earlier game not a plain directory": "RESET_GAME_BOUNDARY",
    **{f"reset boundary: mount under {name}": f"RESET_MOUNT_UNDER_{name.upper()}"
       for name in ("home", "harness", "staging", "owned", "earlier")},
    "previous game not finished": "RESET_PREVIOUS_GAME",
    "bad arguments": "RESET_ARGUMENTS",
    "game user mismatch": "RESET_ACCOUNT_MISMATCH",
    "lookup": "RESET_ACCOUNT_LOOKUP",
    "filesystem": "RESET_FILESYSTEM",
    "other": "RESET_UNVERIFIED",
}


def refusal(error):
    if isinstance(error, OSError):
        return REFUSALS["filesystem"]
    message = str(error)
    if message.startswith("game user mismatch:"):
        return REFUSALS["game user mismatch"]
    if message.startswith("getent "):
        return REFUSALS["lookup"]
    return REFUSALS.get(message, REFUSALS["other"])


class Reset:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its failure, its run user and its writes.
        self.base = base
        self.layout = worker.layout
        self.machine = worker.machine

    def run(self):
        """Look up, drain, plan, remove, then prove; the record is written either way, and a
        failed or partial proof fails the stage under the first proof it lacks."""
        layout = self.layout
        uid, gid = layout.run_uid, layout.run_gid
        lookups = {}
        record = {**self.base.identity(self.worker.job),
                  "started_at": self.worker.clock().isoformat(), "result": "failed",
                  "game_user": {"uid": uid, "gid": gid, "lookups": lookups,
                                "machine": "reused" if self.earlier_games() else "fresh"}}
        try:
            found = self.accounts(lookups)
            self.machine.run(["systemctl", "stop", *UNITS], check=False)
            # A unit that failed stays listed after its stop until its failure is cleared.
            self.machine.run(["systemctl", "reset-failed", *UNITS], check=False)
            # Nothing is deleted while the game user could still write or mount.
            drained = self.end_processes(uid)
            record["drain"] = "clean" if drained else "processes remain"
            if not drained:
                raise self.base.StageFailed("reset drain failed: processes")
            plan = self.plan(record)
            # The home goes by path below, after the plan cleared it, never by userdel.
            if found["passwd"]:
                self.machine.run(["userdel", self.base.RUN_USER], check=False)
            # userdel deletes the user's own group with it; a group left alone goes here.
            if found["group"]:
                self.machine.run(["groupdel", self.base.RUN_USER], check=False)
            record["removed"] = self.delete(*plan)
            proofs = record["proofs"] = self.proofs()
            unproved = [name for name, held in proofs.items() if not held]
            record["result"] = "unproved" if unproved else "clean"
        finally:
            self.base.write_private(layout.game_dir / RECORD_NAME,
                                    json.dumps(record, sort_keys=True))
        if unproved:
            raise self.base.StageFailed(f"reset unproved: {unproved[0]}")

    def accounts(self, lookups):
        """Whether the game user's account and group are there, each looked up by name and
        by number, every outcome noted in `lookups`. An account found must be the game user
        at the pinned numbers; anything else fails the reset before it removes a thing."""
        name, layout = self.base.RUN_USER, self.layout
        found = {}
        # Both entries name the account and then its number, third: a passwd entry's UID,
        # then its GID, or a group entry's GID.
        expected = {"passwd": [str(layout.run_uid), str(layout.run_gid)],
                    "group": [str(layout.run_gid)]}
        for database, numbers in expected.items():
            by_name = self.lookup(lookups, database, name)
            by_number = self.lookup(lookups, database, numbers[0])
            for key, entry in ((name, by_name), (numbers[0], by_number)):
                if entry is not None and (entry[0] != name
                                          or entry[2:2 + len(numbers)] != numbers):
                    lookups[f"{database} {key}"] = "mismatch"
                    raise self.base.StageFailed(f"game user mismatch: {database} {key}")
            found[database] = by_name is not None or by_number is not None
        return found

    def lookup(self, lookups, database, key):
        """The entry's fields, or None when `getent` finds no such key; any other exit
        fails the reset, so a failed lookup never reads as no account."""
        found = self.machine.run(["getent", database, key], check=False)
        code = found.returncode
        lookups[f"{database} {key}"] = ("found" if code == FOUND else
                                        "absent" if code == ABSENT else f"exit {code}")
        if code == ABSENT:
            return None
        if code != FOUND:
            raise self.base.StageFailed(f"getent exit {code}")
        return found.stdout.decode().split("\n")[0].split(":")

    def plan(self, record):
        """What the reset will delete, read from one mount table after the drain, and the
        refusal of any of it that is a mount point or holds one, before a thing is deleted.
        Every mount point in the table is a boundary, by its place in the table alone."""
        layout = self.layout
        table = mounts(layout.mounts)
        points = {point for _, _, point, _ in table}
        targets = {"home": layout.home, "harness": layout.harness, "staging": layout.staging}
        entries, mount_points = owned(swept(table), layout.run_uid, layout.run_gid, points,
                                      pruned={str(path) for path in targets.values()})
        # Each earlier game's container is checked before its children are listed: a link
        # or a mount there would hide everything listed beneath it from the check below.
        if not self.earlier_plain(points):
            record["refused"] = "reset boundary: earlier game not a plain directory"
            raise self.base.StageFailed(record["refused"])
        earlier = self.earlier_entries()
        record["planned"] = {"mounts": len(table), "owned_entries": len(entries),
                             "owned_mounts": len(mount_points),
                             "earlier_game_entries": len(earlier)}
        groups = [*((name, [path]) for name, path in targets.items()),
                  ("owned", entries), ("earlier", earlier)]
        refusal = "reset boundary: owned mount" if mount_points else next(
            (f"reset boundary: mount under {name}" for name, paths in groups
             for path in paths if any(beneath(point, path) for point in points)), None)
        # The display's socket and lock are unlinked, never deleted as trees.
        if not refusal and any(os.path.isdir(path) and not os.path.islink(path)
                               for path in (layout.display_socket, layout.display_lock)):
            refusal = "reset boundary: display not a file"
        if refusal:
            record["refused"] = refusal
            raise self.base.StageFailed(refusal)
        return entries, earlier

    def delete(self, entries, earlier):
        """Delete what the plan cleared; what went, by kind."""
        layout = self.layout
        removed = {
            "home": remove(layout.home), "harness": remove(layout.harness),
            "staging": remove(layout.staging),
            # By name as well as by owner: a display killed hard leaves both, and its lock
            # would stop the next display.
            "display_socket": remove(layout.display_socket, recursive=False),
            "display_lock": remove(layout.display_lock, recursive=False),
            "owned_entries": [remove(path) for path in entries].count("deleted")}
        objects = self.sysv_objects()
        for option, key in objects:
            self.machine.run(["ipcrm", option, key], check=False)
        return removed | {"sysv_objects": len(objects),
                          "earlier_game_entries": [remove(path) for path in earlier
                                                   ].count("deleted")}

    def end_processes(self, uid):
        """Kill every process of the game's user until none is left or the time runs out;
        whether none is left."""
        for _ in range(PROCESS_SECONDS * 2):
            if not self.processes(uid):
                return True
            self.machine.run(["pkill", "--signal", "KILL", "--uid", str(uid)], check=False)
            self.machine.sleep(0.5)
        return not self.processes(uid)

    def processes(self, uid):
        """Whether the user has any process. A check that fails raises, so it never reads as
        none."""
        code = self.machine.run(["pgrep", "--uid", str(uid)], check=False).returncode
        if code not in (0, 1):
            raise self.base.StageFailed(f"pgrep exit {code}")
        return code == 0

    def sysv_objects(self):
        """Each SysV IPC object the pinned UID or GID made or owns, as the `ipcrm` option and
        ID that remove it. A table that can't be read fails the reset."""
        layout, found = self.layout, []
        for kind, (column, option) in SYSV.items():
            header, *rows = (layout.sysvipc / kind).read_text().split("\n")
            names = header.split()
            for row in filter(str.strip, rows):
                fields = dict(zip(names, row.split(), strict=True))
                if (layout.run_uid in (int(fields["uid"]), int(fields["cuid"]))
                        or layout.run_gid in (int(fields["gid"]), int(fields["cgid"]))):
                    found.append((option, fields[column]))
        return found

    def kernel_keys(self):
        """Whether the pinned UID still holds a kernel key once the kernel has had time to
        collect what its ended processes held, which it does a little after they end: the
        count is read again until the UID's row goes, for up to KEY_SECONDS."""
        for _ in range(KEY_SECONDS * 2):
            if not self.keys_counted():
                return False
            self.machine.sleep(0.5)
        return self.keys_counted()

    def keys_counted(self):
        """Whether the kernel's per-user key count lists the pinned UID."""
        rows = self.layout.key_users.read_text().split("\n")
        return any(row.split(":")[0].strip() == str(self.layout.run_uid)
                   for row in rows if row.strip())

    def earlier_games(self):
        games = self.layout.games
        return [game for game in sorted(games.iterdir()) if game != self.layout.game_dir
                ] if games.is_dir() else []

    def earlier_plain(self, points):
        """Whether the games root, if there, and each entry in it but this game's own are
        directories, by their own status, never a link's, and none is a mount point."""
        games = self.layout.games
        if not os.path.lexists(games):
            return True
        if not plain(games, points):
            return False
        return all(plain(entry, points) for entry in games.iterdir()
                   if entry != self.layout.game_dir)

    def earlier_entries(self):
        """What every other game's directory holds but what it keeps."""
        return [entry for game in self.earlier_games()
                for entry in sorted(game.iterdir()) if entry.name not in KEPT]

    def proofs(self):
        """Each thing the next game must not inherit, read again after the removal, against
        a mount table read again too."""
        layout = self.layout
        uid, gid = layout.run_uid, layout.run_gid
        listed = self.machine.run(["systemctl", "list-units", "--all", "--plain",
                                   "--no-legend", *UNITS]).stdout.decode()
        account = self.accounts({})
        table = mounts(layout.mounts)
        entries, mount_points = owned(swept(table), uid, gid,
                                      {point for _, _, point, _ in table})
        return {
            "units": not listed.strip(),
            "processes": not self.processes(uid),
            "user": not account["passwd"],
            "group": not account["group"],
            "home": not os.path.lexists(layout.home),
            "harness": not os.path.lexists(layout.harness),
            "staging": not os.path.lexists(layout.staging),
            "owned_entries": not entries,
            # A mount the user owns, such as a login's runtime directory, can't be deleted
            # by the sweep: it fails the reset.
            "owned_mounts": not mount_points,
            "message_queues": any(kind == "mqueue" for *_, kind in table),
            "sysv_objects": not self.sysv_objects(),
            "kernel_keys": not self.kernel_keys(),
            "display_socket": not os.path.lexists(layout.display_socket),
            "display_lock": not os.path.lexists(layout.display_lock),
            "earlier_games": not self.earlier_entries(),
        }


def mounts(path):
    """Each mount in a mountinfo table, as its mount ID, its parent's ID, its mount point
    and its filesystem type."""
    table = []
    for line in filter(str.strip, path.read_text().split("\n")):
        fields = line.split()
        point = ESCAPED.sub(lambda found: chr(int(found[1], 8)), fields[4])
        table.append((fields[0], fields[1], point, fields[fields.index("-") + 1]))
    return table


def swept(table):
    """The mount points the owner sweep walks: every mount whose type it doesn't leave out."""
    return sorted({point for _, _, point, kind in table if kind not in NOT_SWEPT})


def beneath(point, path):
    """Whether a mount point is `path` or lies under it, compared by whole components."""
    point, path = Path(point), Path(path)
    return point == path or path in point.parents


def plain(path, points):
    """Whether `path` is a directory, not a link, and no mount point in `points`."""
    return stat.S_ISDIR(os.lstat(path).st_mode) and str(path) not in points


def owns(status, uid, gid):
    return status.st_uid == uid or status.st_gid == gid


def owned(roots, uid, gid, points, pruned=()):
    """The entries under `roots` that `uid` or `gid` owns, the shallowest of each branch
    only: what the user owns goes whole; and, apart, each mount point beneath a root that
    they own. Whatever `points` lists is a mount point, whatever its device: none is taken
    or entered, and each is walked as a root of its own, or left out. No link is followed,
    and the `pruned` paths, which go by path, are neither taken nor entered."""
    found, mount_points = set(), set()
    for root in roots:
        pending = [root]
        while pending:
            for status, path in entries_of(pending.pop()):
                if path in points:
                    if owns(status, uid, gid):
                        mount_points.add(path)
                elif path in pruned:
                    continue
                elif owns(status, uid, gid):
                    found.add(path)
                elif stat.S_ISDIR(status.st_mode):
                    pending.append(path)
    return sorted(found), sorted(mount_points)


def entries_of(directory):
    """Each entry in a directory, with its own status, never a link's target's. A directory
    or entry that goes while it is read is skipped: what is gone is not left."""
    try:
        with os.scandir(directory) as entries:
            listed = list(entries)
    except FileNotFoundError:
        return []
    found = []
    for entry in listed:
        try:
            found.append((entry.stat(follow_symlinks=False), entry.path))
        except FileNotFoundError:
            continue
    return found


def remove(path, recursive=True):
    """Delete a file, a link or, when `recursive`, a whole tree, never following a link;
    "deleted", or "absent" when there was nothing. Without `recursive`, a directory is
    unlinked, which fails, so no tree goes."""
    path = str(path)
    if not os.path.lexists(path):
        return "absent"
    if recursive and os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    return "deleted"

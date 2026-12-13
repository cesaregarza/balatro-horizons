"""The reset before every game: whatever the game's user could write is removed and proved
gone, and what an earlier game left as root is cleared, before this game's own stages
rebuild the home, the runtime, the runner and the harness from their checked archives.

Only the packages and the checked downloads that setup installed persist. The game user
always has the layout's pinned UID and GID, so the reset finds what an earlier game left by
that number, whether or not the account is still there. It first looks the user and its
group up by name and by number: an account found must be the game user at the pinned
numbers, and a lookup that neither finds nor rules out an account fails the reset. It then
stops every game, display and deadline unit, ends every process of the pinned UID, deletes
the account with its home and its group, and deletes every entry the pinned UID or GID owns
on every mounted filesystem but the kernel's views, every SysV IPC object either made or
owns, the harness, which holds the native lock, the display's socket and lock and the
bundle's staging, and empties each earlier game's directory but its status and its own
reset record. It then proves each is gone, and that the pinned UID holds no kernel key,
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


class Reset:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its failure, its run user and its writes.
        self.base = base
        self.layout = worker.layout
        self.machine = worker.machine

    def run(self):
        """Look up, remove, then prove; the record is written either way, and a failed or
        partial proof fails the stage under the first proof it lacks."""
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
            self.end_processes(uid)
            if found["passwd"]:
                self.machine.run(["userdel", "--remove", self.base.RUN_USER], check=False)
            # userdel deletes the user's own group with it; a group left alone goes here.
            if found["group"]:
                self.machine.run(["groupdel", self.base.RUN_USER], check=False)
            # What goes by path goes first, so the owner walk never enters the harness's
            # environment or the home.
            removed = record["removed"] = {
                "home": remove(layout.home), "harness": remove(layout.harness),
                "staging": remove(layout.staging),
                # By name as well as by owner: a display killed hard leaves both, and its
                # lock would stop the next display.
                "display_socket": remove(layout.display_socket),
                "display_lock": remove(layout.display_lock)}
            table = mounts(layout.mounts)
            entries, _ = owned(swept(table), uid, gid)
            objects = self.sysv_objects()
            for option, key in objects:
                self.machine.run(["ipcrm", option, key], check=False)
            removed |= {
                "owned_entries": [remove(path) for path in entries].count("deleted"),
                "sysv_objects": len(objects),
                "earlier_game_entries": self.clear_earlier_games()}
            proofs = record["proofs"] = self.proofs(table)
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

    def end_processes(self, uid):
        """Kill every process of the game's user until none is left or the time runs out;
        the proof reads them again either way."""
        for _ in range(PROCESS_SECONDS * 2):
            if not self.processes(uid):
                return
            self.machine.run(["pkill", "--signal", "KILL", "--uid", str(uid)], check=False)
            self.machine.sleep(0.5)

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

    def clear_earlier_games(self):
        """Empty every other game's directory but what it keeps; how many entries went."""
        removed = 0
        for path in self.earlier_entries():
            remove(path)
            removed += 1
        return removed

    def earlier_entries(self):
        return [entry for game in self.earlier_games()
                for entry in sorted(game.iterdir()) if entry.name not in KEPT]

    def proofs(self, table):
        """Each thing the next game must not inherit, read again after the removal."""
        layout = self.layout
        uid, gid = layout.run_uid, layout.run_gid
        listed = self.machine.run(["systemctl", "list-units", "--all", "--plain",
                                   "--no-legend", *UNITS]).stdout.decode()
        account = self.accounts({})
        entries, mount_points = owned(swept(mounts(layout.mounts)), uid, gid)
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
            "message_queues": any(kind == "mqueue" for _, kind in table),
            "sysv_objects": not self.sysv_objects(),
            "kernel_keys": not self.kernel_keys(),
            "display_socket": not os.path.lexists(layout.display_socket),
            "display_lock": not os.path.lexists(layout.display_lock),
            "earlier_games": not self.earlier_entries(),
        }


def mounts(path):
    """Each mount in a mountinfo table, as its mount point and filesystem type."""
    table = []
    for line in filter(str.strip, path.read_text().split("\n")):
        fields = line.split()
        point = ESCAPED.sub(lambda found: chr(int(found[1], 8)), fields[4])
        table.append((point, fields[fields.index("-") + 1]))
    return table


def swept(table):
    """The mount points the owner sweep walks: every mount whose type it doesn't leave out."""
    return sorted({point for point, kind in table if kind not in NOT_SWEPT})


def owns(status, uid, gid):
    return status.st_uid == uid or status.st_gid == gid


def owned(roots, uid, gid):
    """The entries under `roots` that `uid` or `gid` owns, each on its root's own
    filesystem, the shallowest of each branch only: what the user owns goes whole; and,
    apart, each mount point beneath a root that they own. No link is followed, and no mount
    point is taken or entered: each mount is walked as a root of its own, or left out."""
    found, mount_points = set(), set()
    for root in roots:
        device = os.lstat(root).st_dev
        pending = [root]
        while pending:
            for status, path in entries_of(pending.pop()):
                if status.st_dev != device:
                    if owns(status, uid, gid):
                        mount_points.add(path)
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


def remove(path):
    """Delete a file, a link or a whole tree, never following a link; "deleted", or
    "absent" when there was nothing."""
    path = str(path)
    if not os.path.lexists(path):
        return "absent"
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    return "deleted"

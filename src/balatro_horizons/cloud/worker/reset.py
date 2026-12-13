"""The reset before every game: whatever the game's user could write is removed and proved
gone, and what an earlier game left as root is cleared, before this game's own stages
rebuild the home, the runtime, the runner and the harness from their checked archives.

Only the packages and the checked downloads that setup installed persist. The reset stops
every game, display and deadline unit, ends every process of the game's user, deletes that
user with its home, its entries in the temporary directories and shared memory and its
runtime directory, the harness, which holds the native lock, and the bundle's staging, and
empties each earlier game's directory but its status and its own reset record. It then
proves each is gone and writes its record, root-only in this game's directory: what it
removed and what it proved. A reset that fails, or proves anything less than all of it,
fails the game's first stage, and the controller retires the worker.

The worker loads this file by its path for every game and hands it the worker and the
worker's module. It uses only the standard library and imports nothing from the
controller's package.
"""

import json
import os
import shutil
import stat

# A game's units: the Linux bridge's game units, its display, and its deadline's timer and
# the stop that timer starts.
UNITS = ("bh-game-*.service", "bh-display-*.service", "bh-deadline-*.timer",
         "bh-deadline-*.service")
# How long the game user's processes may take to end once killed.
PROCESS_SECONDS = 30
RECORD_NAME = "reset.json"
# What an earlier game's directory keeps: what it reported and how its reset went.
KEPT = ("status.json", RECORD_NAME)


class Reset:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its failure, its run user and its writes.
        self.base = base
        self.layout = worker.layout
        self.machine = worker.machine

    def run(self):
        """Remove, then prove; the record is written either way, and a failed or partial
        proof fails the stage under the first proof it lacks."""
        layout = self.layout
        record = {**self.base.identity(self.worker.job),
                  "started_at": self.worker.clock().isoformat(), "result": "failed"}
        try:
            uid = self.game_user()
            record["game_user_uid"] = uid
            self.machine.run(["systemctl", "stop", *UNITS], check=False)
            if uid is not None:
                self.end_processes(uid)
                self.machine.run(["userdel", "--remove", self.base.RUN_USER], check=False)
            record["removed"] = {
                "home": remove(layout.home), "harness": remove(layout.harness),
                "staging": remove(layout.staging),
                # By name as well as by owner: a display killed hard leaves both, and its
                # lock would stop the next display, even when no game user is left to sweep.
                "display_socket": remove(layout.display_socket),
                "display_lock": remove(layout.display_lock),
                "temporary_entries": self.clear_temporary(uid),
                "earlier_game_entries": self.clear_earlier_games()}
            proofs = record["proofs"] = self.proofs(uid)
            unproved = [name for name, held in proofs.items() if not held]
            record["result"] = "unproved" if unproved else "clean"
        finally:
            self.base.write_private(layout.game_dir / RECORD_NAME,
                                    json.dumps(record, sort_keys=True))
        if unproved:
            raise self.base.StageFailed(f"reset unproved: {unproved[0]}")

    def game_user(self):
        """The game user's ID, or None when there is no such user."""
        found = self.machine.run(["id", "-u", self.base.RUN_USER], check=False)
        if found.returncode != 0:
            return None
        return int(found.stdout.decode().strip())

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

    def clear_temporary(self, uid):
        """Delete every entry the user owns in the temporary directories, at any depth, and
        its runtime directory; how many were deleted."""
        if uid is None:
            return 0
        found = owned(self.layout.temporary, uid)
        runtime = self.layout.user_runtime / str(uid)
        for path in found + [runtime]:
            remove(path)
        return len(found)

    def clear_earlier_games(self):
        """Empty every other game's directory but what it keeps; how many entries went."""
        removed = 0
        for path in self.earlier_entries():
            remove(path)
            removed += 1
        return removed

    def earlier_entries(self):
        games = self.layout.games
        if not games.is_dir():
            return []
        return [entry for game in sorted(games.iterdir()) if game != self.layout.game_dir
                for entry in sorted(game.iterdir()) if entry.name not in KEPT]

    def proofs(self, uid):
        """Each thing the next game must not inherit, read again after the removal."""
        layout = self.layout
        listed = self.machine.run(["systemctl", "list-units", "--all", "--plain",
                                   "--no-legend", *UNITS]).stdout.decode()
        return {
            "units": not listed.strip(),
            "processes": uid is None or not self.processes(uid),
            "user": self.game_user() is None,
            "home": not os.path.lexists(layout.home),
            "harness": not os.path.lexists(layout.harness),
            "staging": not os.path.lexists(layout.staging),
            "temporary": uid is None or not (
                owned(layout.temporary, uid)
                or os.path.lexists(layout.user_runtime / str(uid))),
            "display_socket": not os.path.lexists(layout.display_socket),
            "display_lock": not os.path.lexists(layout.display_lock),
            "earlier_games": not self.earlier_entries(),
        }


def owned(roots, uid):
    """The entries under `roots` that `uid` owns, the shallowest of each branch only: what
    the user owns goes whole. No link is followed."""
    found = []
    pending = [root for root in roots if os.path.isdir(root) and not os.path.islink(root)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                status = entry.stat(follow_symlinks=False)
                if status.st_uid == uid:
                    found.append(entry.path)
                elif stat.S_ISDIR(status.st_mode):
                    pending.append(entry.path)
    return sorted(found)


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

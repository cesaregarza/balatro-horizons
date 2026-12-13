"""The check job's own stages: install the selected certificate where the run gate reads it,
then run `bh check-opening` on the one seed the controller pushed, and bring home its
receipt alone.

The seed is private. It arrives as a root-only file beside the worker, never in an argument
list, and the command never writes a store, so there is nothing to pack but one receipt of
named fields. The stage deletes every place the seed reached on this machine, on success and
on failure alike: the seed file, the command's scratch folder, the game's request ledger,
the game's profile saves and the Lovely log. A deletion that fails never changes the stage's
result; the status records, for each of those five targets by its fixed name, only whether it
was deleted, was absent or failed. A failure's reason is one of a closed set of messages, and
the failure report carries no log tail.

The worker loads this file by its path for a check job, beside the stages both jobs share,
and hands it the worker, the worker's module and those stages. It uses only the standard
library and imports nothing from the controller's package.
"""

import os
import re
import shutil
import stat

SEED_NAME = "seed.json"
RECEIPT_NAME = "receipt.json"
SCRATCH_NAME = "check-scratch"
# The receipt is a few kilobytes of named fields; the controller copies at most this many.
RECEIPT_LIMIT = 64 * 1024
# The game's request ledger at the runtime's top, as its dispatcher names its files.
LEDGER_FILES = ("request-ledger.json", "request-ledger.json.prev", "request-ledger.json.tmp")
LOVELY_LOGS = "Mods/lovely/log"
# Where the Love save folder is under a Wine prefix: the game's identity names it, in the
# roaming data of each Wine user, beside or inside Love's own folder.
SAVE_IDENTITY = "BalatroHorizons"
SAVE_PARENTS = ("drive_c/users/{}/AppData/Roaming", "drive_c/users/{}/AppData/Roaming/LOVE")
PREFIX_ROOTS = ("", "pfx")
# What a failure's reason may say: the worker's own fixed messages, each with at most a
# program or file name from a fixed list, a number or a type name. Any other becomes FALLBACK.
NAME = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}"
CLOSED_REASONS = tuple(re.compile(pattern) for pattern in (
    r"seed file missing", r"bad arguments", r"uv archive has no uv", r"deadline passed",
    r"runner has no proton script", r"bundle has no (game executable|mod directory)",
    r"display (exited|did not answer)", r"bh check-opening exit \d{1,3}",
    rf"{NAME} (timed out|could not start|exit \d{{1,3}}|size mismatch|sha256 mismatch|"
    r"download failed|larger than pinned|unreadable)",
    r"pins unreadable", r"unexpected [A-Za-z_][A-Za-z0-9_]{0,63}",
    r"reset unproved: [a-z_]{1,40}", r"reset drain failed: processes",
    r"reset boundary: (owned mount|display not a file|earlier game not a plain directory|"
    r"mount under (home|harness|staging|owned|earlier))",
    r"game user mismatch: (passwd|group) [a-z0-9_]{1,32}",
    r"evidence not packed: [A-Za-z0-9_]{1,40}"))
FALLBACK = "check failed"


class KindStages:
    def __init__(self, worker, base, setup):
        self.worker = worker
        # The worker's module: its failure, its checks and its launch recipe.
        self.base = base
        self.setup = setup
        # The certificate's install is the play job's own.
        self.play = base.load_beside("episode").KindStages(worker, base, setup)
        root = worker.layout.game_dir
        self.seed = root / SEED_NAME
        self.receipt = root / RECEIPT_NAME
        self.scratch = root / SCRATCH_NAME

    def stages(self):
        return (("certificate", self.play.install_certificate), ("check", self.check))

    def closed_reason(self, reason):
        return closed(reason)

    def check(self):
        """The opening check on the pushed seed's file, slot 0, as the harness's long commands
        run, with a heartbeat while it runs. Its output is dropped. A failed run's closed
        diagnostics are read before the cleanup deletes the files they read."""
        code = None
        try:
            if not self.base.regular(self.seed):
                raise self.base.StageFailed("seed file missing")
            self.receipt.unlink(missing_ok=True)
            self.scratch.mkdir(mode=0o700, exist_ok=True)
            setup = self.setup
            config = setup.harness / self.worker.job.config
            code = setup.run_bh("--data-dir", str(self.scratch), "check-opening",
                                "--config", str(config), "--seed-file", str(self.seed),
                                "--slot", "0", "--receipt", str(self.receipt))
        finally:
            if code != 0:
                self.worker.status["observed"] |= self.worker.diagnostics.observed()
            self.worker.status["observed"]["check_cleanup"] = self.cleanup()
        if code != 0:
            raise self.base.StageFailed(f"bh check-opening exit {code}")

    def cleanup(self):
        return clean(self.worker.layout, self.seed, self.scratch)

    def pack(self):
        """Bring home the receipt alone: None once it is checked, and after a failure when
        there is none, else the code that stopped it. Only the receipt's size is reported."""
        failed = self.worker.status["state"] == "failed"
        try:
            found = os.lstat(self.receipt)
        except FileNotFoundError:
            return None if failed else "no_receipt"
        except OSError as error:
            return self.base.error_code(error)
        if not stat.S_ISREG(found.st_mode):
            return "unexpected_entry"
        if found.st_size > RECEIPT_LIMIT:
            return "receipt_too_large"
        self.worker.status["receipt"] = {"bytes": found.st_size}
        return None


def closed(reason, own=()):
    """The reason as it is when it is one of the worker's fixed messages, or one of the
    job's `own` patterns, else a fixed one, so no free text reaches the status."""
    known = (*CLOSED_REASONS, *(re.compile(pattern) for pattern in own))
    return reason if any(pattern.fullmatch(reason) for pattern in known) else FALLBACK


def clean(layout, seed, scratch):
    """Delete everything a seed reached here and report each target by its fixed name:
    "failed" when any of its paths could not be removed, else "deleted" when something was
    removed, else "absent". Never a path. Links are unlinked, never followed. A seeded play
    job's scratch is its store, already packed. Saves that could not all be looked for are
    "failed", after every one found is removed."""
    found, unread = saves(layout)
    targets = {"seed": [seed], "scratch": [scratch],
               "ledger": [layout.game / name for name in LEDGER_FILES],
               "lovely_log": [layout.game / LOVELY_LOGS], "saves": found}
    report = {}
    for name, paths in targets.items():
        results = [remove(path) for path in paths]
        report[name] = ("failed" if "failed" in results
                        else "deleted" if "deleted" in results else "absent")
    if unread:
        report["saves"] = "failed"
    return report


def saves(layout):
    """The profile's save folders under the Wine prefix, for each Wine user there, and
    whether any users folder or entry could not be read. Only a users folder missing when
    its listing opens holds no saves. Any error after that, a missing folder included,
    leaves saves unaccounted for, so they can't read as absent; the users listed before it
    keep their folders on the list, to be removed."""
    found, unread = [], False
    for top in PREFIX_ROOTS:
        users = layout.prefix / top / "drive_c/users"
        try:
            listing = os.scandir(users)
        except FileNotFoundError:
            continue
        except OSError:
            unread = True
            continue
        names = []
        try:
            with listing as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            names.append(entry.name)
                    except OSError:
                        unread = True
        except OSError:
            unread = True
        found += [users.parent.parent / parent.format(name) / SAVE_IDENTITY
                  for name in names for parent in SAVE_PARENTS]
    return found, unread


def remove(path):
    """What became of `path`: "deleted" for a folder removed with its contents or any other
    entry, a link included, unlinked; "absent" when nothing was there; "failed" when the
    removal raised. A link is never followed."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "failed"
    return "deleted"

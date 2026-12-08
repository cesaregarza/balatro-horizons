"""Importing a play run's episode into a store of its own, once the run is torn down.

The archive is the worker's pack of one episode: the files of `public_runs/<eid>/` and
`private_runs/<eid>/`, and `review/<eid>-exposure.jsonl` when the episode has one. The
import writes them to `<ledger root>/stores/<run_id>/`, a store `bh review --view-only`
reads. Each run's store is its own.

Before a fresh import writes anything, it opens the copied archive once and reads it, at
most one byte past its recorded size: its size and SHA256 must be the ones the run's
record keeps, or it is `archive_mismatch`, and a missing or unreadable archive is
`archive_unreadable`. It then reads the members from that same open file, so what it
checked is what it imports.

Every member is checked before it is written: a regular file with a name from that list,
one episode across the archive, no repeats, at most 8192 members and 4 GiB in all, and
bytes that end at the member's declared size. The controller writes each file itself,
owner-only, never through tarfile's extraction, into a hidden directory beside the target.
The store's own code then rebuilds the index, which checks the journal's hash chain;
nothing recovers or repairs the journal. The import then checks that the journal and the
public manifest are the episode's own, that the private manifest is a JSON object, that at
most one terminal event ends the journal, and that `summary.json` is there exactly when
that event is, an object equal to its summary. Only then does it write `cloud-import.json`,
naming the run, the archive's SHA256 and the episode, sync the directory, and commit it by
renaming it into place. Any failure before the commit removes what was written and names
the check; the copied archive stays where it is. The stores directory is synced last: if
that fails, the store is in place but its rename may not survive a power loss, so the
import ends `directory_sync_failed`, never `imported`, and a later import finishes it.

The import's own cap, 900 seconds from its start, bounds the archive's check and the
commit. It is checked before each of the check's reads, before each member, before each
chunk it writes, before the reindex, and a last time after the directory's sync, just
before the rename. It is cooperative: it never interrupts a call that blocks. The run's
deadline does not apply, since the run is torn down.

A store already in place is never overwritten. If its `cloud-import.json` names this run,
this archive and the store's one episode, an earlier attempt of this run committed it. It
is verified again as a fresh import would be, writing nothing but its index, however long
that takes; or, when the run kept the summary of an attempt whose last sync failed, it is
taken with that summary and never opened. Either way the stores directory is synced before
it counts. Any other store is refused as `store_exists`. First, the import removes any
hidden directory an earlier attempt of this run left.
"""

import gzip
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import zlib
from datetime import timedelta
from pathlib import Path

from balatro_horizons.harness.terminals import TERMINAL_CODE
from balatro_horizons.storage.journal import Store
from balatro_horizons.storage.private import STORE_MARKER

from .certificates import json_object, read_capped
from .durable import durable_json, ensure_directory, sync_directory
from .ledger import EpisodeSummary

STORE_MEMBERS = 8192
STORE_BYTES = 4 << 30
# The import's own cap, from its start; it bounds the archive's check and the commit.
IMPORT_SECONDS = 900
EPISODE = r"[0-9a-f]{32}"
# A file name in an episode's folders, as the worker's pack allows it.
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
MEMBER = re.compile(rf"(?:public_runs|private_runs)/({EPISODE})/{NAME}"
                    rf"|review/({EPISODE})-exposure\.jsonl")
MANIFESTS = ("public_runs/{}/manifest.json", "private_runs/{}/manifest.json")
FOLDERS = ("public_runs", "private_runs")
# What the import imported, renamed into place with the store.
MARKER = "cloud-import.json"
# Past the last member, tar writes its end marker, then zeros to the end of its record.
END_BYTES = tarfile.RECORDSIZE + 2 * tarfile.BLOCKSIZE
CHUNK_BYTES = 1 << 20


class ImportRefused(Exception):
    """The archive cannot be imported; the message names the check."""


def stores_path(ledger_root):
    return Path(ledger_root) / "stores"


def import_store(archive_path, ledger_root, run_id, archive, clock, kept=None, private=False):
    """Import the copied archive as the run's store, once it matches `archive`, the size
    and SHA256 the run's record keeps: ("imported", the episode's summary);
    ("directory_sync_failed", that summary) when the store is in place but the sync of its
    rename failed; or the check that failed and None. `kept` is the summary a run kept when
    its last attempt ended directory_sync_failed. A `private` import, a seeded run's under
    its private root, marks its store private before anything else is written in it."""
    store_import = StoreImport(ledger_root, run_id, archive.sha256, clock, private)
    try:
        store_import.remove_leftovers()
        if os.path.lexists(store_import.target):
            return store_import.recognized(kept)
        try:
            source = open(archive_path, "rb")
        except OSError:
            raise ImportRefused("archive_unreadable") from None
        with source:
            checked_archive(source, archive, store_import.check_time)
            return store_import.fresh(source)
    except ImportRefused as refused:
        return str(refused), None


def checked_archive(source, archive, check_time):
    """Read the open archive in chunks, at most one byte past its recorded size and with
    `check_time` before each read, and refuse it unless its size and SHA256 are
    `archive`'s; then rewind it, so the import reads the very bytes it checked."""
    digest, size, bound = hashlib.sha256(), 0, archive.bytes + 1
    try:
        while size < bound:
            check_time()
            chunk = source.read(min(CHUNK_BYTES, bound - size))
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
        source.seek(0)
    except OSError:
        raise ImportRefused("archive_unreadable") from None
    if size != archive.bytes or digest.hexdigest() != archive.sha256:
        raise ImportRefused("archive_mismatch")


class StoreImport:
    def __init__(self, ledger_root, run_id, archive_sha256, clock, private=False):
        self.private = private
        self.stores = stores_path(ledger_root)
        self.target = self.stores / run_id
        self.run_id = run_id
        self.archive_sha256 = archive_sha256
        self.clock = clock
        self.cap = clock() + timedelta(seconds=IMPORT_SECONDS)

    def check_time(self):
        """Stop once the import's own cap has passed."""
        if self.clock() >= self.cap:
            raise ImportRefused("import_timed_out")

    def remove_leftovers(self):
        """Remove the hidden directories an earlier attempt of this run left: only those
        named for this run, and never through a link."""
        leftover = re.compile(rf"\.{re.escape(self.run_id)}\.[a-z0-9_]{{8}}")
        try:
            ensure_directory(self.stores)
            for name in os.listdir(self.stores):
                path = self.stores / name
                if leftover.fullmatch(name) and stat.S_ISDIR(os.lstat(path).st_mode):
                    shutil.rmtree(path)
        except OSError:
            raise ImportRefused("store_unwritable") from None

    def fresh(self, source):
        """Write and verify the store from the open archive in a hidden directory, with what
        it imported, then commit it by renaming it into place. Any failure before the commit
        removes it."""
        try:
            hidden = Path(tempfile.mkdtemp(prefix=f".{self.run_id}.", dir=self.stores))
        except OSError:
            raise ImportRefused("store_unwritable") from None
        try:
            if self.private:
                durable_json(hidden / STORE_MARKER, {"private": True}, private=True)
            episode = write_members(source, hidden, self.check_time)
            self.check_time()
            summary = verified(hidden, episode, self.private)
            durable_json(hidden / MARKER, {"run_id": self.run_id, "episode_id": episode,
                                           "archive_sha256": self.archive_sha256},
                         private=True)
            sync_tree(hidden)
            # The last check, after the sync: a late import is never committed.
            self.check_time()
            os.rename(hidden, self.target)
        except ImportRefused:
            shutil.rmtree(hidden, ignore_errors=True)
            raise
        except OSError:
            shutil.rmtree(hidden, ignore_errors=True)
            raise ImportRefused("store_unwritable") from None
        return self.synced(summary)

    def recognized(self, kept):
        """The store in place, if an earlier attempt of this run committed it from this
        archive: verified again, writing nothing but its index, or taken with the summary
        the run `kept` and never opened. Any other is left as it is."""
        try:
            marker = json_object(read_capped(self.stores, (self.run_id, MARKER)))
            episode = marker.get("episode_id")
            mine = (marker.get("run_id") == self.run_id
                    and marker.get("archive_sha256") == self.archive_sha256
                    and episodes_in(self.target) == [episode]
                    and (kept is None or kept.episode_id == episode))
        except (OSError, ValueError, RecursionError):
            mine = False
        if not mine:
            raise ImportRefused("store_exists")
        return self.synced(kept or verified(self.target, episode, self.private))

    def synced(self, summary):
        """Sync the stores directory, so the store's rename survives a power loss; until
        then the store is not imported."""
        try:
            sync_directory(self.stores)
        except OSError:
            return "directory_sync_failed", summary
        return "imported", summary


def write_members(source, hidden, check_time):
    """Write each member of the open archive under `hidden` once its checks hold, and return
    the episode's ID."""
    written, total, episode = set(), 0, None
    try:
        with tarfile.open(fileobj=source, mode="r:gz") as archive:
            for member in archive:
                check_time()
                if len(written) == STORE_MEMBERS:
                    raise ImportRefused("too_many_members")
                if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    raise ImportRefused("not_a_regular_file")
                named = MEMBER.fullmatch(member.name)
                if named is None:
                    raise ImportRefused("bad_member_name")
                if episode not in (None, named[1] or named[2]):
                    raise ImportRefused("several_episodes")
                episode = named[1] or named[2]
                if member.name in written:
                    raise ImportRefused("repeated_member")
                total += member.size
                if total > STORE_BYTES:
                    raise ImportRefused("too_large")
                write_member(archive, member, hidden, check_time)
                written.add(member.name)
            zeros_only(archive, archive.offset, END_BYTES, last=True)
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile):
        raise ImportRefused("archive_unreadable") from None
    if episode is None or not {name.format(episode) for name in MANIFESTS} <= written:
        raise ImportRefused("manifest_missing")
    return episode


def write_member(archive, member, hidden, check_time):
    """The member's bytes in a new owner-only file, synced, ending at its declared size."""
    path = hidden / member.name
    for directory in (path.parent.parent, path.parent):
        if directory != hidden:
            directory.mkdir(mode=0o700, exist_ok=True)
    source = archive.extractfile(member)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        while chunk := source.read(CHUNK_BYTES):
            check_time()
            stream.write(chunk)
        stream.flush()
        os.fsync(stream.fileno())
    zeros_only(archive, member.offset_data + member.size, -member.size % tarfile.BLOCKSIZE)


def zeros_only(archive, start, length, last=False):
    """Refuse unless the `length` bytes at `start` are zeros, and for the `last` check,
    unless the archive ends within them. tarfile never reads past a member's declared size,
    and stops quietly at a block it cannot read as a header, so nothing else sees these
    bytes. In a member's padding they would be its bytes past its declared size; past the
    last member, members tarfile never read, so only some would be imported."""
    archive.fileobj.seek(start)
    data = archive.fileobj.read(length + 1 if last else length)
    if len(data) > length or data.strip(b"\0"):
        raise ImportRefused("member_size_mismatch")


def episodes_in(store):
    """The episode folders a store holds; a link in either folder's place is refused."""
    found = set()
    for folder in FOLDERS:
        if not stat.S_ISDIR(os.lstat(store / folder).st_mode):
            raise ValueError("not a folder")
        found.update(os.listdir(store / folder))
    return sorted(found)


def verified(root, episode, private=False):
    """Rebuild the store's index for the episode, which checks the journal's hash chain,
    then check the journal is the episode's own; its summary as the run keeps it."""
    try:
        store = Store(root, private=private)
    except (OSError, sqlite3.Error):
        raise ImportRefused("store_unwritable") from None
    try:
        store.reindex(episode)
        summary = checked_summary(store, episode) or {}
    except Exception:
        # A manifest or journal that is not what the store writes fails in many ways, and
        # each of them means the episode is unverified.
        raise ImportRefused("journal_unverified") from None
    return EpisodeSummary(episode_id=episode, outcome=terminal_code(summary.get("outcome")),
                          reason=terminal_code(summary.get("reason")))


def checked_summary(store, episode):
    """The summary the store builds from the journal's terminal event, once every event
    and the public manifest name the episode, the private manifest is a JSON object, at
    most one terminal event ends the journal, and `summary.json` is there exactly when that
    event is, an object equal to that summary."""
    events = store.events(episode)
    terminals = [number for number, event in enumerate(events) if event["type"] == "terminal"]
    summary = store.summary(episode)
    names = ("public_runs", episode, "summary.json")
    present = os.path.lexists(store.root.joinpath(*names))
    if (any(event["episode_id"] != episode for event in events)
            or store.manifest(episode)["episode_id"] != episode
            # The store names the episode in the public manifest only.
            or not isinstance(store.manifest(episode, private=True), dict)
            or terminals not in ([], [len(events) - 1])
            or present != bool(terminals)
            or (present and json_object(read_capped(store.root, names)) != summary)):
        raise ValueError("journal_unverified")
    return summary


def terminal_code(value):
    return value if isinstance(value, str) and TERMINAL_CODE.fullmatch(value) else None


def sync_tree(root):
    """Sync every directory under `root`, deepest first, then `root` itself."""
    for directory, _, _ in sorted(os.walk(root), key=lambda found: -len(found[0])):
        sync_directory(Path(directory))

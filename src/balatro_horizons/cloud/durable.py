"""Ledger writes that survive power loss, not only a process crash.

A rename is only durable once the directory holding it is synced, and a new
directory only once its parent is synced. The Pi can lose power right after the
provider accepts a create, so the intent record must already be on disk.
"""

import json
import os
import uuid
from pathlib import Path


class ReplacedNotSynced(OSError):
    """The new file has replaced the old one, but the sync of its directory failed: readers
    see the new file now, and a power loss may undo the replace."""


def durable_json(path: Path, value, *, private=False):
    """Write `value` as JSON in place of `path`; `private` makes the file owner-only."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    durable_bytes(path, text.encode("utf8"), private=private)


def durable_bytes(path: Path, data: bytes, *, private=False):
    """Write `data` in place of `path`; `private` makes the file owner-only. A failure before
    the replace leaves the old file and is raised as it is; a failed directory sync after
    it raises ReplacedNotSynced."""
    ensure_directory(path.parent)
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600 if private else 0o666)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    try:
        sync_directory(path.parent)
    except OSError as error:
        raise ReplacedNotSynced(*error.args) from error


def ensure_directory(directory: Path):
    if directory.is_dir():
        return
    ensure_directory(directory.parent)
    directory.mkdir(exist_ok=True)
    sync_directory(directory.parent)


def sync_directory(directory: Path):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sync_file(path: Path):
    """Flush a file another writer wrote, so a rename of it never commits lost bytes."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

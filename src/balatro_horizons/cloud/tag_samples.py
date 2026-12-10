"""Tag flags read at teardown from Droplets that still read present after our DELETE.

A sample keeps the time, the run, the Droplet and two booleans: whether the owner tag and
the run's tag were on it. Raw tags are never kept. Nothing decides anything from the
samples: cleanup, settlement, status and the launch gate never read them.
"""

import json
import os
import sys
from pathlib import Path

from .durable import sync_directory
from .settings import run_tag

# One teardown pass sweeps at most 15 times at the default settings, so this holds a whole
# pass and the reconciles after it, and a file stays at a few kilobytes.
SAMPLES_KEPT = 32


def samples_dir(ledger_root):
    return Path(ledger_root) / "tag-samples"


def tag_flags(run_id, droplet, at, owner_tag):
    """The sample for one read of `droplet`: its time and two flags, never the tags."""
    return {"at": at.isoformat(), "run_id": run_id, "droplet_id": droplet.id,
            "owner_tag": owner_tag in droplet.tags,
            "run_tag": run_tag(run_id) in droplet.tags}


def write_samples(ledger_root, samples):
    """Append each sample to its Droplet's file. A failed write is logged and changes
    nothing else. The log line is best effort too: this runs in a `finally`, where an
    error from a broken stderr would replace the teardown's own result or error."""
    for sample in samples:
        try:
            append_sample(samples_dir(ledger_root), sample["droplet_id"], sample)
        except OSError:
            try:
                print(json.dumps({"code": "TAG_SAMPLE_UNWRITTEN",
                                  "run_id": sample["run_id"]}), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass


def append_sample(directory, droplet_id, sample):
    """Append `sample` to the Droplet's file, unless it already holds SAMPLES_KEPT.

    The count and the append take no lock, so two writers appending to one Droplet's file
    at once can each add a sample past the cap. It bounds a diagnostics file's size; it is
    not an exact limit.
    """
    if not directory.is_dir():
        os.mkdir(directory, 0o700)
        sync_directory(directory.parent)
    path = directory / f"{droplet_id}.jsonl"
    created = not path.exists()
    if not created and path.read_bytes().count(b"\n") >= SAMPLES_KEPT:
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "ab") as stream:
        stream.write((json.dumps(sample, sort_keys=True) + "\n").encode("utf8"))
        stream.flush()
        os.fsync(stream.fileno())
    if created:
        sync_directory(directory)

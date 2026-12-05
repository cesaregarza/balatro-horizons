"""The harness a run takes to its Droplet: this checkout's HEAD, packed by git.

The launch refuses a checkout with any change git reports, so the commit names exactly
what runs. The archive holds HEAD's whole tree, which has what `uv sync`, the battery and
the episode need. It is kept owner-only under the ledger root, and the run records the
commit, the archive's size and SHA256, and the native fingerprint of the source files
inside it, which a certificate made from this harness must carry, and which the
certificate a play run uses must match.
"""

import hashlib
import os
import re
import subprocess
import tarfile
import uuid
from pathlib import Path

from balatro_horizons.config import ROOT
from balatro_horizons.evidence.provenance import native_implementation_fingerprint

from .durable import ensure_directory, sync_directory
from .ledger import Harness

GIT_SECONDS = 120
CHUNK_BYTES = 1 << 20
COMMIT = re.compile(r"[0-9a-f]{40}")


class HarnessRefused(ValueError):
    """The checkout cannot be packed; the message is the refusal code."""


def harness_path(ledger_root, run_id):
    return Path(ledger_root) / "harness" / f"{run_id}.tar.gz"


class Checkout:
    """This checkout, read and packed through git. Tests replace `run`."""

    def __init__(self, root=ROOT, run=subprocess.run):
        self.root = Path(root)
        self.run = run

    def refusals(self):
        """The launch preflight's check: none for a clean tree."""
        try:
            changes = self.git("status", "--porcelain")
        except HarnessRefused as refused:
            return [str(refused)]
        return ["HARNESS_TREE_DIRTY"] if changes.strip() else []

    def pack(self, path):
        """Pack HEAD owner-only at `path`, written beside it and renamed into place, and
        describe it."""
        commit = self.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        if not COMMIT.fullmatch(commit):
            raise HarnessRefused("HARNESS_UNAVAILABLE")
        ensure_directory(path.parent)
        partial = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                self.git("archive", "--format=tar.gz", commit, stdout=stream)
                stream.flush()
                os.fsync(stream.fileno())
            harness = Harness(commit=commit, **describe(partial))
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)
        sync_directory(path.parent)
        return harness

    def git(self, *arguments, stdout=subprocess.PIPE):
        try:
            completed = self.run(["git", "-C", str(self.root), *arguments], stdout=stdout,
                                 stderr=subprocess.DEVNULL, timeout=GIT_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise HarnessRefused("HARNESS_UNAVAILABLE") from None
        if completed.returncode != 0:
            raise HarnessRefused("HARNESS_UNAVAILABLE")
        return completed.stdout


def describe(path):
    """The archive's size and SHA256, and the native fingerprint of the source files
    inside it, read from the archive itself. The fingerprint picks its own files from
    every Python file the archive holds."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    sources = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if member.isfile() and member.name.endswith(".py"):
                sources[member.name] = archive.extractfile(member).read()
    return {"bytes": path.stat().st_size, "sha256": digest.hexdigest(),
            "native_fingerprint": native_implementation_fingerprint(sources)}

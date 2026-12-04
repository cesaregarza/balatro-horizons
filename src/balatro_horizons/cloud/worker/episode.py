"""The play job's own stages: install the selected certificate where the run gate reads it,
run one harness episode, then pack the episode's store for the controller.

The episode is `bh run` with the smoke config and the heuristic agent, which builds no
model client and reads no key. It runs with neither calibration nor a seed file, so the
run gate holds and the seed is fresh.

The worker loads this file by its path for a play job, beside the stages both jobs share,
and hands it the worker, the worker's module and those stages. It uses only the standard
library and imports nothing from the controller's package.
"""

import os
import re

CERTIFICATE_NAME = "certificate.json"
# Where the run gate reads the certificate, under the harness.
INSTALLED = "private/capability-certificate.json"
CONFIG = "configs/smoke.yaml"
# The store's episode folders, and the episode folder's lock, which is never packed.
FOLDERS = ("public_runs", "private_runs")
WRITER_LOCK = ".writer.lock"
# The names the controller's import accepts in a folder, and for an episode.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
EPISODE = re.compile(r"[0-9a-f]{32}")


class PackRefused(Exception):
    """The store is not one episode the controller can import; the message names why."""


class KindStages:
    def __init__(self, worker, base, setup):
        self.worker = worker
        # The worker's module: its failure, its checks and its launch recipe.
        self.base = base
        self.setup = setup
        self.certificate = worker.layout.worker / CERTIFICATE_NAME
        self.store = worker.layout.worker / "store"

    def stages(self):
        return (("certificate", self.install_certificate), ("episode", self.episode))

    def install_certificate(self):
        """Check the pushed certificate against its descriptor, then install it root-only
        where the run gate reads it, written beside it and renamed into place."""
        job = self.worker.job
        self.base.verify(self.certificate, job.certificate_bytes, job.certificate_sha256)
        install(self.setup.harness / INSTALLED, self.certificate.read_bytes())

    def episode(self):
        """One episode into a fresh root-only store beside the worker, run as the harness's
        long commands are, with a heartbeat while it runs."""
        self.store.mkdir(mode=0o700)
        setup = self.setup
        code = setup.run_bh("--data-dir", str(self.store), "run",
                            "--config", str(setup.harness / CONFIG), "--agent", "heuristic")
        if code != 0:
            raise self.base.StageFailed(f"bh run exit {code}")

    def pack(self):
        """Pack the store's one episode; None once packed, else the check or the error's
        code that stopped it."""
        try:
            members = self.members()
        except PackRefused as refused:
            return str(refused)
        except OSError as error:
            return self.base.error_code(error)
        return self.setup.pack(members)

    def members(self):
        """Each file of the episode's folders but its lock, and its exposure log when it
        has one, with its name in the store. The index and the rest stay behind."""
        episodes = sorted({name for folder in FOLDERS for name in listing(self.store / folder)})
        if not episodes:
            raise PackRefused("no_episode")
        if len(episodes) > 1:
            raise PackRefused("several_episodes")
        (episode,) = episodes
        if not EPISODE.fullmatch(episode):
            raise PackRefused("bad_member_name")
        names = [f"{folder}/{episode}/{name}" for folder in FOLDERS
                 for name in listing(self.store / folder / episode) if name != WRITER_LOCK]
        exposure = f"review/{episode}-exposure.jsonl"
        if os.path.lexists(self.store / exposure):
            names.append(exposure)
        return [self.member(name) for name in names]

    def member(self, name):
        """Only a regular file with a name the import accepts; no link is followed."""
        path = self.store / name
        if not NAME.fullmatch(path.name):
            raise PackRefused("bad_member_name")
        if not self.base.regular(path):
            raise PackRefused("unexpected_entry")
        return path, name


def listing(folder):
    """The folder's names, sorted, or none when it is missing. A link in its place is
    refused, not followed."""
    if os.path.islink(folder):
        raise PackRefused("unexpected_entry")
    try:
        return sorted(os.listdir(folder))
    except FileNotFoundError:
        return []


def install(path, data):
    """Root-only bytes in place of whatever is at `path`, written beside it and renamed, so
    nothing is written through a link there."""
    partial = path.with_name(path.name + ".part")
    partial.unlink(missing_ok=True)
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    os.replace(partial, path)

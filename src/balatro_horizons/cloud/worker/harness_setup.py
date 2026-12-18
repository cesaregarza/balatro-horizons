"""The stages both jobs share once the game is installed: unpack the harness and install its
locked dependencies, then set the game's memory cap, write the machine file and lock the
runtime. The harness's long commands, the battery's and the episode's, get exactly the
Linux bridge's machine variables, the game's memory cap among them, and a heartbeat while
they run, and each job packs what the controller copies the same way.

The worker loads this file by its path, as it loads its job's own stages, and hands it the
worker and the worker's module: these stages run commands through the worker's machine,
use its layout, job and status, and fail with its StageFailed. It uses only the standard
library and imports nothing from the controller's package.
"""

import hashlib
import json
import os
import tarfile

HARNESS_NAME = "harness.tar.gz"
# The archive the controller copies: a certify job's evidence, or a play job's episode.
EVIDENCE_NAME = "evidence.tar.gz"
SYNC_SECONDS = 900
CHUNK_BYTES = 1 << 20


class HarnessSetup:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its failure, its checks and its launch recipe.
        self.base = base
        root = worker.layout.worker
        self.uv = root / "uv" / "uv"
        self.archive = root / HARNESS_NAME
        self.harness = worker.layout.harness
        self.bh = self.harness / ".venv" / "bin" / "bh"

    @property
    def evidence(self):
        """The game's own archive, in its directory."""
        return self.worker.layout.game_dir / EVIDENCE_NAME

    def install_uv(self, archive):
        """uv's own top directory is dropped, as the runner's is."""
        self.worker.unpack(archive, self.uv.parent, "--strip-components=1")
        if not self.uv.is_file():
            raise self.base.StageFailed("uv archive has no uv")

    def unpack_harness(self):
        """Check the archive against its descriptor, unpack it root-only, then install the
        pinned Python and the locked dependencies, without the development ones. The
        package then runs from here, so its root and both fingerprints read these files."""
        job, root = self.worker.job, self.worker.layout.worker
        self.base.verify(self.archive, job.harness_bytes, job.harness_sha256)
        self.worker.unpack(self.archive, self.harness, "--no-same-permissions")
        self.worker.machine.run(
            [str(self.uv), "sync", "--frozen", "--no-dev", f"--directory={self.harness}"],
            timeout=SYNC_SECONDS, env={"UV_CACHE_DIR": str(root / "uv-cache"),
                                       "UV_PYTHON_INSTALL_DIR": str(root / "uv-python")})

    def lock(self):
        """The game's memory cap, from the host's total memory; then the machine file, the
        runtime's token and checkpoint folder, as the Windows bootstrap gives a runtime, then
        the runtime's lock, written from its files. A host too small for the cap fails here,
        before anything is written."""
        worker, base = self.worker, self.base
        worker.game_memory_max = self.memory_cap()
        private = self.harness / "private"
        private.mkdir(mode=0o700, exist_ok=True)
        base.write_private(private / "machine.yaml", self.machine_file())
        # The run user owns the runtime, so the token is never written through a link.
        write_new(worker.layout.game / "token.txt", worker.token)
        checkpoints = worker.layout.game / "checkpoints"
        checkpoints.mkdir(exist_ok=True)
        worker.machine.run(["chown", "--no-dereference", f"{base.RUN_USER}:{base.RUN_USER}",
                            str(checkpoints)])
        worker.machine.run([str(self.bh), "native", "lock", "--bundle-sha256",
                            worker.job.bundle_sha256])

    def memory_cap(self):
        """The game's cap from the host's total and the job's settings. A job without them,
        from a controller before the cap followed the host, runs at the certified floor, as
        every game did then."""
        job, base = self.worker.job, self.base
        if job.game_memory_reserve_mib is None:
            return base.GAME_MEMORY_FLOOR
        try:
            meminfo = self.worker.layout.meminfo.read_text()
        except OSError:
            raise base.StageFailed("host memory unreadable") from None
        _, cap = base.game_memory(meminfo, job.game_memory_reserve_mib,
                                  job.host_memory_floor_mib)
        return cap

    def machine_file(self):
        """This machine's values for every config: the layout's game directory, and the
        worker's own startup cap as the launch timeout. JSON strings are YAML strings."""
        return (f"platform: linux\nruntime: {json.dumps(str(self.worker.layout.game))}\n"
                f"launch_timeout_seconds: {self.base.STARTUP_SECONDS}\n")

    def run_bh(self, *arguments, env=None):
        """A `bh` command run from the harness with exactly the Linux bridge's machine
        variables, so the runtime's token never reaches it, and `env` beside them, and the
        status rewritten with a growing count while it runs; its exit status."""
        return self.worker.machine.watch([str(self.bh), *arguments],
                                         env=self.machine_variables() | (env or {}),
                                         cwd=self.harness, beat=self.beat)

    def machine_variables(self):
        layout, base = self.worker.layout, self.base
        return {"BH_LINUX_DISPLAY": base.DISPLAY, "BH_LINUX_RUN_HOME": str(layout.home),
                "BH_LINUX_PROTON_RUNNER": str(layout.runners / base.runner_name(self.worker.pins)),
                "BH_LINUX_WINE_PREFIX": str(layout.prefix),
                base.GAME_MEMORY_VARIABLE: str(self.worker.game_memory_max)}

    def beat(self):
        status = self.worker.status
        if status["stage"] == "episode":
            self.worker.kind_stages.update_actions()
        status["beats"] = status.get("beats", 0) + 1
        self.worker.write_status()

    def pack(self, members):
        """Pack `members`, each a file and its name in the archive, owner-only and renamed
        into place, and put the archive's size and SHA256 in the status. None once packed,
        else the error's code."""
        partial = self.evidence.with_name(self.evidence.name + ".part")
        try:
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with (os.fdopen(descriptor, "wb") as stream,
                  tarfile.open(fileobj=stream, mode="w:gz") as archive):
                for path, name in members:
                    archive.add(path, arcname=name, recursive=False)
            os.replace(partial, self.evidence)
            self.worker.status["evidence_archive"] = {
                "bytes": self.evidence.stat().st_size, "sha256": sha256(self.evidence),
                **self.base.identity(self.worker.job)}
        except (OSError, tarfile.TarError) as error:
            return self.base.error_code(error)
        return None


def write_new(path, text):
    """A fresh root-only file in place of whatever is at `path`, never written through a
    link there."""
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(text)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()

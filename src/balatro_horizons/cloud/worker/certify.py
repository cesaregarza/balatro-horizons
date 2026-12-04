"""The certification job's own stages: unpack the harness, lock the runtime and run the
evidence battery, then pack the battery's evidence for the controller.

The worker loads this file by its path for a certify job, as it loads the driver, and
hands it the worker and the worker's module: these stages run commands through the
worker's machine, use its layout, job and status, and fail with its StageFailed. It uses
only the standard library and imports nothing from the controller's package.
"""

import hashlib
import json
import os
import stat
import tarfile

HARNESS_NAME = "harness.tar.gz"
EVIDENCE_NAME = "evidence.tar.gz"
# The battery's commands, in order.
BATTERY = ("collect", "certify", "publish")
SYNC_SECONDS = 900
# What the evidence archive holds, relative to the harness, and nothing else: nothing from
# the runtime directory, the worker's environment file or the rest of private/.
EVIDENCE_FILES = ("private/environment.lock.json", "private/capability-certificate.json")
EVIDENCE_RECORDS = "capability-record-*.json"
EVIDENCE_TREES = ("reports/verification", "data")
CHUNK_BYTES = 1 << 20


class Certify:
    def __init__(self, worker, base):
        self.worker = worker
        # The worker's module: its failure, its checks and its launch recipe.
        self.base = base
        root = worker.layout.worker
        self.uv = root / "uv" / "uv"
        self.archive = root / HARNESS_NAME
        self.harness = root / "harness"
        self.bh = self.harness / ".venv" / "bin" / "bh"
        self.evidence = root / EVIDENCE_NAME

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
        """The machine file, the runtime's token and checkpoint folder, as the Windows
        bootstrap gives a runtime, then the runtime's lock, written from its files."""
        worker, base = self.worker, self.base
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

    def machine_file(self):
        """This machine's values for every config: the layout's game directory, and the
        worker's own startup cap as the launch timeout. JSON strings are YAML strings."""
        return (f"platform: linux\nruntime: {json.dumps(str(self.worker.layout.game))}\n"
                f"launch_timeout_seconds: {self.base.STARTUP_SECONDS}\n")

    def battery(self):
        """Collect, certify and publish, in order, each a child process with exactly the
        Linux bridge's machine variables, so no token reaches it. The status is rewritten
        with a growing count while each runs."""
        for command in BATTERY:
            code = self.worker.machine.watch([str(self.bh), "evidence", command],
                                             env=self.machine_variables(), cwd=self.harness,
                                             beat=self.beat)
            if code != 0:
                raise self.base.StageFailed(f"bh evidence {command} exit {code}")

    def machine_variables(self):
        layout, base = self.worker.layout, self.base
        return {"BH_LINUX_DISPLAY": base.DISPLAY, "BH_LINUX_RUN_HOME": str(layout.home),
                "BH_LINUX_PROTON_RUNNER": str(layout.runners / base.runner_name(self.worker.pins)),
                "BH_LINUX_WINE_PREFIX": str(layout.prefix)}

    def beat(self):
        status = self.worker.status
        status["beats"] = status.get("beats", 0) + 1
        self.worker.write_status()

    def pack(self):
        """Pack the battery's evidence owner-only, renamed into place, and put the
        archive's size and SHA256 in the status. None once packed, else the error's code."""
        partial = self.evidence.with_name(self.evidence.name + ".part")
        try:
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with (os.fdopen(descriptor, "wb") as stream,
                  tarfile.open(fileobj=stream, mode="w:gz") as archive):
                for name in self.evidence_files():
                    archive.add(self.harness / name, arcname=name, recursive=False)
            os.replace(partial, self.evidence)
            self.worker.status["evidence_archive"] = {
                "bytes": self.evidence.stat().st_size, "sha256": sha256(self.evidence)}
        except (OSError, tarfile.TarError) as error:
            return self.base.error_code(error)
        return None

    def evidence_files(self):
        """The evidence's paths, relative to the harness and sorted: exactly the lock, the
        certificate and its records, and the files under the report and data folders.
        Only regular files count, and no link is followed."""
        root = self.harness
        names = [*EVIDENCE_FILES,
                 *(f"private/{path.name}" for path in (root / "private").glob(EVIDENCE_RECORDS))]
        for tree in EVIDENCE_TREES:
            for folder, _, files in os.walk(root / tree):
                names += [os.path.relpath(os.path.join(folder, name), root) for name in files]
        return sorted(name for name in names if regular(root / name))


def write_new(path, text):
    """A fresh root-only file in place of whatever is at `path`, never written through a
    link there."""
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(text)


def regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()

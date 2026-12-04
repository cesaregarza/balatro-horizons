"""The certification job's own stage: run the evidence battery, then pack the battery's
evidence for the controller.

The worker loads this file by its path for a certify job, beside the stages both jobs
share, and hands it the worker, the worker's module and those stages. It uses only the
standard library and imports nothing from the controller's package.
"""

import os

# The battery's commands, in order.
BATTERY = ("collect", "certify", "publish")
# What the evidence archive holds, relative to the harness, and nothing else: nothing from
# the runtime directory, the worker's environment file or the rest of private/.
EVIDENCE_FILES = ("private/environment.lock.json", "private/capability-certificate.json")
EVIDENCE_RECORDS = "capability-record-*.json"
EVIDENCE_TREES = ("reports/verification", "data")


class KindStages:
    def __init__(self, worker, base, setup):
        self.worker = worker
        # The worker's module: its failure, its checks and its launch recipe.
        self.base = base
        self.setup = setup

    def stages(self):
        return (("battery", self.battery),)

    def battery(self):
        """Collect, certify and publish, in order, each run as the harness's long commands
        are, with a heartbeat while it runs."""
        for command in BATTERY:
            code = self.setup.run_bh("evidence", command)
            if code != 0:
                raise self.base.StageFailed(f"bh evidence {command} exit {code}")

    def pack(self):
        """Pack the battery's evidence; None once packed, else the error's code."""
        root = self.setup.harness
        return self.setup.pack([(root / name, name) for name in self.evidence_files()])

    def evidence_files(self):
        """The evidence's paths, relative to the harness and sorted: exactly the lock, the
        certificate and its records, and the files under the report and data folders.
        Only regular files count, and no link is followed."""
        root = self.setup.harness
        names = [*EVIDENCE_FILES,
                 *(f"private/{path.name}" for path in (root / "private").glob(EVIDENCE_RECORDS))]
        for tree in EVIDENCE_TREES:
            for folder, _, files in os.walk(root / tree):
                names += [os.path.relpath(os.path.join(folder, name), root) for name in files]
        return sorted(name for name in names if self.base.regular(root / name))

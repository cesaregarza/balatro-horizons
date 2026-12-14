"""The worker channel over SSH: each tick reads the running worker's status file.

A read that fails or finds nothing is no news, so the heartbeat grace applies. A status
reports the worker's heartbeat count, that the worker finished, or the stage that failed;
one kept from the scripted driver reports how many of its moves committed.
"""

from .provider import WorkerReport, worker_failure


class SshChannel:
    def __init__(self, ledger, link):
        self.ledger = ledger
        self.link = link

    def report(self, run_id, timeout):
        """The status of the game on the worker `run_id`."""
        worker = self.ledger.get(run_id)
        game = self.ledger.game_of(worker)
        read = self.link.read_status(worker, game, timeout=timeout)
        if read.malformed:
            return WorkerReport(failure="worker_status_malformed")
        if read.mismatched:
            return WorkerReport(failure="worker_status_mismatch")
        status = read.status
        if status is None:
            return WorkerReport()
        if status.state == "failed":
            return WorkerReport(failure=worker_failure(game, status), status=status)
        return WorkerReport(actions=status.actions, beats=status.beats,
                            finished=status.state == "finished", status=status)

"""A worker is reused only by the release whose scripts set it up. A reused worker keeps the
scripts it was set up with, so a controller of another release would drive it with a job
those scripts may not read. Each fresh worker's setup is recorded in its pool's history
with the release's own digest, and a worker that no record names this release for is
retired, not reused, and its next game goes to a fresh worker."""

import json
import re

import pytest
from cloud_support import FakeTransport, finished, run_of, worker_status
from seeded_support import SEEDS, seed_file, seeded_cloud

from balatro_horizons.cloud import install, pool
from balatro_horizons.cloud.model_run import EpisodeChoice


class Transport(FakeTransport):
    """Every reset passes, and every game finishes at once with its archive."""

    def __init__(self):
        super().__init__()
        self.resets = []

    def run(self, argv, **options):
        command = argv[-1]
        if "worker.py reset " in command:
            self.resets.append(command)
            return finished(argv, 0, stdout=b"f" * 64)
        if command.startswith("cat ") and "status.json" in command:
            game = re.search(r"/games/([^/]+)/status.json", command)[1]
            identity = {"game_id": game, "worker_id": run_of(argv), "assignment": 1}
            status = worker_status("finished", evidence=self.evidence)
            status["evidence_archive"].update(identity)
            return finished(argv, 0, stdout=json.dumps(status | identity).encode())
        return super().run(argv, **options)


def one_worker_two_games(tmp_path):
    cloud, _ = seeded_cloud(tmp_path, 1)
    cloud.transport = Transport()
    controller = cloud.controller(channel=None)
    order = ["trial-0", "trial-1"]
    choice = EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:2]))
    result = controller.launch_batch(order, choice=choice, workers=1)
    assert [r["outcome"] for r in result] == ["launched"], result
    return cloud, controller, order


def events(cloud, first, action):
    return [(e.worker, e.reason) for e in pool.read(cloud.ledger, first).history
            if e.action == action]


def test_a_fresh_worker_records_its_release_and_that_release_reuses_it(tmp_path):
    cloud, ctl, order = one_worker_two_games(tmp_path)
    ctl.supervise()
    worker, = pool.read(cloud.ledger, order[0]).workers
    assert events(cloud, order[0], "setup") == [(worker, install.scripts_release())]
    assert cloud.ledger.get(worker).games == order
    assert len(cloud.transport.resets) == 1 and not events(cloud, order[0], "retire")


def test_the_release_is_the_digest_of_every_script_the_install_pushes():
    names = sorted({*install.WORKER_FILES, *install.KIND_FILES.values()})
    release = install.scripts_release()
    assert re.fullmatch(r"[0-9a-f]{64}", release)
    assert release == install.scripts_release(install.WORKER_SOURCE)
    assert all((install.WORKER_SOURCE / name).is_file() for name in names)


@pytest.mark.parametrize("setup_by", ["0" * 64, None], ids=["older-release", "no-record"])
def test_a_worker_another_release_set_up_is_retired_and_its_next_game_gets_a_fresh_one(
        tmp_path, setup_by):
    cloud, ctl, order = one_worker_two_games(tmp_path)
    first, = pool.read(cloud.ledger, order[0]).workers
    ctl.step(first)
    # The worker was set up, and its first game started, before this release took over.
    record = pool.read(cloud.ledger, order[0])
    assert [e.worker for e in record.history if e.action == "setup"] == [first]
    record.history = [e for e in record.history if e.action != "setup"]
    if setup_by is not None:
        record.record(cloud.ledger, ctl.clock(), "setup", first, order[0], setup_by)
    record.save(cloud.ledger)
    ctl.supervise()
    record = pool.read(cloud.ledger, order[0])
    assert events(cloud, order[0], "retire") == [(first, "release_changed")]
    assert cloud.ledger.get(first).games == order[:1] and not cloud.transport.resets
    fresh = cloud.ledger.get_game(order[1]).worker_id
    assert fresh != first and cloud.ledger.get(fresh).games == order[1:]
    assert (fresh, install.scripts_release()) in events(cloud, order[0], "setup")
    assert record.state == "complete"
    assert all(cloud.ledger.get_game(name).store_import == "imported" for name in order)

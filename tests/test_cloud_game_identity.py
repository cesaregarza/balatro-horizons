"""A status and an archive are the run's only when they name its game, its assignment and
its worker. One game per worker: the game and the worker are both named for the run, and
its one assignment is the first.

The controller's read refuses a status, or a status's archive, that names any other, as a
stale file left by an earlier game would; the run ends worker_status_mismatch and nothing
is copied. Setup's own status is news only once it failed. A reset that failed retires
the worker. What the run keeps of a status leaves the identity out, so its record stays
in the shape earlier releases read.
"""

import json

import pytest
from cloud_support import (
    EPISODE_ARCHIVE,
    IDENTITY_KEYS,
    Cloud,
    described,
    game_identity,
    worker_status,
)
from test_cloud_play import running

from balatro_horizons.cloud import install, results
from balatro_horizons.cloud.ledger import Archive

OWN = game_identity("r1")
IDENTITY = sorted(IDENTITY_KEYS)


@pytest.fixture
def cloud(tmp_path):
    return Cloud(tmp_path / "cloud")


def finished_with(identity, archive_identity=None):
    """A finished play status with its archive, each naming the identity given."""
    status = worker_status("finished", "episode", beats=9, evidence=EPISODE_ARCHIVE)
    status["evidence_archive"] |= archive_identity or identity
    return status | identity


def read_once(cloud, status):
    """Read `status` once in a tick; the run's game, as the ledger then holds it."""
    controller = running(cloud)
    cloud.transport.statuses = [status]
    cloud.clock.advance(10)
    controller.tick()
    return cloud.game()


@pytest.mark.parametrize("identity", [
    OWN | {"game_id": "r0"},
    OWN | {"assignment": 2},
    OWN | {"worker_id": "r0"},
    dict.fromkeys(IDENTITY),
], ids=["another-game", "another-assignment", "another-worker", "none"])
def test_a_stale_status_is_refused_and_nothing_is_copied(cloud, identity):
    game = read_once(cloud, finished_with(identity))
    cloud.assert_torn_down("r1", "worker_status_mismatch")
    assert game.worker_status is None and game.results_copy is None
    assert "evidence" not in cloud.transport.steps()
    assert not (cloud.root / "results").exists()


@pytest.mark.parametrize("archive", [OWN | {"game_id": "r0"}, dict.fromkeys(IDENTITY)],
                         ids=["another-game", "none"])
def test_a_status_whose_archive_is_another_games_is_refused(cloud, archive):
    game = read_once(cloud, finished_with(OWN, archive))
    cloud.assert_torn_down("r1", "worker_status_mismatch")
    assert game.results_copy is None and "evidence" not in cloud.transport.steps()


def test_the_copy_itself_refuses_an_archive_packed_for_another_game(cloud, tmp_path):
    game = read_once(cloud, worker_status(beats=1) | OWN)
    archive = finished_with(OWN | {"game_id": "r0"})["evidence_archive"]
    outcome = results.copy_evidence(None, cloud.ledger.get("r1"), game,
                                    Archive.model_validate(archive), tmp_path / "ledger",
                                    cloud.clock)
    assert outcome == "evidence_identity_mismatch"
    assert not (tmp_path / "ledger").exists()


def test_the_runs_own_status_and_archive_are_kept_without_their_identity(cloud):
    game = read_once(cloud, finished_with(OWN))
    assert game.results_copy == "copied"
    kept = json.loads((cloud.root / "games" / "r1.json").read_text())["worker_status"]
    assert not set(IDENTITY) & (kept.keys() | kept["evidence_archive"].keys())
    assert kept["evidence_archive"] == described(EPISODE_ARCHIVE)


def test_setup_is_news_only_once_it_failed_and_only_from_the_runs_worker(cloud, tmp_path):
    setup = {"worker_id": "r1"}
    game = read_once(cloud, worker_status("running", "dependencies") | setup)
    assert cloud.ledger.get("r1").state == "running" and game.worker_status is None
    other = Cloud(tmp_path / "other")
    read_once(other, worker_status("running", "dependencies") | {"worker_id": "r0"})
    other.assert_torn_down("r1", "worker_status_mismatch")
    failed = Cloud(tmp_path / "failed")
    read_once(failed, worker_status("failed", "dependencies", "uv.tar.gz sha256 mismatch")
              | setup)
    failed.assert_torn_down("r1", "worker_failed:dependencies")


def test_a_failed_reset_retires_the_worker_under_its_own_name(cloud):
    read_once(cloud, worker_status("failed", "reset", "reset unproved: processes") | OWN)
    cloud.assert_torn_down("r1", "worker_reset_failed")
    assert cloud.game().worker_status.reason == "reset unproved: processes"


def test_the_status_read_is_the_games_own_then_setups(cloud):
    # The identity these tests state is the controller's own.
    controller = cloud.controller()
    assert controller.launch("r1")["outcome"] == "launched"
    assert install.game_identity(cloud.game()) == OWN
    command = install.status_command("r1")
    assert command.index("/var/lib/bh-worker/games/r1/status.json") < command.index(
        "/var/lib/bh-worker/setup.json")

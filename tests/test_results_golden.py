"""A report's bytes don't depend on the ledger's shape. The same seeded runs, recorded as one
record per run as before workers, or as a worker and its game, write the same five files,
byte for byte, as the release before workers wrote them. The digests below were taken by
running this scenario on that release."""

import hashlib
import os
import uuid
from datetime import UTC, datetime

from results_support import SEEDS, World, historical_configs

from balatro_horizons.cloud import games
from balatro_horizons.cloud.ledger import GAME_FIELDS, RunRecord
from balatro_horizons.results import plan as results_plan
from balatro_horizons.results.report import report

PLAN_ID = uuid.UUID(int=7)
SALT = bytes(range(32))
CREATED = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
# From the release before workers, on this scenario.
GOLDEN = {
    "SHA256SUMS": "eb08a2433137ff45471e0553a299822f2d5fc484cae10a29db2ce0eb773da441",
    "conditions.csv": "d7d196e136b8aefb85301b798ef4eb14cde42b8885614ccb02aa9d4de703130d",
    "index.html": "e200832ca77cc49033bf7f71f1ca777f5213b8749f24f2ff413fe7fdaaf33748",
    "results.json": "e14f2262123ab3febdb964b4ca8d388f849b37281332a3d544e54e3691d1c7be",
    "seeds.csv": "1d437c3ea4b45c1cb5256026ea018dd04d6d5d953b28296d6a47af47a287fe69",
}


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return CREATED


def scenario(tmp_path, monkeypatch):
    """The report tests' runs, under a plan whose ID, salt and time are fixed."""
    monkeypatch.setattr(results_plan.uuid, "uuid4", lambda: PLAN_ID)
    monkeypatch.setattr(results_plan.secrets, "token_bytes", lambda size: SALT[:size])
    monkeypatch.setattr(results_plan, "datetime", FixedClock)
    world = World(tmp_path, monkeypatch, config_root=historical_configs(tmp_path))
    for index, seed in enumerate(SEEDS):
        world.run(seed, outcome="WIN" if index % 2 else "GAME_LOSS")
        world.run(seed, "heuristic", outcome="GAME_LOSS")
    return world


def digests(world, out):
    folder = report(world.data, world.settings, world.plan["plan_id"], out)
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
            for name in sorted(os.listdir(folder))}


def as_workers(ledger):
    """Each run as this release writes it: its game in a record of its own, and a worker
    that names it and keeps none of its fields."""
    for record in ledger.runs():
        game = ledger.game_of(record)
        # The scenario's runs name their end only in their last move, where a teardown
        # would also have set the reason the view reads.
        game.result = game.result or record.history[-1].reason
        ledger.save_game(game)
        worker = RunRecord.model_validate(
            record.model_dump() | {name: RunRecord.model_fields[name].default
                                   for name in GAME_FIELDS} | {"games": [game.game_id]})
        ledger.save(worker)
        assert ledger.game_of(worker) == game
    assert all(games.ids(record) == [record.run_id] for record in ledger.runs())


def test_a_ledger_from_before_workers_reports_the_bytes_it_always_did(tmp_path, monkeypatch):
    assert digests(scenario(tmp_path, monkeypatch), tmp_path / "out") == GOLDEN


def test_the_same_runs_as_workers_and_games_report_the_same_bytes(tmp_path, monkeypatch):
    world = scenario(tmp_path, monkeypatch)
    as_workers(world.ledger)
    assert digests(world, tmp_path / "out") == GOLDEN

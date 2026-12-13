"""A report's bytes don't depend on the ledger's shape. The same seeded runs, recorded as one
record per run as before workers, or as a worker and its game, write the same five files,
byte for byte, as the release before workers wrote them. The digests below were taken by
running this scenario on that release."""

import hashlib
import os
import uuid
from datetime import UTC, datetime

from results_support import SEEDS, World

from balatro_horizons.cloud import games
from balatro_horizons.cloud.ledger import GAME_FIELDS, RunRecord
from balatro_horizons.results import plan as results_plan
from balatro_horizons.results.report import report

PLAN_ID = uuid.UUID(int=0x1761)
SALT = bytes(range(32))
CREATED = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
# From the release before workers, on this scenario.
GOLDEN = {
    "SHA256SUMS": "c1f42ab7151401da136443704ca7a8e202ac734a0df075f56adc3dd2091b7197",
    "conditions.csv": "d7d196e136b8aefb85301b798ef4eb14cde42b8885614ccb02aa9d4de703130d",
    "index.html": "e025891e8fbe3d9d5fc56ece2bb303fd8fc677ec59d04469e949205c37f6aec3",
    "results.json": "70879e18798bf8ca132c06c1c78e466505fc52479870ec4f5ef68ceaacf49c2e",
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
    world = World(tmp_path, monkeypatch)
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

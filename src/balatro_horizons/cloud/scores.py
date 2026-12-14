"""Seed-blind comparisons from the ordered launch and imported game summaries only."""

from statistics import fmean
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from balatro_horizons.harness.terminals import GAME_TERMINAL_OUTCOMES, VALID_GAME_OUTCOMES

from .ledger import GameId, Ledger, LedgerDamaged
from .pool import cleared, pools
from .run_facts import MODEL_ID, load_facts


class ScoreArchive(BaseModel):
    """Retired launches and published studies. Keep the original ledger and seed plans intact."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    pools: frozenset[GameId]
    studies: frozenset[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]]

    @classmethod
    def read(cls, root):
        try:
            data = (root / "score-archive.json").read_bytes()
        except FileNotFoundError:
            return cls(pools=[], studies=[])
        return cls.model_validate_json(data)


def scored(root, game, variant):
    """Match the native import to its signed column. Unverified history stays unscored."""
    if (not game or not game.ended or game.classification != "seeded"
            or game.store_import != "imported"):
        return False
    summary = game.seeded_summary
    if (not summary or summary.evidence != "native"
            or summary.outcome not in VALID_GAME_OUTCOMES):
        return False
    model = game.model_run
    played = ((model.agent, model.model, model.reasoning_effort) if model
              else ("heuristic", None, None))
    if played != (variant.agent, variant.model, variant.effort):
        return False
    if game.soul_check:
        facts = load_facts(root, game.game_id)
        if (not facts or facts.run_id != game.game_id or not facts.soul_check
                or facts.soul_check.policy != game.soul_check):
            return False
    return True


def paired_cost(games, paired):
    """Mean model cost on exactly the scored positions behind the paired win rate."""
    if not paired:
        return None
    measured = 0
    for index in paired:
        game = games[index]
        if game.model_run is None:  # Heuristic, with no model calls.
            continue
        if not cleared(game.model_spend):
            return None
        # Sum in the proxy's whole micro-dollars so equal costs tie in any order.
        measured += round(game.model_spend.measured_usd * 1_000_000)
    return measured / (1_000_000 * len(paired))


def mark_frontier(rows):
    """Cheapest first, best at a given price first. Keep exact ties together."""
    priced = [row for row in rows if row["paired_model_usd_per_game"] is not None]
    best = (-1, 0)
    for row in sorted(priced, key=lambda r: (r["paired_model_usd_per_game"], -r["paired_wins"])):
        score = (row["paired_wins"], -row["paired_model_usd_per_game"])
        best = max(best, score)
        row["on_frontier"] = score == best


def column(variant, games, valid, paired):
    paired_wins = sum(valid[index].outcome == "WIN" for index in paired)
    summaries = list(valid.values())
    wins = sum(s.outcome == "WIN" for s in summaries)
    losses = sum(s.outcome == "GAME_LOSS" for s in summaries)
    spend = [g.model_spend for g in games if g and g.model_run]
    measured = [s.measured_usd for s in spend if s]

    def mean(field):
        values = [getattr(s, field) for s in summaries if getattr(s, field) is not None]
        return fmean(values) if values else None

    return {
        "preset": variant.preset, "agent": variant.agent, "effort": variant.effort,
        "model": variant.model if not variant.model or MODEL_ID.fullmatch(variant.model)
        else "unknown",
        "planned": len(games), "valid": len(summaries), "wins": wins, "game_losses": losses,
        "other_endings": sum(s.outcome not in GAME_TERMINAL_OUTCOMES for s in summaries),
        "synthetic": sum(1 for g in games if g and g.seeded_summary
                         and g.seeded_summary.evidence == "synthetic"),
        "win_rate": wins / len(summaries) if summaries else None,
        "paired_wins": paired_wins, "paired_win_rate": paired_wins / len(paired) if paired else None,
        "paired_model_usd_per_game": paired_cost(games, paired), "on_frontier": None,
        "mean_ante": mean("ante"), "mean_rounds": mean("rounds"), "mean_actions": mean("actions"),
        "model_usd": round(sum(measured), 6) if measured or not variant.model else None,
        "model_pending": any(not cleared(s) for s in spend),
    }


def compare(ledger, pool, games, workers):
    # Order is seed-major. Pair on position within this launch, never on completion
    # order, queue name, worker or any identifier derived from the seed.
    width = len(pool.variants)
    columns, valid = [], []
    for i, variant in enumerate(pool.variants):
        entries = [games.get(name) for name in pool.order[i::width]]
        for game in entries:
            if game and (game.batch != pool.key or game.worker_id not in pool.workers):
                raise LedgerDamaged("POOL_DAMAGED")
        columns.append(entries)
        valid.append({j: game.seeded_summary for j, game in enumerate(entries)
                      if scored(ledger.root, game, variant)})
    paired = set.intersection(*(set(v) for v in valid))
    rows = [column(v, entries, results, paired)
            for v, entries, results in zip(pool.variants, columns, valid, strict=True)]
    mark_frontier(rows)
    costs = []
    for name in pool.workers:
        worker = workers.get(name)
        if worker:
            if worker.pool_id != pool.key:
                raise LedgerDamaged("POOL_DAMAGED")
            if worker.settled_usd is not None:
                costs.append(worker.settled_usd)
    return {
        "created_at": pool.history[0].at.isoformat(), "queue": pool.queue, "state": pool.state,
        "paired": len(paired), "stake": pool.stake,
        "infrastructure_usd": round(sum(costs), 6) if len(costs) == len(pool.workers) else None,
        "rows": rows,
    }


def benchmark_scores(data_dir):
    ledger = Ledger(data_dir / "cloud")
    archive = ScoreArchive.read(ledger.root)
    launches = [p for p in pools(ledger) if p.variants and p.key not in archive.pools]
    if not launches:
        return []
    records = ledger.read()
    games = {g.game_id: g for g in records.games}
    workers = {w.run_id: w for w in records.runs}
    return [compare(ledger, p, games, workers)
            for p in sorted(launches, key=lambda p: p.history[0].at, reverse=True)]

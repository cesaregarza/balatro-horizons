"""Comparisons from each ordered launch and its imported game summaries.

One function, `panel_key`, reads the private root, and never writes in it: on every call it
checks the configured root and that its marker is already in place, then, for each launch
position, it reads the games' private records, their bound seeds and their deck and stake,
as a continuation does before reusing a panel. It does this only to tell which launches
played the same games on the same stake, so they can be compared across launches. It
returns a digest that stays in this process and is never part of a response; a launch it
can't read or verify is shown on its own. Nothing else here reads the private root.
"""

import hashlib
import json
import re
from statistics import fmean
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field

from balatro_horizons.harness.terminals import GAME_TERMINAL_OUTCOMES, VALID_GAME_OUTCOMES

from .continuation import chains, reports
from .ledger import GameId, Ledger
from .pool import cleared, closed_charge
from .run_facts import MODEL_ID, load_facts
from .seeded import bound_seed, marked_root, seeded_run
from .settings import load_settings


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


def paired_cost(games, paired, earlier=None):
    """Mean model cost per game on exactly the scored positions behind the paired win rate,
    earlier attempts included, as a range: measured spend alone, then with the charges held
    for calls no usage priced. None until every attempt's spend is settled: final, with
    nothing open and no reservation exceeded."""
    if not paired:
        return None
    measured = held = 0
    attempts = [games[i] for i in paired] + [g for i, later in (earlier or {}).items() if i in paired
                                             for g in later]
    for game in attempts:
        if game.model_run is None:  # Heuristic, with no model calls.
            continue
        most = closed_charge(game.model_spend)
        if most is None:
            return None
        # Sum in the proxy's whole micro-dollars so equal costs tie in any order.
        spent = round(game.model_spend.measured_usd * 1_000_000)
        measured, held = measured + spent, held + most - spent
    per_game = 1_000_000 * len(paired)
    return {"low": measured / per_game, "high": (measured + held) / per_game}


def mark_frontier(rows):
    """Cheapest first, best at a given price first, on the high end of each cost range, so a
    held charge never makes a model look cheaper than it might be. Keep exact ties
    together."""
    def cost(row):
        return row["paired_model_usd_per_game_range"]["high"]

    priced = [row for row in rows if row["paired_model_usd_per_game_range"] is not None]
    best = (-1, 0)
    for row in sorted(priced, key=lambda r: (cost(r), -r["paired_wins"])):
        score = (row["paired_wins"], -cost(row))
        best = max(best, score)
        row["on_frontier"] = score == best


def column(variant, games, valid, paired, earlier):
    paired_wins = sum(valid[index].outcome == "WIN" for index in paired)
    summaries = list(valid.values())
    wins = sum(s.outcome == "WIN" for s in summaries)
    losses = sum(s.outcome == "GAME_LOSS" for s in summaries)
    attempts = [g for later in earlier.values() for g in later]
    spend = [g.model_spend for g in [*games, *attempts] if g and g.model_run]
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
        "paired_model_usd_per_game_range": paired_cost(games, paired, earlier),
        "on_frontier": None,
        "retries": len(attempts),
        "held_usd": round(sum(s.exposure_usd for s in spend if s), 6),
        "mean_ante": mean("ante"), "mean_rounds": mean("rounds"), "mean_actions": mean("actions"),
        "model_usd": round(sum(measured), 6) if measured or not variant.model else None,
        "model_pending": any(not cleared(s) for s in spend),
    }


# A teardown reason a game ended with, as the ledger writes one; anything else reads unknown.
ENDING = re.compile(r"[a-z][a-z_]{0,40}(:[a-z][a-z_]{0,40})?")
RESULTS = {"WIN": "win", "GAME_LOSS": "game_loss"}


def ending(game):
    """How a game ended when it wasn't a scored win or loss: its teardown reason when that
    was a failure, else its summary's outcome code."""
    if game.result not in (None, "succeeded"):
        return game.result if ENDING.fullmatch(game.result) else "unknown"
    return game.seeded_summary.outcome if game.seeded_summary else None


def spend_of(game):
    spend = game.model_spend if game else None
    return {"model_usd": spend.measured_usd if spend else None,
            "held_usd": spend.exposure_usd if spend else None}


def settled(game):
    """Whether a game's cost is final: closed, or a heuristic with no model calls."""
    return bool(game) and (game.model_run is None or closed_charge(game.model_spend) is not None)


def game_entry(game, scored_summary, earlier, open_launch):
    """One agent's game at one position. Position is its only key: no seed, deck, game or
    worker ID, and no link. A position that never started is queued only while its launch
    can still start it, and is otherwise not run, as the Cloud Workers status reads it."""
    if game is None or game.state == "assigned":
        state = "queued" if open_launch else "not_run"
    elif game.ended and game.start_sent_at is None:
        state = "not_run"
    elif not game.ended:
        state = "playing"
    else:
        state = "awaiting_import" if game.import_pending else "ended"
    summary = game.seeded_summary if game else None
    if scored_summary:
        result = RESULTS.get(scored_summary.outcome, "other")
    else:
        result = "not_scored" if state in ("ended", "not_run") else None
    return {
        "state": state, "result": result,
        "ending": ending(game) if game and result in ("other", "not_scored") else None,
        "ante": summary.ante if summary else None, "rounds": summary.rounds if summary else None,
        "actions": summary.actions if summary else None, **spend_of(game),
        "settled": settled(game) and all(settled(attempt) for attempt in earlier),
        "replayed": [{"ending": ending(attempt), **spend_of(attempt)} for attempt in earlier],
    }


def positions(columns, valid, earlier, open_launch):
    """Each position in launch order, with every agent's game there. A replayed position
    shows its last attempt and every replaced one before it, and still counts once."""
    return [{"position": j + 1,
             "games": [game_entry(entries[j], results.get(j), previous.get(j, []), open_launch)
                       for entries, results, previous in zip(columns, valid, earlier,
                                                             strict=True)]}
            for j in range(len(columns[0]))]


def compare(ledger, pool, games, workers):
    # Order is seed-major. Pair on position within this launch, never on completion
    # order, queue name, worker or any identifier derived from the seed.
    width = len(pool.variants)
    later = chains(pool)
    columns, valid, earlier = [], [], []
    for i, variant in enumerate(pool.variants):
        names = pool.order[i::width]
        entries = [games.get(later[name][-1] if name in later else name) for name in names]
        earlier.append({j: [games[a] for a in [name, *later[name][:-1]]]
                        for j, name in enumerate(names) if name in later})
        columns.append(entries)
        valid.append({j: game.seeded_summary for j, game in enumerate(entries)
                      if scored(ledger.root, game, variant)})
    paired = set.intersection(*(set(v) for v in valid))
    rows = [column(v, entries, results, paired, previous)
            for v, entries, results, previous in zip(pool.variants, columns, valid, earlier, strict=True)]
    mark_frontier(rows)
    assigned = [game for entries in columns for game in entries if game]
    costs = []
    for name in pool.workers:
        worker = workers.get(name)
        if worker:
            if worker.settled_usd is not None:
                costs.append(worker.settled_usd)
    return {
        "created_at": pool.history[0].at.isoformat(), "queue": pool.queue, "state": pool.state,
        "finished": sum(g.ended and g.start_sent_at is not None for g in assigned),
        "playing": sum(g.state == "playing" for g in assigned),
        "awaiting_import": sum(g.ended and g.import_pending for g in assigned),
        "paired": len(paired), "stake": pool.stake,
        "infrastructure_usd": round(sum(costs), 6) if len(costs) == len(pool.workers) else None,
        "rows": rows,
        "positions": positions(columns, valid, earlier, pool.state in ("binding", "running")),
    }


# A launch's bindings never change: keep each panel key this process verified.
PANELS = {}


def panel_key(settings, ledger_root, view):
    """A digest of the launch's stake and, position by position, the seed and deck and stake
    bound to it, or None unless every game at every position has a private record that
    names it and agrees with the others there. The root is checked on every call; a launch's
    records are read once per process under each verified root."""
    try:
        root = marked_root(settings, ledger_root)
    except ValueError:
        return None
    memo = (str(root), str(ledger_root), view.history[0].at, tuple(view.order))
    if memo in PANELS:
        return PANELS[memo]
    width = len(view.variants)
    panel = []
    try:
        for start in range(0, len(view.order), width):
            bindings = set()
            for name in view.order[start:start + width]:
                bound = seeded_run(root, name)
                if not bound or bound.run_id != name:
                    return None
                pair = bound.configuration
                bindings.add((bound_seed(root, bound.seed_ref), pair and (pair.deck, pair.stake)))
            if len(bindings) != 1:
                return None
            panel.append(bindings.pop())
    except (OSError, ValueError):
        return None
    key = hashlib.sha256(json.dumps([view.stake, panel]).encode()).hexdigest()
    PANELS[memo] = key
    return key


def read_cloud_settings(path):
    """The controller's settings, or None without a settings file or when it can't be read."""
    if path is None:
        return None
    try:
        return load_settings(path)
    except (OSError, ValueError, yaml.YAMLError):
        return None


def group(launches, keys):
    """Label each launch with its group: the first launch on the same panel and stake, its
    stake and its game count. A launch with no key stands alone and says so."""
    first = {}
    for launch, key in sorted(zip(launches, keys, strict=True), key=lambda pair: pair[0]["created_at"]):
        if key is not None:
            first.setdefault(key, launch["created_at"])
    for launch, key in zip(launches, keys, strict=True):
        launch["group"] = {"label": first.get(key, launch["created_at"]), "stake": launch["stake"],
                           "games": len(launch["positions"]), "verified": key is not None}


def benchmark_scores(data_dir, settings_path=None):
    ledger = Ledger(data_dir / "cloud")
    archive = ScoreArchive.read(ledger.root)
    records = ledger.read()
    games = {g.game_id: g for g in records.games}
    workers = {w.run_id: w for w in records.runs}
    shown = [p for p, hidden in reports(ledger, games, workers, archive.pools)
             if p.variants and not hidden]
    settings = read_cloud_settings(settings_path)
    launches = [compare(ledger, p, games, workers) for p in shown]
    group(launches, [settings and panel_key(settings, ledger.root, p) for p in shown])
    return launches

"""Comparisons from each ordered launch and its imported game summaries.

The panel key and the optional comparison read the private root without writing in it.
On every call `panel_key` checks the configured root and its marker. For each launch
position, it reads the games' private records, their bound seeds and their deck and stake,
as a continuation does before reusing a panel. It does this only to tell which launches
played the same games on the same stake, so they can be compared across launches. It
returns a digest that stays in this process. A sandboxed reader can use the controller's
record of which launches matched, without learning the digest or opening the private root.
"""

import hashlib
import json
import re
from statistics import fmean, median
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field

from balatro_horizons.harness.terminals import GAME_TERMINAL_OUTCOMES, VALID_GAME_OUTCOMES

from .comparison import (
    Published,
    Selection,
    protocol,
    published,
    read_private,
    require,
    selected,
)
from .continuation import reports, scored_attempts
from .durable import durable_json
from .ledger import GameId, Ledger
from .pool import cleared, closed_charge
from .reconcile import RECONCILE_LOCK_WAIT_SECONDS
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


def score_spend(game):
    """The price of the decisions used in this game. Never change a worker's bill."""
    spend = game.model_spend
    prior = game.replayed
    if not prior or not spend:
        return spend
    return spend.model_copy(update={
        "measured_usd": round(spend.measured_usd + prior.measured / 1e6, 6),
        "exposure_usd": round(spend.exposure_usd + prior.held / 1e6, 6),
    })


def paired_cost(games, paired):
    """Price exactly the scored games behind the paired win rate, including their holds."""
    if not paired:
        return None
    measured = held = 0
    for index in paired:
        game = games[index]
        if game.model_run is None:  # Heuristic, with no model calls.
            continue
        spend = score_spend(game)
        most = closed_charge(spend)
        if most is None:
            return None
        # Sum in the proxy's whole micro-dollars so equal costs tie in any order.
        spent = round(spend.measured_usd * 1_000_000)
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


def play_seconds(game):
    """Use one episode's clock. A worker can play several games before teardown."""
    status = game.worker_status
    if not status or status.stage != "episode" or status.state != "finished":
        return None
    start, end = status.started_at.get("episode"), status.finished_at
    if not start or not end or end <= start:
        return None
    seconds = (end - start).total_seconds()
    if game.replayed:
        # Clock durations include reconstructing the saved moves on the replacement.
        seconds = game.replayed.seconds + max(0, seconds - game.replayed.replay_seconds)
    return seconds


def column(variant, games, valid, paired):
    paired_wins = sum(valid[index].outcome == "WIN" for index in paired)
    summaries = list(valid.values())
    wins = sum(s.outcome == "WIN" for s in summaries)
    losses = sum(s.outcome == "GAME_LOSS" for s in summaries)
    spend = [score_spend(games[i]) for i in valid if games[i].model_run]
    measured = [s.measured_usd for s in spend if s]
    durations = [seconds for i in valid if (seconds := play_seconds(games[i])) is not None]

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
        "paired_model_usd_per_game_range": paired_cost(games, paired),
        "on_frontier": None,
        "held_usd": round(sum(s.exposure_usd for s in spend if s), 6),
        "mean_ante": mean("ante"), "mean_rounds": mean("rounds"), "mean_actions": mean("actions"),
        "timed_games": len(durations),
        "median_play_seconds": median(durations) if durations else None,
        "longest_play_seconds": max(durations, default=None),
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
    spend = score_spend(game) if game else None
    return {"model_usd": spend.measured_usd if spend else None,
            "held_usd": spend.exposure_usd if spend else None}


def settled(game):
    """Whether a game's cost is final: closed, or a heuristic with no model calls."""
    return bool(game) and (game.model_run is None or closed_charge(game.model_spend) is not None)


def played(game):
    """Whether an ended game was played: it has a record only a started game can have, a start
    timestamp, a spend record or an imported result. Some games predate the start timestamp.
    Only displays read this; anything that grants a redo or a continuation still requires the
    start timestamp."""
    return (game.start_sent_at is not None or game.model_spend is not None
            or (game.store_import == "imported" and game.seeded_summary is not None))


def game_entry(game, scored_summary, open_launch):
    """One agent's game at one position. Position is its only key: no seed, deck, game or
    worker ID, and no link. A position that never started is queued only while its launch
    can still start it, and is otherwise not run, as the Cloud Workers status reads it."""
    if game is None or game.state == "assigned":
        state = "queued" if open_launch else "not_run"
    elif game.ended and not played(game):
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
        "play_seconds": play_seconds(game) if scored_summary else None,
        "settled": settled(game),
    }


def positions(columns, valid, open_launch):
    """One game per agent and position. Cloud Workers keeps the attempt history."""
    return [{"position": j + 1,
             "games": [game_entry(entries[j], results.get(j), open_launch)
                       for entries, results in zip(columns, valid, strict=True)]}
            for j in range(len(columns[0]))]


def summarize(ledger, variants, columns, open_launch):
    valid = [{j: game.seeded_summary for j, game in enumerate(entries)
              if scored(ledger.root, game, variant)}
             for variant, entries in zip(variants, columns, strict=True)]
    paired = set.intersection(*(set(v) for v in valid))
    rows = [column(v, entries, results, paired)
            for v, entries, results in zip(variants, columns, valid, strict=True)]
    mark_frontier(rows)
    return {"paired": len(paired), "rows": rows, "positions": positions(columns, valid, open_launch)}


def benchmark_state(pool, scored_count):
    """Report the logical benchmark without changing the underlying pool's stop record."""
    if (pool.state == "stopped" and scored_count == len(pool.order)
            and any(e.action == "retry" for e in pool.history)):
        return "complete"
    return pool.state


def compare(ledger, pool, games, workers):
    # Order is seed-major. Pair on position within this launch, never on completion
    # order, queue name, worker or any identifier derived from the seed.
    width = len(pool.variants)
    shown = scored_attempts(pool, games, workers)
    columns = []
    for i in range(width):
        names = pool.order[i::width]
        entries = [games.get(shown[name]) for name in names]
        columns.append(entries)
    assigned = [game for entries in columns for game in entries if game]
    costs = []
    for name in pool.workers:
        worker = workers.get(name)
        if worker:
            if worker.settled_usd is not None:
                costs.append(worker.settled_usd)
    summary = summarize(ledger, pool.variants, columns, pool.state in ("binding", "running"))
    return {
        "created_at": pool.history[0].at.isoformat(), "queue": pool.queue,
        "state": benchmark_state(pool, sum(r["valid"] for r in summary["rows"])),
        "finished": sum(g.ended and played(g) for g in assigned),
        "playing": sum(g.state == "playing" for g in assigned),
        "awaiting_import": sum(g.ended and g.import_pending for g in assigned),
        "stake": pool.stake,
        "infrastructure_usd": round(sum(costs), 6) if len(costs) == len(pool.workers) else None,
        **summary,
    }


def revision_line(commit, games):
    """One declared commit of a revised column: its scored games and the model spend measured
    on them, with held charges apart. If any of them has no spend record, the commit's spend
    is unknown, never zero and never the run's whole bill. A commit with no scored games
    measured nothing."""
    spend = [score_spend(game) for game in games if game.model_run]
    return {"revision": commit[:9], "games": len(games),
            "model_usd": round(sum(s.measured_usd for s in spend), 6) if all(spend) else None,
            "held_usd": round(sum(s.exposure_usd for s in spend if s), 6)}


def combined(ledger, selection):
    sources, variants, columns, revisions = selection
    anchor = max(sources, key=lambda view: view.history[0].at)
    scores = summarize(ledger, variants, columns, False)
    # The controller alone may mark a verified, unresolved gap on a revised launch.
    # Every selected attempt must still score, including every game on the old revision.
    offset = len(columns) - len(sources)
    for i, (entries, row) in enumerate(zip(columns, scores["rows"], strict=True)):
        revision = revisions.get(sources[i - offset].key) if i >= offset else None
        require(row["valid"] == (sum(g is not None for g in entries) if revision else len(entries)))
        if revision:
            scored_on = {commit: [] for commit in revision.commits}
            for game, position in zip(entries, scores["positions"], strict=True):
                if game:
                    commit = game.harness.commit
                    if commit not in scored_on:
                        raise ValueError("SCORE_COMPARISON_UNDECLARED_COMMIT")
                    scored_on[commit].append(game)
                    position["games"][i]["harness_revision"] = commit[:9]
            row["harness_revisions"] = [revision_line(c, g) for c, g in scored_on.items()]
    finished = sum(row["valid"] for row in scores["rows"])
    for row in scores["rows"]:
        row["agent"] = anchor.variants[0].agent
    card = {
        "combined": True, "created_at": anchor.history[0].at.isoformat(),
        "queue": anchor.queue, "stake": anchor.stake,
        "state": "complete" if scores["paired"] == len(anchor.order) else "stopped",
        "finished": finished, "playing": 0, "awaiting_import": 0,
        "infrastructure_usd": None, "protocol": protocol(selection), **scores,
    }
    # A combined card occupies the newest source's place in both Scores and the charts.
    return {source.key: card if source is anchor else None for source in sources}


# A launch's bindings never change: keep each panel key this process verified.
PANELS = {}


def panel_key(settings, ledger_root, view, *, publishing=False):
    """A digest of the launch's stake and, position by position, the seed and deck and stake
    bound to it, or None unless every game at every position has a private record that
    names it and agrees with the others there. The root is checked on every call; a launch's
    records are read once per process under each verified root. Publication requires
    fresh bindings with a known deck and stake for every position."""
    try:
        root = marked_root(settings, ledger_root)
    except ValueError:
        return None
    width = len(view.variants)
    if not width or len(view.order) % width:
        return None
    memo = (str(root), str(ledger_root), view.history[0].at, view.stake, width, tuple(view.order))
    if not publishing and memo in PANELS:
        return PANELS[memo]
    panel = []
    try:
        for start in range(0, len(view.order), width):
            bindings = set()
            for name in view.order[start:start + width]:
                bound = seeded_run(root, name)
                if not bound or bound.run_id != name:
                    return None
                pair = bound.configuration
                if publishing and (not pair or pair.stake != view.stake):
                    return None
                bindings.add((bound_seed(root, bound.seed_ref), pair and (pair.deck, pair.stake)))
            if len(bindings) != 1:
                return None
            panel.append(bindings.pop())
    except (OSError, ValueError):
        return None
    key = hashlib.sha256(json.dumps([view.stake, panel]).encode()).hexdigest()
    PANELS[memo] = key
    return key


def panel_identity(view, attempts):
    """Bind a match to this launch, column layout and the exact attempts now displayed.
    Only ledger identities go into this fingerprint, never seeds or the panel digest."""
    identity = [view.history[0].at.isoformat(), view.stake, len(view.variants), view.order, attempts]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def displayed(view, games, workers):
    chosen = scored_attempts(view, games, workers)
    return [chosen[name] for name in view.order]


def matched_panel(settings, root, view, attempts, *, publishing=False):
    key = panel_key(settings, root, view, publishing=publishing)
    if key is not None and attempts != view.order:
        actual = view.model_copy(update={"order": attempts})
        if panel_key(settings, root, actual, publishing=publishing) != key:
            return None
    return key


class ScoreGroups(BaseModel):
    model_config = ConfigDict(extra="forbid")
    matches: list[list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]]

    @classmethod
    def read(cls, root):
        try:
            data = read_private(root / "score-groups.json", "SCORE_GROUPS_UNREADABLE")
            matches = cls.model_validate_json(data).matches
            keys = {member: i for i, group in enumerate(matches) for member in group}
            if len(keys) == sum(map(len, matches)):
                return keys
        except (OSError, ValueError):
            pass
        return {}


def publish_score_groups(ledger, settings):
    """With the ledger locked, attest equal ordered inputs independently of scoring.
    Check replacements too. A receipt never adds a result or inhibits another retry."""
    marked_root(settings, ledger.root)
    _, games, workers, history = snapshot(ledger)
    groups = {}
    for view, hidden in history:
        if hidden or not view.variants or view.state not in ("stopped", "complete"):
            continue
        attempts = displayed(view, games, workers)
        key = matched_panel(settings, ledger.root, view, attempts, publishing=True)
        if key is not None:
            groups.setdefault(key, []).append(panel_identity(view, attempts))
    proof = ScoreGroups(matches=[members for members in groups.values() if len(members) > 1])
    durable_json(ledger.root / "score-groups.json", proof.model_dump(), private=True)
    return len(proof.matches)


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


def snapshot(ledger):
    archive = ScoreArchive.read(ledger.root)
    records = ledger.read()
    games = {g.game_id: g for g in records.games}
    workers = {w.run_id: w for w in records.runs}
    history = reports(ledger, games, workers, archive.pools)
    return archive, games, workers, history


def prepare_comparison(ledger, settings, selection_path, *, historical=False):
    """Check the entire comparison, including native scoring, before publishing anything."""
    data = read_private(selection_path, "SCORE_SELECTION_NOT_PRIVATE")
    archive, games, workers, history = snapshot(ledger)
    selection = Selection.model_validate_json(data)
    match = selected(ledger, settings, history, games, workers, archive, selection)
    combined(ledger, match)
    return Published.attest(match, games, selection.study, historical=historical)


def publish_comparison(ledger, settings, selection_path, wait_seconds=RECONCILE_LOCK_WAIT_SECONDS,
                       *, historical=False):
    """Publish under the ledger lock, from the snapshot through the receipt write, so no redo
    can be admitted in between. Nothing is written until every check passes, and the write
    replaces the receipt whole, so a refusal leaves the published one as it was."""
    with ledger.lock(wait_seconds):
        proof = prepare_comparison(ledger, settings, selection_path, historical=historical)
        durable_json(ledger.root / "score-comparison.json", proof.model_dump(), private=True)
    return proof


def benchmark_scores(data_dir, settings_path=None):
    ledger = Ledger(data_dir / "cloud")
    archive, games, workers, history = snapshot(ledger)
    shown = [p for p, hidden in history if p.variants and not hidden]
    settings = read_cloud_settings(settings_path)
    try:
        cards = combined(ledger, published(ledger, history, games, archive))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        # Never substitute an unverified comparison for the original launch scores.
        cards = {}
    shown = [p for p in shown if p.key not in cards or cards[p.key] is not None]
    launches = [cards.get(p.key) or compare(ledger, p, games, workers) for p in shown]
    # The published columns already match their anchor. Joining that anchor to any
    # other launch still needs an independent check of the ordered inputs.
    try:
        if settings:
            marked_root(settings, ledger.root)
    except (ValueError, OSError):
        settings = None
    matches = {} if settings else ScoreGroups.read(ledger.root)
    keys = []
    for view in shown:
        attempts = displayed(view, games, workers)
        key = settings and matched_panel(settings, ledger.root, view, attempts)
        if matches and view.state in ("complete", "stopped"):
            key = matches.get(panel_identity(view, attempts))
        keys.append(object() if key is None and view.key in cards else key)
    group(launches, keys)
    return launches

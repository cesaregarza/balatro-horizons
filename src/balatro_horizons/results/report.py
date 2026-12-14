"""What a plan's seeded runs show: each run matched to its slot, then counted per condition.

A run belongs to a slot (condition × label × replicate) when its bound seed maps to the
label, and its requested model, deck and stake, harness commit and frozen config digest all
equal the condition's. A run that started before the plan, has no readable facts or no
recorded digest, or matches no condition or more than one, is unplanned: listed with why,
and counted nowhere.

In a v2 plan, each input has its own deck, taken from the verified private list: a run
matches a condition only when its recorded deck, if any, is its input's and its digest is
the condition's digest for that deck. Only primaries are planned. A run on a reserve's
seed is unplanned until a substitution makes the reserve an input in its own right; it
never stands in for its primary. The counts are also given per deck, and the headline
names the result for what it is: this screened, deck-weighted panel's.

A condition and label's attempts fill its replicates in the order they started, and each
replicate closes at its first valid game, as a batch's slots do. Attempts after every
replicate closed are surplus: listed with a count, counted nowhere but in the measured
attempt subtotal.

A plan that declares a study policy counts differently, so that no later attempt can rescue
a slot. A run's slot comes from what was written at its launch, never from its facts: its
label from its private record and bound seed, its condition from the ledger's requested
model, harness commit and config path and the private record's deck and stake. A run the
ledger alone shows is out of the plan is unplanned; one that can't be placed, for a missing
private record, an unreadable seed or more than one condition, protects every first-replicate
slot it could have closed and that hadn't closed before it: that slot is unresolved, never
covered, and arrival order never decides which slot the run was. A slot closes at its first
attempt that played, or may have, and always at either Soul stop: only a start never sent, or
an attempt judged unplayed with a known outcome that isn't a stop, leaves it open. The
closing attempt is the slot's: covered when it ended in a valid result and its facts are
readable, carry the condition's config digest for the deck and the policy's coverage marker;
uncovered when it ended in a valid result otherwise; stopped after a Soul stop, never
refilled; and incomplete after any other ending, an unknown one included. A covered game's
win or loss is the only observed result. The headline is the fixed panel's win-count range: from the covered wins, every
other slot a loss, to the covered wins plus every slot not covered. The covered games' own
rate is secondary, and only covered slots pair. Nothing binds an attempt to a replicate,
so under a policy only the first replicate is filled: a later attempt is surplus, and makes
the label's later replicates unresolved, never scored or paired. Without a policy, nothing
here changes.

Every value here comes from the ledger, each run's private record and bound seed, read
through cloud/seeded.py, and its facts file, except each condition's reasoning effort, read
from its config at its harness commit (see compare.py). No store is opened.
"""

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from balatro_horizons.cloud.harness import Checkout
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.model_run import DEFAULT_CONFIG
from balatro_horizons.cloud.run_facts import DIFFERENT, UNKNOWN, RunFacts, load_facts, trusted
from balatro_horizons.cloud.seeded import bound_seed, private_root, seeded_run
from balatro_horizons.evaluation.batches import VALID, cluster_diagnostic, cluster_interval
from balatro_horizons.evaluation.intervals import wilson
from balatro_horizons.harness.soul import CHECK, SOUL_CHECK_UNREADABLE, SOUL_OFFERED
from balatro_horizons.harness.soul import OUTCOMES as SOUL_OUTCOMES

from .categories import SLOT_STATES, SOUL_CATEGORIES, Category, category
from .compare import comparison, interval, number, progress, reasoning_effort, resolved
from .plan import plan_path, primaries, verified_files
from .render import write_report
from .view import COST_STATUSES, publish, utc_second

SCHEMA = "public-results-v1"
# The report's own condition fields the study view's headline copies.
HEADLINE_KEYS = ("name", "planned", "attempts", "covered", "wins", "slots", "win_count_range",
                 "covered_games_win_rate", "cost_per_valid_game_usd",
                 "measured_attempt_cost_usd", "surplus_attempts", "categories", "ante_reached")
STOPS = frozenset(SOUL_OUTCOMES.values())


def differs(requested, served):
    """Whether what the facts say was served differs from the requested model, by the rule
    the facts were written under. Unknown and mixed trusted forms don't; no response does
    only for a run that requested a model."""
    if served in (UNKNOWN, "mixed"):
        return False
    if served == "none":
        return requested is not None
    return trusted(requested, served) == DIFFERENT


def cost_status(worker, game):
    """`measured` only for a game whose worker settled and that requested no model, or whose
    spend record is final with no exposure and no open reservation; zero model spend is only
    a game's that requested no model. Else the first of unsettled, a model game's missing
    spend record, and a partial one, whose measured spend is a floor."""
    spend = game.model_spend
    if worker.settled_usd is None:
        return "unsettled"
    if game.model_run is None:
        return "measured"
    if spend is None:
        return "model_spend_missing"
    if not spend.final or spend.exposure_usd > 0 or spend.open_usd > 0:
        return "model_spend_partial"
    return "measured"


def costs(attempts):
    """The measured costs of `attempts`, each status's count and the measured share."""
    counted = Counter(item.cost_status for item in attempts)
    return ([item.cost for item in attempts if item.cost_status == "measured"],
            {status: counted[status] for status in COST_STATUSES},
            number(counted["measured"] / len(attempts)) if attempts else None)


def spend(attempts):
    """The study view's spend of `attempts`, surplus included: what each measured attempt
    cost, split into infrastructure and model spend, and model spend per committed action
    over the measured attempts that recorded their actions. Unmeasured ones are counted,
    never priced."""
    measured = [item for item in attempts if item.cost_status == "measured"]
    paid = [item.cost for item in measured]
    model = [item.game.model_spend.measured_usd if item.game.model_spend else 0.0
             for item in measured]
    summaries = [item.game.seeded_summary for item in measured]
    acted = [(spent, summary.actions) for spent, summary in zip(model, summaries, strict=True)
             if summary is not None and summary.actions]
    actions = sum(count for _, count in acted)

    def stat(function, values=paid):
        return number(function(values)) if paid else None

    return {"attempts": len(attempts), "priced": len(measured), "total_usd": stat(sum),
            "mean_usd": stat(statistics.fmean), "median_usd": stat(statistics.median),
            "min_usd": stat(min), "max_usd": stat(max), "stdev_usd": stat(statistics.pstdev),
            "model_usd": stat(sum, model),
            "infrastructure_usd": stat(sum, [item.settled_usd for item in measured]),
            "actions": actions,
            "model_usd_per_action": number(sum(spent for spent, _ in acted) / actions)
            if actions else None}


def checked(facts, policy):
    """Whether the run's facts carry the coverage marker for `policy`."""
    marker = facts.soul_check
    return marker is not None and (marker.check, marker.policy) == (CHECK, policy)


def evidence(attempt, policy):
    """Why a closed slot isn't covered, the first that holds: its facts missing or of another
    config, a stop's receipt durable or not, no marker, or a marked game with no valid
    result, such as one that failed mid-play after a clean Soul check."""
    if attempt.facts_state is not None:
        return attempt.facts_state
    if attempt.outcome not in STOPS:
        return "no_marker" if not checked(attempt.facts, policy) else "no_valid_result"
    return "durable" if attempt.facts.reason in (SOUL_OFFERED, SOUL_CHECK_UNREADABLE) else (
        "receipt_unwritten")


def passed_over(run, outcome):
    """Whether a run that didn't stop leaves its slot open, on durable evidence only: its start
    was never sent, or it was judged unplayed and its outcome is known. An unknown outcome
    could be a stop, which reaches the ledger only at homecoming."""
    return not run.start_sent or run.attempt == "unplayed" and outcome is not None


def infrastructure(worker, game):
    """Split a reused worker’s bill evenly in whole micro-dollars, in claim order.

    Pool totals always use the original worker settlement, including workers with no game.
    """
    if worker.settled_usd is None or not worker.pool_id or len(worker.games) <= 1:
        return worker.settled_usd
    share, extra = divmod(round(worker.settled_usd * 1_000_000), len(worker.games))
    return (share + int(worker.games.index(game.game_id) < extra)) / 1_000_000


def priced(worker, game):
    """The game's own model spend and share of the settled worker bill."""
    status = cost_status(worker, game)
    if status != "measured":
        return status, None
    spend = game.model_spend
    return status, infrastructure(worker, game) + (spend.measured_usd if spend is not None else 0.0)


class Unplaced:
    """Under a policy, a run that can't be placed: why, and the (condition, label) pairs whose
    first replicate it could have closed."""

    evidence = "unassignable"

    def __init__(self, worker, game, reason, candidates):
        self.run_id, self.started, self.reason = game.game_id, worker.created_at, reason
        self.candidates = candidates
        self.cost_status, self.cost = priced(worker, game)


class Unbound:
    """Under a policy, a later attempt at a label whose first replicate it can't be shown to
    belong to: it makes every later replicate unresolved, and is surplus."""

    evidence = "unbound_replicate"

    def __init__(self, attempt):
        self.run_id, self.reason = attempt.run_id, attempt.reason
        self.cost, self.cost_status = attempt.cost, attempt.cost_status


class Attempt:
    """One matched run, as the report counts it. Under a study `policy`, it is valid only
    when covered, and `closes` says whether it holds its slot. `found` says the facts were
    read, and `expected` is the config digest they must carry to cover it."""

    def __init__(self, worker, game, facts, condition, label, run=None, policy=None,
                 expected=None, found=True):
        self.run_id = game.game_id
        self.started = (game.start_sent_at if worker.pool_id else None) or worker.created_at
        self.condition, self.label = condition, label
        summary = game.seeded_summary
        self.outcome = summary.outcome if summary is not None else None
        self.ante = summary.ante if summary is not None else None
        self.rounds = summary.rounds if summary is not None else None
        self.closes = run is not None and (self.outcome in STOPS
                                           or not passed_over(run, self.outcome))
        self.facts_state = "facts_missing" if not found else (
            "facts_mismatch" if policy is not None and facts.config_digest != expected else None)
        self.covered = policy is not None and self.facts_state is None and checked(facts, policy)
        self.valid = self.outcome in VALID and (policy is None or self.covered and self.closes)
        self.win = self.outcome == "WIN"
        self.category = category(self.outcome, facts.reason)
        self.facts = facts
        self.game = game
        self.settled_usd = infrastructure(worker, game)
        self.cost_status, self.cost = priced(worker, game)
        self.reason = facts.reason
        self.evidence = evidence(self, policy) if policy is not None else None


class Report:
    def __init__(self, data_dir, settings, plan):
        self.plan = plan
        self.checkout = Checkout()
        self.ledger = Ledger(Path(data_dir) / "cloud")
        self.root = private_root(settings, self.ledger.root)
        mapping, self.salt = verified_files(settings, data_dir, plan)
        self.labels = {entry["seed"]: entry["label"] for entry in mapping}
        # A v2 plan's decks and roles, from the verified private list; empty in v1.
        self.decks = {entry["label"]: entry["deck"] for entry in mapping if "deck" in entry}
        self.roles = {entry["label"]: entry["role"] for entry in mapping if "role" in entry}
        self.planned_labels = primaries(plan)
        self.policy = plan.get("study_policy")
        self.created = datetime.fromisoformat(plan["created_at"])
        # Everything private the outputs must never hold.
        self.secrets = set(self.labels) | {self.salt.hex()}
        self.unplanned, self.unreadable, self.unplaced = [], [], []
        self.slots, self.surplus = {}, defaultdict(list)
        # Under a policy, each first-replicate slot an unplaced run protects, and that run;
        # and each (condition, label)'s first attempt after its first replicate closed.
        self.affected, self.later = {}, {}
        self.match_runs()

    def facts(self, run_id):
        """The run's facts, a blank set when they are missing or unreadable, and whether they
        were read with a config digest."""
        try:
            found = load_facts(self.ledger.root, run_id)
        except (OSError, ValueError):
            self.unreadable.append(run_id)
            found = None
        return found or RunFacts(run_id=run_id), (
            found is not None and found.config_digest != UNKNOWN)

    def expected(self, condition, label):
        """The deck and config digest a run of `condition` on `label` must have: the input's
        own deck and that deck's digest for a per-input condition, else the condition's."""
        if "config_digests" not in condition:
            return condition["deck"], condition["config_digest"]
        deck = self.decks[label]
        return deck, condition["config_digests"].get(deck)

    def conditions_of(self, game, run, facts, label):
        requested = game.model_run.model if game.model_run is not None else None
        commit = game.harness.commit if game.harness is not None else None
        pair = (run.configuration.deck, run.configuration.stake) if (
            run.configuration is not None) else None
        found = []
        for condition in self.plan["conditions"]:
            deck, config_digest = self.expected(condition, label)
            if (condition["model"] == requested and condition["harness_commit"] == commit
                    and config_digest == facts.config_digest
                    # Without a recorded pair the config digest, which holds it, decides.
                    and pair in (None, (deck, condition["stake"]))):
                found.append(condition)
        return found

    def match(self, worker, game):
        """The game's condition and label, or why it is unplanned."""
        run = seeded_run(self.root, game.game_id)
        if run is None:
            return "private_record_missing"
        try:
            seed = bound_seed(self.root, run.seed_ref)
        except ValueError:
            return "seed_unavailable"
        self.secrets |= {seed, run.seed_ref}
        if worker.created_at < self.created:
            return "started_before_plan"
        if seed not in self.labels:
            return "seed_not_in_plan"
        label = self.labels[seed]
        if self.roles.get(label) == "reserve":
            return "reserve_not_substituted"
        facts, _ = self.facts(game.game_id)
        if facts.config_digest == UNKNOWN:
            return "facts_missing"
        matched = self.conditions_of(game, run, facts, label)
        if len(matched) != 1:
            return "condition_ambiguous" if matched else "condition_not_in_plan"
        return Attempt(worker, game, facts, matched[0]["name"], label, run, self.policy)

    def launched_as(self, game):
        """The conditions the ledger's launch facts fit: requested model, harness commit and
        config path, an unset path being the default the launch leaves unrecorded."""
        requested = game.model_run.model if game.model_run is not None else None
        commit = game.harness.commit if game.harness is not None else None
        config = game.config or DEFAULT_CONFIG
        return [condition for condition in self.plan["conditions"]
                if (condition["model"], condition["harness_commit"], condition["config"])
                == (requested, commit, config)]

    def candidates(self, launched, run, label):
        """The (condition, label) pairs of `launched` a run fits, on its own label or, unknown,
        on every primary, by its recorded pair. A run without a pair fits on deck and stake."""
        pair = (run.configuration.deck, run.configuration.stake) if (
            run is not None and run.configuration is not None) else None
        return [(condition["name"], each) for condition in launched
                for each in (self.planned_labels if label is None else [label])
                if pair in (None, (self.expected(condition, each)[0], condition["stake"]))]

    def place(self, worker, game):
        """Under a policy, the game's attempt from its launch facts; an Unplaced when it
        can't be placed; or why the ledger and its record show it is out of the plan. What
        the ledger proves is asked first, so a lost record never protects a slot it couldn't
        have had."""
        if worker.created_at < self.created:
            return "started_before_plan"
        launched = self.launched_as(game)
        if not launched:
            return "condition_not_in_plan"
        try:
            run = seeded_run(self.root, game.game_id)
        except (OSError, ValueError):
            # A record that can't be read or validated hides its seed as a lost one does.
            # pydantic's ValidationError is a ValueError; its detail is never reported.
            return Unplaced(worker, game, "private_record_unreadable",
                            self.candidates(launched, None, None))
        if run is None:
            return Unplaced(worker, game, "private_record_missing",
                            self.candidates(launched, None, None))
        self.secrets.add(run.seed_ref)
        try:
            seed = bound_seed(self.root, run.seed_ref)
        except ValueError:
            return Unplaced(worker, game, "seed_unavailable",
                            self.candidates(launched, run, None))
        self.secrets.add(seed)
        if seed not in self.labels:
            return "seed_not_in_plan"
        label = self.labels[seed]
        if self.roles.get(label) == "reserve":
            return "reserve_not_substituted"
        fits = self.candidates(launched, run, label)
        if len(fits) != 1:
            return Unplaced(worker, game, "condition_ambiguous", fits) if fits else (
                "condition_not_in_plan")
        condition = next(item for item in launched if item["name"] == fits[0][0])
        facts, found = self.facts(game.game_id)
        return Attempt(worker, game, facts, condition["name"], label, run, self.policy,
                       self.expected(condition, label)[1], found)

    def protected(self):
        """Each first-replicate slot an unplaced run could have closed: open, or closed by an
        attempt that started after it. The earliest such run is the slot's."""
        affected = {}
        for unplaced in sorted(self.unplaced, key=lambda item: (item.started, item.run_id)):
            for name, label in unplaced.candidates:
                key = (name, label, 1)
                closer = next((item for item in self.slots.get(key, []) if item.closes), None)
                if key not in affected and (closer is None or (closer.started, closer.run_id)
                                            > (unplaced.started, unplaced.run_id)):
                    affected[key] = unplaced
        return affected

    def match_runs(self):
        attempts = defaultdict(list)
        records = self.ledger.read()
        workers = {item.run_id: item for item in records.runs}
        for game in records.games:
            worker = workers.get(game.worker_id)
            if worker is None or game.kind != "play" or game.classification != "seeded":
                continue
            found = (self.match(worker, game) if self.policy is None
                     else self.place(worker, game))
            if isinstance(found, str):
                self.unplanned.append({"run_id": game.game_id, "reason": found})
            elif isinstance(found, Unplaced):
                self.unplaced.append(found)
            else:
                attempts[found.condition, found.label].append(found)
        # Under a policy nothing binds an attempt to a replicate, and a relaunch of the first
        # looks like the second, so only the first is ever filled.
        replicates = self.plan["replicates"] if self.policy is None else 1
        for key, found in attempts.items():
            replicate = 1
            for attempt in sorted(found, key=lambda item: (item.started, item.run_id)):
                if replicate > replicates:
                    self.surplus[key[0]].append(attempt)
                    self.later.setdefault(key, attempt)
                    continue
                self.slots.setdefault((*key, replicate), []).append(attempt)
                if attempt.closes if self.policy is not None else attempt.valid:
                    replicate += 1
        if self.policy is not None:
            self.affected = self.protected()

    def chosen(self, name):
        """Each slot's first valid game, by (label, replicate); never a slot an unplaced run
        protects."""
        return {(label, replicate): next(item for item in found if item.valid)
                for (condition, label, replicate), found in self.slots.items()
                if condition == name and any(item.valid for item in found)
                and (condition, label, replicate) not in self.affected}

    def slot(self, name, label, replicate):
        """Under a policy, the slot's state and the attempt that gives it, or None while
        open."""
        if (name, label, replicate) in self.affected:
            return "unresolved", self.affected[name, label, replicate]
        if replicate > 1:
            later = self.later.get((name, label))
            return ("unresolved", Unbound(later)) if later is not None else ("open", None)
        found = self.slots.get((name, label, replicate), [])
        closer = next((item for item in found if item.closes), None)
        if closer is None:
            return "open", None
        if closer.valid:
            return "covered", closer
        if closer.outcome in VALID:
            return "uncovered", closer
        return ("stopped" if closer.outcome in STOPS else "incomplete"), closer

    def planned_slots(self, labels=None):
        """Every planned (label, replicate), of `labels` or of every primary."""
        return [(label, replicate) for label in (self.planned_labels if labels is None else labels)
                for replicate in range(1, self.plan["replicates"] + 1)]

    def states(self, name, keys):
        """How many of the condition's slots `keys` are in each state."""
        counted = Counter(self.slot(name, *key)[0] for key in keys)
        return {state: counted[state] for state in SLOT_STATES}

    def unresolved(self, name):
        """Each slot neither covered nor open: the attempt that makes it so, why, its
        evidence, and what it cost."""
        rows = []
        for label, replicate in self.planned_slots():
            state, item = self.slot(name, label, replicate)
            if state not in ("covered", "open"):
                rows.append({"label": label, "replicate": replicate, "state": state,
                             "run_id": item.run_id, "reason": item.reason,
                             "evidence": item.evidence, "cost_usd": number(item.cost),
                             "cost_status": item.cost_status})
        return rows

    def under_policy(self, found, name):
        """A condition's counts under a policy. What would read as the panel's pass rate is
        replaced: the headline is the win-count range over every planned slot, and the rate
        over covered games keeps a name of its own."""
        covered, wins, planned = found.pop("valid"), found["wins"], found["planned"]
        rate, bounds = found.pop("win_rate"), found.pop("wilson_95")
        del found["missing_outcome_bounds"]
        high = wins + planned - covered
        return {**found, "covered": covered,
                "slots": self.states(name, self.planned_slots()),
                "win_count_range": {
                    "low": wins, "high": high, "planned": planned,
                    "rates": [number(wins / planned), number(high / planned)] if planned
                    else [None, None]},
                "covered_games_win_rate": rate, "covered_games_wilson_95": bounds,
                "unresolved_slots": self.unresolved(name)}

    def shown_categories(self):
        """Every category, with both Soul stops only when a matched run has either: a zero
        beside the other is then a count. It is the whole report's, so every condition, and
        the page's table, has the same columns."""
        stopped = any(item.category in SOUL_CATEGORIES
                      for found in self.slots.values() for item in found)
        return [member for member in Category if stopped or member not in SOUL_CATEGORIES]

    def condition(self, condition):
        name = condition["name"]
        attempts = [item for (owner, _, _), found in self.slots.items() if owner == name
                    for item in found]
        chosen = self.chosen(name)
        planned = len(self.planned_labels) * self.plan["replicates"]
        valid, wins = len(chosen), sum(item.win for item in chosen.values())
        clusters = defaultdict(list)
        for (label, _), item in sorted(chosen.items()):
            clusters[label].append(int(item.win))
        priced, valid_status, valid_coverage = costs(list(chosen.values()))
        every = attempts + self.surplus[name]
        spent, attempt_status, attempt_coverage = costs(every)
        lower, upper = wilson(wins, valid)
        counted = Counter(item.category for item in attempts)
        found = {
            "name": name,
            "planned": planned,
            "attempts": len(attempts),
            "valid": valid,
            "wins": wins,
            "win_rate": number(wins / valid) if valid else None,
            "wilson_95": [number(lower), number(upper)],
            "seed_bootstrap_95": interval(cluster_interval(clusters)),
            "seed_bootstrap_diagnostic": cluster_diagnostic(clusters),
            "coverage": number(valid / planned) if planned else None,
            "missing_outcome_bounds": [number(wins / planned),
                                       number((wins + planned - valid) / planned)],
            "categories": {member.value: counted[member] for member in self.shown_categories()},
            "ante_reached": {str(ante): count for ante, count in sorted(
                Counter(item.ante for item in chosen.values() if item.ante is not None).items())},
            "cost_per_valid_game_usd": {
                "mean": number(statistics.fmean(priced)) if priced else None,
                "median": number(statistics.median(priced)) if priced else None,
                "max": number(max(priced)) if priced else None,
                "games": len(priced)},
            "valid_game_cost_status": valid_status,
            "valid_game_cost_coverage": valid_coverage,
            "measured_attempt_cost_usd": number(sum(spent)) if spent else None,
            "attempt_cost_status": attempt_status,
            "attempt_cost_coverage": attempt_coverage,
            "surplus_attempts": len(self.surplus[name]),
            "secondary": {
                "rounds_reached": {str(rounds): count for rounds, count in sorted(Counter(
                    item.rounds for item in chosen.values() if item.rounds is not None).items())},
                "rounds_left_out": sum(item.rounds is None for item in chosen.values()),
                "ante_left_out": sum(item.ante is None for item in chosen.values()),
            },
        }
        if self.policy is not None:
            found = self.under_policy(found, name)
        if self.decks:
            found["decks"] = self.per_deck(attempts, chosen, name)
        return found

    def per_deck(self, attempts, chosen, name):
        """A v2 condition's planned slots, attempts, valid games and wins on each deck; under
        a policy, covered games and every slot state."""
        rows = {}
        for deck in sorted(set(self.decks.values())):
            labels = {label for label in self.planned_labels if self.decks[label] == deck}
            games = [item for key, item in chosen.items() if key[0] in labels]
            rows[deck] = {"planned": len(labels) * self.plan["replicates"],
                          "attempts": sum(item.label in labels for item in attempts),
                          "valid": len(games), "wins": sum(item.win for item in games)}
            if self.policy is not None:
                rows[deck]["covered"] = rows[deck].pop("valid")
                rows[deck] |= self.states(name, self.planned_slots(sorted(labels)))
        return rows

    def counted(self, name):
        """Every attempt matched to the condition, its surplus included."""
        return [item for (owner, _, _), found in self.slots.items() if owner == name
                for item in found] + self.surplus[name]

    def settings(self, condition):
        found = resolved(condition, self.counted(condition["name"]),
                         reasoning_effort(condition, self.checkout))
        if "config_digests" in condition:
            # A per-input condition's deck is each input's: the axis is the ID-to-deck map.
            found["deck"] = dict(self.decks)
        return found

    def paired(self, left, right, kind):
        """The seed-paired win difference, and for a pair the report compares, the secondary
        progress measures."""
        a, b = self.chosen(left), self.chosen(right)
        pairs = sorted(set(a) & set(b))
        planned = len(self.planned_labels) * self.plan["replicates"]
        differences = defaultdict(list)
        for key in pairs:
            differences[key[0]].append(int(a[key].win) - int(b[key].win))
        # Under a policy only covered slots pair; each side's others are counted by state.
        unpaired = {} if self.policy is None else {"unpaired": {
            side: self.states(name, [key for key in self.planned_slots() if key not in pairs])
            for side, name in (("left", left), ("right", right))}}
        return unpaired | {
            "left": left, "right": right, "matched_pairs": len(pairs),
            "left_only_wins": sum(a[key].win and not b[key].win for key in pairs),
            "right_only_wins": sum(b[key].win and not a[key].win for key in pairs),
            "difference": number(sum(sum(values) for values in differences.values())
                                 / len(pairs)) if pairs else None,
            "seed_bootstrap_95": interval(cluster_interval(differences)),
            "seed_bootstrap_diagnostic": cluster_diagnostic(differences),
            "comparison": kind,
            "secondary": None if kind["kind"] == "not_compared" else {
                "rounds_reached": progress(a, b, planned, "rounds"),
                "ante_reached": progress(a, b, planned, "ante")},
        }

    def pinning(self, condition):
        attempts = self.counted(condition["name"])
        requested = condition["model"]
        served = Counter(item.facts.served_model for item in attempts)
        protocols = Counter(item.facts.protocol_version for item in attempts)
        records = [item.game for item in attempts]
        return {
            "condition": condition["name"],
            "requested_model": requested,
            "served_models": dict(sorted(served.items())),
            "served_model_differs": any(differs(requested, model) for model in served),
            "harness_commits": sorted({r.harness.commit for r in records if r.harness}),
            "native_fingerprints": sorted({r.harness.native_fingerprint for r in records
                                           if r.harness}),
            "certificate_generations": sorted({r.certificate_used.generation for r in records
                                               if r.certificate_used}),
            "protocol_versions": dict(sorted(protocols.items())),
        }

    def results(self):
        conditions = self.plan["conditions"]
        names = [condition["name"] for condition in conditions]
        settings = {condition["name"]: self.settings(condition) for condition in conditions}
        found = {
            "schema": SCHEMA,
            "plan": {key: self.plan[key] for key in (
                "plan_id", "created_at", "commitment", "labels", "replicates", "conditions")},
            "conditions": [self.condition(condition) for condition in conditions],
            "paired_differences": [
                self.paired(left, right, comparison(settings[left], settings[right]))
                for index, left in enumerate(names) for right in names[index + 1:]],
            "pinning": [self.pinning(condition) for condition in conditions],
            "unplanned_runs": sorted(self.unplanned, key=lambda item: item["run_id"]),
            "unreadable_facts": sorted(self.unreadable),
        }
        if self.policy is not None:
            found["plan"]["study_policy"] = self.policy
            found["unassignable_attempts"] = sorted(
                ({"run_id": item.run_id, "reason": item.reason} for item in self.unplaced),
                key=lambda item: item["run_id"])
        if self.decks:
            found["plan"]["inputs"] = self.plan["inputs"]
            found["panel"] = self.panel()
        return found

    def panel(self):
        """A v2 panel's screened deck mix and the headline its results carry."""
        mix = {deck: {role: sum(self.decks[label] == deck for label, found in self.roles.items()
                                if found == role) for role in ("primary", "reserve")}
               for deck in sorted(set(self.decks.values()))}
        stakes = ", ".join(sorted({str(item["stake"]).title()
                                   for item in self.plan["conditions"]}))
        return {"screened_mix": mix,
                "headline": f"A result for this screened, deck-weighted panel, not random "
                            f"{stakes}."}

    def outcomes(self):
        """Each slot's outcome code: its first valid game's category, else its last
        attempt's, else `missing`."""
        rows = []
        for condition in self.plan["conditions"]:
            chosen = self.chosen(condition["name"])
            for label in self.planned_labels:
                for replicate in range(1, self.plan["replicates"] + 1):
                    found = self.slots.get((condition["name"], label, replicate), [])
                    item = chosen.get((label, replicate)) or (found[-1] if found else None)
                    code = item.category.value if item else "missing"
                    if self.policy is not None:
                        # The closing attempt's, which a valid result not covered turns into
                        # `uncovered`; an open slot's as without a policy.
                        state, closer = self.slot(condition["name"], label, replicate)
                        code = state if state in ("uncovered", "unresolved") else (
                            closer.category.value if closer else code)
                    rows.append({"label": label, "condition": condition["name"],
                                 "replicate": replicate, "outcome": code})
        return rows

    def view(self, now, every):
        """The study view (view.py): a projection of the report's own condition objects and
        slot codes, every planned slot with its attempts, and the crosswalk from each
        attempt's full slot key to its run. Only a study policy has slot states."""
        if self.policy is None:
            raise ValueError("RESULTS_VIEW_NEEDS_STUDY_POLICY")
        codes = {(row["condition"], row["label"], row["replicate"]): row["outcome"]
                 for row in self.outcomes()}
        slots, links = [], []
        for condition in self.plan["conditions"]:
            for label, replicate in self.planned_slots():
                slot, found = self.slot_row(condition["name"], label, replicate,
                                            codes[condition["name"], label, replicate])
                slots.append(slot)
                links += [{"condition": condition["name"], "label": label,
                           "replicate": replicate, "attempt": index + 1, "run_id": item.run_id}
                          for index, item in enumerate(found)]
        projection = {
            "plan_id": self.plan["plan_id"], "commitment": self.plan["commitment"],
            "computed_at": utc_second(now).isoformat(), "every_seconds": every,
            "study_policy": self.policy,
            "models": self.models(),
            "conditions": [self.headline(condition) for condition in self.plan["conditions"]],
            "slots": slots, "unassignable_attempts": len(self.unplaced)}
        return projection, links

    def headline(self, condition):
        """The condition's report object, cut to the fields the view's Headline allows."""
        found = self.condition(condition)
        return {key: found[key] for key in HEADLINE_KEYS} | {
            "win_count_range": {key: found["win_count_range"][key]
                                for key in ("low", "high", "planned")},
            "rounds_reached": found["secondary"]["rounds_reached"],
            "max_episode_cost_usd": condition.get("max_episode_cost_usd"),
            "max_batch_cost_usd": condition.get("max_batch_cost_usd"),
            "spend": spend(self.counted(condition["name"]))}

    def models(self):
        """The plan's conditions grouped by the model the plan names and the reasoning effort
        its config proves, in plan order, each group with the spend of all its attempts."""
        groups = {}
        for condition in self.plan["conditions"]:
            key = condition.get("model"), reasoning_effort(condition, self.checkout)
            groups.setdefault(key, []).append(condition["name"])
        # The config's setting may be any value; the view shows it as text.
        return [{"model": model, "reasoning_effort": None if effort in (None, "") else str(effort),
                 "conditions": names,
                 "spend": spend([item for name in names for item in self.counted(name)])}
                for (model, effort), names in groups.items()]

    def slot_row(self, name, label, replicate, outcome):
        """One slot, its state and code, and its attempts in the order they started, with
        the attempts themselves. Surplus attempts, which came after every replicate closed,
        are listed on the label's last replicate."""
        state, closer = self.slot(name, label, replicate)
        surplus = [item for item in self.surplus[name] if item.label == label]
        found = sorted(self.slots.get((name, label, replicate), []) + (
            surplus if replicate == self.plan["replicates"] else []),
            key=lambda item: (item.started, item.run_id))
        return {"label": label, "deck": self.decks.get(label), "role": self.roles.get(label),
                "condition": name, "replicate": replicate, "state": state, "outcome": outcome,
                "attempts": [{"attempt": index + 1, "category": item.category.value,
                              "ante": item.ante, "rounds": item.rounds,
                              "cost_usd": number(item.cost), "cost_status": item.cost_status,
                              "closed": item is closer, "surplus": item in surplus}
                             for index, item in enumerate(found)]}, found


def report(data_dir, settings, plan_id, output):
    """Write the plan's public results to `output`; return its path."""
    plan = json.loads(plan_path(data_dir, plan_id).read_text())
    found = Report(data_dir, settings, plan)
    return write_report(output, found.results(), found.outcomes(), found.secrets)


def view(data_dir, settings, plan_id, now, every):
    """Publish the plan's study view beside its plan, written every `every` seconds; return
    its path."""
    plan = json.loads(plan_path(data_dir, plan_id).read_text())
    found = Report(data_dir, settings, plan)
    return publish(data_dir, *found.view(now, every), found.secrets)

"""A results plan and the seeded runs a report reads for it: each run's ledger record, its
private binding and its facts, written as the controller writes them. Made-up seeds only."""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta

import yaml
from seeded_support import private_root, settings_of

from balatro_horizons.cloud.harness import HarnessRefused
from balatro_horizons.cloud.ledger import (
    CertificateUsed,
    Harness,
    LaunchPair,
    Ledger,
    ModelRun,
    ModelSpend,
    RunRecord,
    SeededSummary,
)
from balatro_horizons.cloud.model_run import DEFAULT_CONFIG
from balatro_horizons.cloud.run_facts import RunFacts, write_facts
from balatro_horizons.cloud.seeded import bind, save_run, seeded_run
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.results import plan as results_plan
from balatro_horizons.results import report as results_report
from balatro_horizons.results.plan import Condition, make_plan

SEEDS = [f"ZZRESULT{index:02d}" for index in range(4)]
COMMIT = "c0" * 20
PAID = "configs/gpt6-luna-smoke.yaml"
MODEL = load_config(ROOT / PAID).models["luna6"].model
CONDITIONS = [
    Condition(name="guide", agent="luna6", config=PAID, deck="PLASMA", stake="GOLD",
              harness_commit=COMMIT, max_episode_cost_usd=1.0, max_batch_cost_usd=5.0),
    Condition(name="heuristic", agent="heuristic", harness_commit=COMMIT),
]


def historical_configs(tmp_path):
    """Reproduce the pre-worker and v1 plans with their original transport default and the
    default input cap their configs ran under."""
    root = tmp_path / "historical"
    (root / "configs").mkdir(parents=True)
    for condition in CONDITIONS:
        config = yaml.safe_load((ROOT / condition.config).read_bytes())
        config.setdefault("budgets", {}).setdefault("max_request_bytes", 262_144)
        config["budgets"].pop("max_input_tokens_per_call", None)
        (root / condition.config).write_text(yaml.safe_dump(config))
    return root


class Reversing:
    def shuffle(self, items):
        items.reverse()


class Clean:
    """Stands in for a clean checkout at COMMIT, whose files are this checkout's."""

    def refusals(self):
        return []

    def git(self, *arguments):
        if arguments[0] != "show":
            return COMMIT.encode()
        commit, path = arguments[1].split(":", 1)
        if commit != COMMIT:
            raise HarnessRefused("HARNESS_UNAVAILABLE")
        return (ROOT / path).read_bytes()


SOUL_CHECK = {"check": "soul-check-v1", "policy": "no-soul-v1", "observations": 5}


@contextmanager
def refused_as_assertion(wanted):
    """Code from before the study policy refuses its inputs; a test that needs them then
    fails by assertion, as a wrong answer would, not by the refusal's own error."""
    try:
        yield
    except (ValueError, TypeError) as error:
        if not wanted:
            raise
        raise AssertionError(f"not supported here: {error}") from None


class World:
    """A plan over SEEDS, labelled in reverse (S01 is the last seed), and its runs."""

    def __init__(self, tmp_path, monkeypatch, conditions=CONDITIONS, replicates=1,
                 seeds=SEEDS, inputs=None, policy=None, config_root=ROOT):
        monkeypatch.setattr(results_plan.secrets, "SystemRandom", Reversing)
        monkeypatch.setattr(results_report, "Checkout", Clean)
        self.root = private_root(tmp_path)
        self.data = tmp_path / "data"
        self.settings = settings_of(seeded_root=str(self.root))
        panel = tmp_path / "panel.json"
        document = {"seeds": seeds} if inputs is None else {"inputs": inputs}
        panel.write_text(json.dumps(document | ({} if policy is None else {
            "study_policy": policy})))
        # A v2 plan's input decks, by seed.
        self.decks = {item["seed"]: item["deck"] for item in inputs or []}
        with refused_as_assertion(policy is not None):
            self.plan = make_plan(self.data, self.settings, conditions, replicates,
                                  root=config_root, panel=panel, checkout=Clean())
        self.start = datetime.fromisoformat(self.plan["created_at"])
        self.conditions = {item["name"]: item for item in self.plan["conditions"]}
        self.ledger = Ledger(self.data / "cloud")
        self.count = 0
        self.refs = []
        self.pending = {}

    def label(self, seed):
        return self.plan["labels"][len(SEEDS) - 1 - SEEDS.index(seed)]

    def run(self, seed, condition="guide", outcome="WIN", *, minutes=None, reason=None,
            served=None, ante=8, rounds=3, settled=0.1, spend=0.05, model=..., commit=COMMIT,
            digest=None, pair=..., facts=True, state="torn_down", spend_record=None,
            marker=False, attempt=..., config=..., start_sent=True):
        """One seeded run of `condition` on `seed`, started `minutes` after the plan. A model
        run's spend record is final and clean, with `spend_record`'s fields over it. `marker`
        puts the Soul check's coverage marker in its facts; `attempt` sets what its private
        record says of whether it played, "played", "unplayed" or None, else as bound. The
        ledger keeps `config` as the launch does, unset for the default; an `outcome` of
        None leaves the run without a summary, and facts=False keeps its facts for arrive()."""
        self.count += 1
        run_id = f"r{self.count:03d}"
        fixed = self.conditions[condition]
        at = self.start + timedelta(minutes=self.count if minutes is None else minutes)
        model = fixed["model"] if model is ... else model
        deck = self.decks.get(seed, fixed["deck"])
        pair = (deck, fixed["stake"]) if pair is ... else pair
        self.refs.append(bind(self.root, run_id, 0, seed,
                              None if pair is None else LaunchPair(deck=pair[0], stake=pair[1])))
        record = RunRecord(
            run_id=run_id, kind="play", classification="seeded", state=state, created_at=at,
            deadline=at + timedelta(hours=4), reserved_usd=0.5,
            settled_usd=settled if state == "torn_down" else None,
            harness=Harness(bytes=1, sha256="a" * 64, commit=commit,
                            native_fingerprint="b" * 64),
            certificate_used=CertificateUsed(bytes=1, sha256="d" * 64, generation="first"),
            config=(None if fixed["config"] == DEFAULT_CONFIG else fixed["config"]) if (
                config is ...) else config,
            model_run=None if model is None else ModelRun(
                agent="luna6", model=model, max_episode_cost_usd=1.0, max_batch_cost_usd=5.0),
            seeded_summary=None if outcome is None else SeededSummary(
                outcome=outcome, ante=ante, rounds=rounds, actions=40))
        if spend is not None and model is not None:
            record.model_spend = ModelSpend(**{
                "cap_usd": 1.0, "measured_usd": spend, "exposure_usd": 0.0, "open_usd": 0.0,
                "paid_calls": 1, "count_calls": 0, "final": True} | (spend_record or {}))
        record.move(state, at, "succeeded" if state == "torn_down" else None)
        self.ledger.save(record)
        private = seeded_run(self.root, run_id)
        private.start_sent = start_sent
        if attempt is not ...:
            private.attempt = attempt
        save_run(self.root, private)
        default_reason = "VERIFIED_ENGINE_TERMINAL" if outcome in ("WIN", "GAME_LOSS") else (
            "AGENT_PROTOCOL_FAILURE")
        self.pending[run_id] = (marker, dict(
            run_id=run_id, reason=reason or default_reason,
            served_model=served or (model if model is not None else "none"),
            config_digest=digest or (fixed["config_digests"][deck] if "config_digests" in fixed
                                     else fixed["config_digest"]),
            knowledge_condition=fixed["knowledge_condition"],
            protocol_version="agent-protocol-v1"))
        if facts:
            self.arrive(run_id)
        return run_id

    def arrive(self, run_id):
        """Write the run's facts, as its homecoming does, now or after a report was made."""
        marker, fields = self.pending.pop(run_id)
        with refused_as_assertion(marker):
            write_facts(self.ledger.root, RunFacts(
                **fields, **({"soul_check": SOUL_CHECK} if marker else {})))

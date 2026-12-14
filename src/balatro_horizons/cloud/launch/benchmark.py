"""Run each agent on a seed before moving on to the next seed. Only the launcher reads seeds."""

import hashlib
import json
from dataclasses import replace
from decimal import Decimal

import yaml

from balatro_horizons.config import ROOT, Config
from balatro_horizons.storage.journal import digest

from ..certificates import CertificateRefused, selected_certificate
from ..gate import launch_refusals
from ..harness import harness_path
from ..ledger import LaunchPair
from ..model_run import CONFIG_PATH, ChoiceRefused, episode_config, episode_model, packed_config
from ..pool import reserved, worker_ids
from ..seeded import private_root, read_seeds
from ..settings import micro_usd
from .plan import choice_of, preview_terms, recorded_ids, run_ids, usd


def describe(preset, name):
    """Display the actual deployed model and only its allowed reasoning settings."""
    item = {"preset": name, "agent": preset.agent, "model": None, "efforts": [None],
            "per_game_cap_usd": usd(preset.episode_micro_usd or 0)}
    if not preset.paid:
        return item
    if not CONFIG_PATH.fullmatch(preset.config):
        raise ValueError("CONFIG_OUTSIDE_HARNESS")
    config = Config.model_validate(yaml.safe_load((ROOT / preset.config).read_bytes()))
    model = config.models[preset.agent]
    default = model.settings.get("reasoning_effort")
    return item | {"model": model.model, "efforts": list(preset.reasoning_efforts or [default])}


def catalog(settings):
    queues = [{"name": name, "games": q.games, "max_model_cost_usd": float(q.max_model_cost_usd)}
              for name, q in sorted(settings.benchmarks.items())]
    agents = []
    for name, preset in sorted(settings.launch_presets.items()) if queues else ():
        try:
            agents.append(describe(preset, name))
        except (KeyError, ValueError, OSError, yaml.YAMLError):
            continue
    return {"queues": queues, "agents": agents}


def variants(settings, selection):
    found = []
    for item in selection.variants:
        preset = settings.launch_presets[item.preset]
        agent = describe(preset, item.preset)
        if item.effort not in agent.pop("efforts"):
            raise ValueError("REASONING_UNAVAILABLE")
        entry = agent | {"effort": item.effort}
        if entry in found:
            raise ValueError("BENCHMARK_DUPLICATE")
        found.append(entry)
    return found


def quote(settings, sha, records, now, ledger_id, request):
    queue = settings.benchmarks[request.preset]
    selected = variants(settings, request.benchmark)
    width, size = request.count, queue.games * len(selected)
    if width > min(size, settings.max_concurrent_workers):
        raise ValueError("INVALID_BENCHMARK_WIDTH")
    cost = sum(settings.launch_presets[v["preset"]].episode_micro_usd or 0 for v in selected)
    reserve = cost * queue.games
    cap = micro_usd(Decimal(request.benchmark.model_cap))
    reasons = launch_refusals(records, settings, now, width)
    if reserve > min(cap, micro_usd(queue.max_model_cost_usd)):
        reasons.append("BENCHMARK_MODEL_CAP")
    ids = run_ids(request.request_id, size)
    machines = worker_ids(ids[0], width)
    if set(ids + machines) & recorded_ids(records):
        reasons.append("RUN_ID_EXISTS")
    terms = preview_terms(settings, sha, selected[0]["preset"], width, records.runs, now,
                          ledger_id, request.request_id)
    terms.update(count=size, run_ids=ids, model=None, preset={"name": request.preset,
                 "agent": "benchmark", "paid": bool(cost), "per_game_cap_usd": None},
                 benchmark={"workers": width, "games_per_agent": queue.games,
                            "variants": selected, "model_cap_usd": usd(cap),
                            "model_reserve_usd": usd(reserve)})
    return terms, reasons


def panel_inputs(settings, ledger, name):
    binding = settings.benchmarks[name]
    root = private_root(settings, ledger.root)
    if binding.plan_id is None:
        path = root / "queues" / f"{name}.json"
        seeds = read_seeds(path, expected=binding.sha256)
        inputs = [{"seed": seed} for seed in seeds]
        policy = None
    else:
        from balatro_horizons.results.plan import plan_path, verified_files

        data = ledger.root.parent
        path = plan_path(data, binding.plan_id)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != binding.sha256:
            raise ValueError("BENCHMARK_PLAN_CHANGED")
        plan = json.loads(raw)
        if plan["plan_id"] != binding.plan_id:
            raise ValueError("BENCHMARK_PLAN_CHANGED")
        mapping, _ = verified_files(settings, data, plan)
        inputs = [row for row in mapping if row.get("role", "primary") == "primary"]
        policy = plan.get("study_policy")
    if len(inputs) != binding.games or len({row["seed"] for row in inputs}) != binding.games:
        raise ValueError("BENCHMARK_PANEL_INVALID")
    return inputs, policy, path


class Panel:
    """One queue, one pinned harness archive, many agent/config/effort combinations."""

    def __init__(self, settings, ledger, terms):
        name = terms["preset"]["name"]
        self.first = terms["run_ids"][0]
        self.request_id = terms["request_id"]
        self.variants = terms["benchmark"]["variants"]
        self.model_cap = terms["benchmark"]["model_cap_usd"]
        self.queue_name = name
        inputs, policy, source = panel_inputs(settings, ledger, name)
        self.decks = [row.get("deck") for row in inputs]
        self.seeds = [row["seed"] for row in inputs for _ in self.variants]
        self.choices = [
            replace(choice_of(settings.launch_presets[v["preset"]], len(inputs)),
                    seed_file=source, reasoning_effort=v["effort"], soul_check=policy,
                    deck=self.decks[0])
            for v in self.variants]
        self.models = []
        self.pairs = []
        self.signed = terms.get("certificate")
        self.sources = {"queue_sha256": settings.benchmarks[name].sha256, "configs": []}
        self.expected = terms.get("sources")

    def refusals(self, controller, ids):
        if len(self.seeds) != len(ids):
            return ["BENCHMARK_PANEL_INVALID"]
        reasons = [controller.choice_refusal(ids[i::len(self.choices)], "play", choice)
                   for i, choice in enumerate(self.choices)]
        return list(filter(None, reasons))

    def check(self, controller, shared):
        """Verify every variant against the actual packed source before the first create."""
        harness, certificate, _, _ = shared
        if self.signed and self.signed != certificate_terms(certificate):
            return ["CLOUD_LAUNCH_PLAN_CHANGED"]
        root = controller.ledger.root
        archive = harness_path(root, self.first)
        pairs = []
        for choice, expected in zip(self.choices, self.variants, strict=True):
            config = episode_config(archive, choice.config)
            self.sources["configs"].append({
                "config": choice.config,
                "sha256": hashlib.sha256(packed_config(archive, choice.config)).hexdigest()})
            model = episode_model(config, choice)
            if (model[0].model if model else None) != expected["model"]:
                return ["CLOUD_LAUNCH_PLAN_CHANGED"]
            self.models.append(model)
            pairs.append([LaunchPair(deck=deck or config.environment.deck,
                                     stake=config.environment.stake) for deck in self.decks])
        if self.expected is not None and self.expected != self.sources:
            return ["CLOUD_LAUNCH_PLAN_CHANGED"]
        self.pairs = [pair for group in zip(*pairs, strict=True) for pair in group]
        for pair in sorted({(item.deck, item.stake) for item in self.pairs}):
            if selected_certificate(root, controller.access.bundle.sha256, harness,
                                    pair) != certificate:
                return ["CLOUD_LAUNCH_PLAN_CHANGED"]
        return []

    def job(self, index):
        variant = index % len(self.choices)
        return self.choices[variant], self.models[variant]


def certificate_terms(cert):
    return {"generation": cert.generation, "sha256": cert.sha256}


def build(controller, settings, sha, request, request_id, ledger_id, now, preview_hash):
    from .records import PrepareItem

    try:
        selection = PrepareItem(**request.model_dump(), ledger_id=ledger_id, request_id=request_id)
        terms, reasons = quote(settings, sha, controller.ledger.read(), now, ledger_id, selection)
        if preview_hash is not None and digest(terms) != preview_hash:
            return None, ["CLOUD_LAUNCH_PLAN_CHANGED"]
        if reasons:
            return None, reasons
        ids = terms["run_ids"]
        if reserved(controller.ledger, ids + worker_ids(ids[0], request.count)):
            return None, ["RUN_ID_EXISTS"]
        panel = Panel(settings, controller.ledger, terms)
        reasons = panel.refusals(controller, ids) or controller.checkout.refusals()
        if reasons:
            return None, reasons
        first = ids[0]
        reason, shared = controller.pack(first, "play", panel.choices[0])
        try:
            if reason:
                return None, [reason]
            reasons = panel.check(controller, shared)
            if reasons:
                return None, reasons
        finally:
            harness_path(controller.ledger.root, first).unlink(missing_ok=True)
        harness, certificate, _, _ = shared
        bundle = controller.access.bundle
        return terms | {
            "harness": {"commit": harness.commit, "native_fingerprint": harness.native_fingerprint},
            "bundle": {"name": bundle.name, "sha256": bundle.sha256},
            "certificate": certificate_terms(certificate),
            "sources": panel.sources,
        }, []
    except (CertificateRefused, ChoiceRefused) as error:
        return None, [str(error)]
    except (KeyError, IndexError, TypeError, OSError, ValueError, yaml.YAMLError):
        return None, ["BENCHMARK_PLAN_INVALID"]

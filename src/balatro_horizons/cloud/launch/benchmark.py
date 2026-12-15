"""Run each agent on a seed before moving on to the next seed. Only the launcher reads seeds."""

import hashlib
import json
import secrets
from dataclasses import replace
from decimal import Decimal

import yaml

from balatro_horizons.config import ROOT, Config
from balatro_horizons.evaluation.batches import _write_private, private_seeds
from balatro_horizons.results.screen import leaks
from balatro_horizons.storage.journal import digest

from ..certificates import CertificateRefused, selected_certificate
from ..comparison import unpublished
from ..durable import sync_directory
from ..gate import launch_refusals
from ..harness import harness_path
from ..ledger import LaunchPair
from ..model_run import (
    CONFIG_PATH,
    DEFAULT_CONFIG,
    ChoiceRefused,
    cap_micro_usd,
    episode_config,
    minimum_call,
    packed_config,
    resolve_agent,
)
from ..model_spend import RunBudget
from ..pool import reserved, worker_ids
from ..seed_checks import require_private
from ..seeded import private_dir, private_root, read_seeds
from ..settings import micro_usd
from .plan import choice_of, preview_terms, recorded_ids, run_ids, usd


def describe(preset, name):
    """Display the actual deployed model and only its allowed reasoning settings."""
    item = {"preset": name, "agent": preset.agent, "model": None, "efforts": [None],
            "per_game_cap_usd": usd(preset.episode_micro_usd or 0)}
    if not preset.paid:
        return item, None
    if not CONFIG_PATH.fullmatch(preset.config):
        raise ValueError("CONFIG_OUTSIDE_HARNESS")
    config = Config.model_validate(yaml.safe_load((ROOT / preset.config).read_bytes()))
    model = resolve_agent(config, preset.agent)
    if model.tool_history:
        item["tool_history"] = model.tool_history
    default = model.settings.get("reasoning_effort")
    efforts = preset.reasoning_efforts or [default]
    for effort in efforts:
        resolve_agent(config, preset.agent, effort)
    return item | {"model": model.model, "efforts": list(efforts)}, config


def catalog(settings):
    queues = [{"name": name, "games": q.games, "max_model_cost_usd": float(q.max_model_cost_usd),
               "allow_run_cap": q.allow_run_cap}
              for name, q in sorted(settings.benchmarks.items())]
    agents = []
    for name, preset in sorted(settings.launch_presets.items()) if queues else ():
        try:
            agent, _ = describe(preset, name)
            agents.append(agent)
        except (KeyError, ValueError, OSError, yaml.YAMLError):
            continue
    cost = settings.worker_reservation(1)
    slots = settings.max_concurrent_workers
    if cost * slots > settings.infrastructure_limit:
        slots = int(settings.infrastructure_limit // cost)
    return {"queues": queues, "agents": agents,
            "infrastructure": {"budget_usd": settings.infrastructure_budget_usd,
                               "per_worker_usd": float(cost), "max_workers": slots}}


def variants(settings, selection):
    found = []
    minimum = 0
    for item in selection.variants:
        preset = settings.launch_presets[item.preset]
        agent, config = describe(preset, item.preset)
        if item.effort not in agent.pop("efforts"):
            raise ValueError("REASONING_UNAVAILABLE")
        if selection.cap_scope == "run" and preset.paid:
            model = resolve_agent(config, preset.agent, item.effort)
            minimum = max(minimum, minimum_call(model, config.budgets))
        entry = agent | {"effort": item.effort}
        if entry in found:
            raise ValueError("BENCHMARK_DUPLICATE")
        found.append(entry)
    return found, minimum


def quote(settings, sha, records, now, ledger_id, request):
    queue = settings.benchmarks[request.preset]
    selected, minimum = variants(settings, request.benchmark)
    width, size = request.count, queue.games * len(selected)
    if width > min(size, settings.max_concurrent_workers):
        raise ValueError("INVALID_BENCHMARK_WIDTH")
    cost = sum(settings.launch_presets[v["preset"]].episode_micro_usd or 0 for v in selected)
    cap = micro_usd(Decimal(request.benchmark.model_cap))
    reasons = launch_refusals(records, settings, now, width)
    requested = request.benchmark.infrastructure_cap
    infrastructure = settings.infrastructure_limit if requested is None else Decimal(requested)
    if not 0 < infrastructure <= settings.infrastructure_limit:
        reasons.append("INFRASTRUCTURE_CAP_INVALID")
    elif settings.worker_reservation(width) > infrastructure and "INFRASTRUCTURE_BUDGET" not in reasons:
        reasons.append("INFRASTRUCTURE_BUDGET")
    limit = micro_usd(queue.max_model_cost_usd)
    scope = request.benchmark.cap_scope
    reserve = cost * queue.games
    if scope == "run":
        if not queue.allow_run_cap or not cost:
            raise ValueError("BENCHMARK_SELECTION_INVALID")
        if cap < minimum or cap > limit:
            reasons.append("BENCHMARK_MODEL_CAP")
        reserve = cap
        for agent in selected:
            if agent["per_game_cap_usd"]:
                agent["per_game_cap_usd"] = usd(cap)
    elif reserve > min(cap, limit):
        reasons.append("BENCHMARK_MODEL_CAP")
    ids = run_ids(request.request_id, size)
    machines = worker_ids(ids[0], width)
    if set(ids + machines) & recorded_ids(records):
        reasons.append("RUN_ID_EXISTS")
    terms = preview_terms(settings, sha, selected[0]["preset"], width, ledger_id,
                          request.request_id, request.stake, infrastructure_cap=infrastructure)
    terms.update(count=size, run_ids=ids, model=None, preset={"name": request.preset,
                 "agent": "benchmark", "paid": bool(cost), "per_game_cap_usd": None},
                 benchmark={"workers": width, "games_per_agent": queue.games, "cap_scope": scope,
                            "minimum_cap_usd": usd(minimum),
                            "variants": selected, "model_cap_usd": usd(cap),
                            "model_reserve_usd": usd(reserve)})
    return terms, reasons


def generated_queue(ledger, root, name, count, create):
    """Create once under the controller lock. Only a first preparation can write."""
    folder = root / "generated"
    path = folder / f"{name}.json"
    if folder.is_symlink() or path.is_symlink():
        raise ValueError("BENCHMARK_PANEL_INVALID")
    if create:
        # A lost private file must never turn a repeat into a new random draw. The
        # first issued challenge already recorded the commitment, even after expiry.
        from .records import LaunchFiles

        for record in LaunchFiles(ledger.root).all():
            if record.terms and record.request.benchmark and record.request.preset == name:
                pinned = record.terms["plan"]["sources"].get("commitment")
                if pinned:
                    return path, pinned
    if create and not path.exists():
        private_dir(root, "generated")
        _write_private(path, {"nonce": secrets.token_hex(32), "seeds": private_seeds(count)})
        sync_directory(folder)
    require_private(path)
    raw = path.read_bytes()
    document = json.loads(raw)
    if (not isinstance(document, dict) or not isinstance(document.get("nonce"), str)
            or len(document["nonce"]) != 64):
        raise ValueError("BENCHMARK_PANEL_INVALID")
    return path, hashlib.sha256(raw).hexdigest()


def panel_inputs(settings, ledger, name, *, create=False):
    binding = settings.benchmarks[name]
    root = private_root(settings, ledger.root)
    if binding.plan_id is None:
        path, expected = root / "queues" / f"{name}.json", binding.sha256
        if binding.generate:
            path, expected = generated_queue(ledger, root, name, binding.games, create)
        if path.resolve() != path:
            raise ValueError("BENCHMARK_PANEL_INVALID")
        seeds = read_seeds(path, expected=expected)
        inputs = [{"seed": seed} for seed in seeds]
        policy = None
    else:
        from balatro_horizons.results.plan import plan_path, verified_files

        data = ledger.root.parent
        path = plan_path(data, binding.plan_id)
        expected = binding.sha256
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
    return inputs, policy, path, expected


class Panel:
    """One queue, one pinned harness archive, many agent/config/effort combinations."""

    def __init__(self, settings, ledger, terms, *, create=False, continuation_of=None, redo=None):
        name = terms["preset"]["name"]
        self.first = terms["run_ids"][0]
        self.request_id = terms["request_id"]
        self.variants = terms["benchmark"]["variants"]
        self.width = terms["benchmark"]["workers"]
        self.infrastructure_cap = Decimal(str(terms["infrastructure"]["budget_usd"]))
        self.model_cap = terms["benchmark"]["model_cap_usd"]
        self.budget = None
        if terms["benchmark"].get("cap_scope") == "run":
            binding = settings.benchmarks[name]
            cap = cap_micro_usd(self.model_cap)
            if not binding.allow_run_cap or not 0 < cap <= micro_usd(binding.max_model_cost_usd):
                raise ValueError("BENCHMARK_MODEL_CAP")
            self.budget = RunBudget(cap)
        self.queue_name = name
        self.stake = terms["stake"]
        self.continuation_of = continuation_of
        inputs, policy, source, fingerprint = panel_inputs(settings, ledger, name, create=create)
        # A redo replays chosen positions of a stopped run, each with the seed and pair its
        # failed attempt was bound to: {"of": first game, "positions": [...], "inputs": [...]}.
        self.redo_of = redo and redo["of"]
        self.positions = redo["positions"] if redo else []
        self.redone = redo and redo["inputs"]
        self.pinned = redo and redo["terms"]
        if redo:
            if not all(1 <= p <= len(inputs) for p in self.positions):
                raise ValueError("RETRY_POSITION_INVALID")
            inputs = [inputs[p - 1] for p in self.positions]
        self.decks = [row.get("deck") for row in inputs]
        self.prefix = []
        if continuation_of is not None:
            count, remainder = divmod(len(terms["run_ids"]), len(self.variants))
            if remainder or not 0 < count < len(inputs):
                raise ValueError("BENCHMARK_CONTINUATION_INVALID")
            # The suffix alone is dispatched. Retain the private prefix until every
            # variant's default deck has been resolved from its packed config.
            self.prefix = [row["seed"] for row in inputs[:-count] for _ in self.variants]
            inputs = inputs[-count:]
        self.seeds = [row["seed"] for row in inputs for _ in self.variants]
        self.choices = [
            replace(self.choice(settings.launch_presets[v["preset"]], len(inputs)),
                    seed_file=source, reasoning_effort=v["effort"], soul_check=policy,
                    deck=inputs[0].get("deck"))
            for v in self.variants]
        self.models = []
        self.pairs = []
        self.signed = terms.get("certificate")
        # The settings digest already binds a pinned file. A generated file includes a
        # private random nonce so its commitment cannot be guessed from a short seed.
        self.sources = {"configs": []}
        if settings.benchmarks[name].generate:
            self.sources["commitment"] = fingerprint
        self.expected = terms.get("sources")

    def choice(self, preset, count):
        choice = choice_of(preset, count, self.stake)
        if self.budget and preset.paid:
            # Each isolated worker still has finite local caps. Only the controller
            # can hand out money from the single balance shared across all games.
            return replace(choice, max_episode_cost_usd=self.model_cap,
                           max_batch_cost_usd=self.model_cap)
        return choice

    def refusals(self, controller, ids):
        if len(self.seeds) != len(ids):
            return ["BENCHMARK_PANEL_INVALID"]
        settings = controller.settings
        if not settings.worker_reservation(self.width) <= self.infrastructure_cap <= settings.infrastructure_limit:
            return ["INFRASTRUCTURE_BUDGET"]
        reasons = [controller.choice_refusal(ids[i::len(self.choices)], "play", choice,
                                             budget=self.budget)
                   for i, choice in enumerate(self.choices)]
        return list(filter(None, reasons))

    def check(self, controller, shared):
        """Verify every variant against the actual packed source before the first create."""
        harness, certificate, _, _ = shared
        if self.signed and self.signed != certificate_terms(certificate):
            return ["CLOUD_LAUNCH_PLAN_CHANGED"]
        if self.redo_of:
            # Again under the admission's ledger lock: a publication may have come since the
            # redo's early check, and no pool exists yet.
            try:
                unpublished(controller.ledger, self.redo_of)
            except ValueError as refusal:
                return [str(refusal)]
        root = controller.ledger.root
        archive = harness_path(root, self.first)
        pairs = []
        for choice, expected in zip(self.choices, self.variants, strict=True):
            config = episode_config(archive, choice.config)
            self.sources["configs"].append({
                "config": choice.config,
                "sha256": hashlib.sha256(packed_config(archive, choice.config)).hexdigest()})
            model = controller.checked_model(config, choice)
            if self.redo_of and (not model or self.pinned != launch_terms(
                    choice.config, choice.agent, model[0].provider, model[0].model,
                    model[0].settings.get("reasoning_effort"), model[0].tool_history,
                    harness, certificate)):
                return ["REDO_CONFIG_DRIFT"]
            if (model[0].model if model else None) != expected["model"]:
                return ["CLOUD_LAUNCH_PLAN_CHANGED"]
            self.models.append(model)
            pairs.append([LaunchPair(deck=deck or config.environment.deck,
                                     stake=choice.stake) for deck in self.decks])
        if self.expected is not None and self.expected != self.sources:
            return ["CLOUD_LAUNCH_PLAN_CHANGED"]
        ordered = [pair for group in zip(*pairs, strict=True) for pair in group]
        self.pairs = ordered[len(self.prefix):]
        for pair in sorted({(item.deck, item.stake) for item in self.pairs}):
            if selected_certificate(root, controller.access.bundle.sha256, harness,
                                    pair) != certificate:
                return ["CLOUD_LAUNCH_PLAN_CHANGED"]
        if self.redo_of and list(zip(self.seeds, self.pairs, strict=True)) != self.redone:
            return ["RETRY_INPUT_CHANGED"]
        if self.continuation_of is not None:
            from ..continuation import eligible

            bindings = list(zip(self.prefix + self.seeds, ordered, strict=True))
            if not eligible(controller, self, harness, certificate, bindings):
                return ["BENCHMARK_CONTINUATION_INVALID"]
        return []

    def job(self, index):
        variant = index % len(self.choices)
        return self.choices[variant], self.models[variant]


def launch_terms(config, agent, provider, model, effort, tool_history, harness, certificate):
    """What a game was launched with, as a redo of it must be: the packed config and its
    agent, the model's provider, ID, reasoning effort and tool-history mode, the harness
    commit and native fingerprint, and the certificate. The commit fixes the config's bytes.
    A game records the default config as no config, so both read as the default's path."""
    return {"config": config or DEFAULT_CONFIG, "agent": agent, "provider": provider, "model": model,
            "effort": effort, "tool_history": tool_history,
            "harness": [harness.commit, harness.native_fingerprint],
            "certificate": certificate_terms(certificate)}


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
        panel = Panel(settings, controller.ledger, terms, create=preview_hash is not None)
        if leaks({"terms": json.dumps(terms).encode()}, set(panel.seeds)):
            return None, ["BENCHMARK_PLAN_INVALID"]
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

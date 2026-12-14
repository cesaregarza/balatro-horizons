"""The plan a dashboard launch runs: what the dashboard previews and hashes from the ledger and
the settings file, and what the launcher rebuilds from its own files and signs.

The preview holds what the dashboard can work out with no key and no checkout: the preset's
definition, the count and run IDs, the settings file's digest, the infrastructure estimate
and the model caps. The plan adds what only the launcher finds: the harness commit and its
native fingerprint, the bundle and the certificate, and the model the preset's config names.
Infrastructure figures are the gate's worst-case reservations; model caps are hard limits.
The two are kept apart and never added together.
"""

from balatro_horizons.storage.journal import digest

from ..gate import blockers, launch_refusals
from ..harness import HarnessRefused, harness_path
from ..model_run import EpisodeChoice, choice_refusal
from ..settings import DEFAULT_STAKE


def run_prefix(request_id):
    return f"d{request_id[:12]}-"


def run_ids(request_id, count):
    """Short run IDs, so a model run's proxy socket path stays within a unix socket's limit."""
    return [f"{run_prefix(request_id)}{index}" for index in range(1, count + 1)]


def usd(micro):
    """Whole micro-dollars as a float. The quotient of two exact integers is the float nearest
    the exact amount, which prints back as the same digits, so the controller's micro-dollar
    checks read exactly the micro-dollars computed here."""
    return micro / 1_000_000


def choice_of(preset, count, stake=DEFAULT_STAKE):
    """The episode choice each run of a `count` batch takes. A paid preset's batch cap is
    the count times the cap per game in whole micro-dollars, never a float product, which
    can fall short of the batch-cap check by a fraction of one."""
    if not preset.paid:
        return EpisodeChoice(preset.agent, preset.config, stake=stake)
    micro = preset.episode_micro_usd
    return EpisodeChoice(preset.agent, preset.config, True, usd(micro), usd(count * micro),
                         stake=stake)


def preview_terms(settings, settings_sha256, name, count, ledger_id, request_id,
                  stake=DEFAULT_STAKE, *, infrastructure_cap=None):
    """The terms both sides compute, and the preview hash covers."""
    preset = settings.launch_presets[name]
    limit = settings.infrastructure_limit if infrastructure_cap is None else infrastructure_cap
    reserved = settings.worker_reservation(count)
    model = None
    if preset.paid:
        micro = preset.episode_micro_usd
        model = {"agent": preset.agent, "per_game_cap_usd": usd(micro),
                 "batch_cap_usd": usd(count * micro)}
    return {
        "ledger_id": ledger_id, "request_id": request_id, "count": count, "stake": stake,
        "run_ids": run_ids(request_id, count), "settings_sha256": settings_sha256,
        "preset": {"name": name, "agent": preset.agent, "config": preset.config,
                   "paid": preset.paid, "per_game_cap_usd": model and model["per_game_cap_usd"]},
        "infrastructure": {
            "region": settings.region, "size": settings.size,
            "hourly_price_usd": settings.hourly_price_usd, "max_run_hours": settings.max_run_hours,
            # A game's worker, and its reservation, last this long from its create.
            "max_worker_hours": settings.worker_hours,
            "budget_usd": float(limit), "per_game_usd": round(settings.worst_case_usd, 6),
            "batch_usd": float(round(reserved, 6)),
            "remaining_after_usd": float(round(limit - reserved, 6)),
        },
        "model": model,
    }


def public_terms(terms):
    """Keep source paths, private queue fingerprints and seeded game IDs off the page."""
    if terms is None:
        return None
    if terms.get("benchmark"):
        shown = ("ledger_id", "request_id", "count", "stake", "preset", "infrastructure", "model",
                 "benchmark", "harness", "bundle", "certificate")
        return {k: terms[k] for k in shown if k in terms} | {"run_ids": []}
    return terms | {"preset": {key: value for key, value in terms["preset"].items()
                               if key != "config"}}


def recorded_ids(records):
    """Every ID the ledger holds: each worker's, and each game's, a game's admission writing
    it before its worker."""
    return ({record.run_id for record in records.runs}
            | {game.game_id for game in records.games})


def count_refusals(settings, name, count, records, now, request_id):
    """The controller's own refusals for a batch of `count` from this preset: its durable
    blockers, slots and budget, the batch's choice, and run IDs already recorded, which are
    refused and never read as duplicates."""
    preset = settings.launch_presets[name]
    reasons = launch_refusals(records, settings, now, count)
    reasons.append(choice_refusal(choice_of(preset, count), "play", count))
    if set(run_ids(request_id, count)) & recorded_ids(records):
        reasons.append("RUN_ID_EXISTS")
    return list(dict.fromkeys(filter(None, reasons)))


class CountOffer:
    """`count_refusals` for every count of one request, from one read of the records: the
    blockers' codes, the live runs, the launch limit, and the lowest run index already
    recorded under the request's prefix. Each count then costs arithmetic and its choice
    check, with no run IDs built."""

    def __init__(self, settings, name, records, now, request_id):
        self.settings, self.preset = settings, settings.launch_presets[name]
        self.blocked = list(dict.fromkeys(
            blocker["code"] for blocker in blockers(records, settings, now)))
        self.live = sum(record.live for record in records.runs)
        prefix = run_prefix(request_id)
        # Only an index `run_ids` writes, so "-03" or "-0" collides with no count.
        recorded = [int(index) for index in (run_id.removeprefix(prefix)
                                             for run_id in recorded_ids(records)
                                             if run_id.startswith(prefix))
                    if index.isdecimal() and index == str(int(index)) and int(index) >= 1]
        self.lowest = min(recorded, default=None)

    def refusals(self, count):
        reasons = list(self.blocked)
        if self.live + count > self.settings.max_concurrent_workers:
            reasons.append("CONCURRENCY_LIMIT")
        if self.settings.worker_reservation(count) > self.settings.infrastructure_limit:
            reasons.append("INFRASTRUCTURE_BUDGET")
        reasons.append(choice_refusal(choice_of(self.preset, count), "play", count))
        if self.lowest is not None and self.lowest <= count:
            reasons.append("RUN_ID_EXISTS")
        return list(dict.fromkeys(filter(None, reasons)))

    def shortfall_usd(self, count):
        short = self.settings.worker_reservation(count) - self.settings.infrastructure_limit
        return float(round(short, 6)) if short > 0 else 0.0


def build_plan(controller, settings, settings_sha256, request, request_id, ledger_id, now,
               preview_hash=None):
    """The plan rebuilt from the launcher's own files, with no provider call, and the reasons
    it can't launch. Given the dashboard's `preview_hash`, terms that hash otherwise have
    changed since the preview. The harness is packed as the batch will pack it, then the
    archive is removed: only a launch keeps one. A count over the setting is refused before
    any record is read or run ID expanded."""
    if request.benchmark is not None:
        from .benchmark import build
        return build(controller, settings, settings_sha256, request, request_id, ledger_id,
                     now, preview_hash)
    if request.count > settings.max_concurrent_workers:
        return None, ["CONCURRENCY_LIMIT"]
    records = controller.ledger.read()
    if request.preset not in settings.launch_presets:
        return None, ["CLOUD_LAUNCH_PLAN_CHANGED"]
    terms = preview_terms(settings, settings_sha256, request.preset, request.count,
                          ledger_id, request_id, request.stake)
    if preview_hash is not None and digest(terms) != preview_hash:
        return None, ["CLOUD_LAUNCH_PLAN_CHANGED"]
    ids = terms["run_ids"]
    choice = choice_of(settings.launch_presets[request.preset], request.count, request.stake)
    reasons = count_refusals(settings, request.preset, request.count, records, now, request_id)
    reasons += [controller.choice_refusal(ids, "play", choice), *controller.checkout.refusals()]
    reasons = list(dict.fromkeys(filter(None, reasons)))
    if reasons:
        return None, reasons
    reason, shared = controller.pack(ids[0], "play", choice)
    harness_path(controller.ledger.root, ids[0]).unlink(missing_ok=True)
    if reason:
        return None, [reason]
    harness, certificate, model, _ = shared
    bundle = controller.access.bundle
    return terms | {
        "harness": {"commit": harness.commit, "native_fingerprint": harness.native_fingerprint},
        "bundle": {"name": bundle.name, "sha256": bundle.sha256},
        "certificate": None if certificate is None else {
            "generation": certificate.generation, "sha256": certificate.sha256},
        "model": None if model is None else terms["model"] | {"model": model[0].model},
    }, []


class PinnedCheckout:
    """The batch's checkout, held to the commit and native fingerprint the owner signed.
    HEAD can move between the last rebuild and the batch's own pack; a pack of anything but
    the signed harness is deleted and refused before any run is recorded."""

    def __init__(self, checkout, harness):
        self.checkout = checkout
        self.signed = (harness["commit"], harness["native_fingerprint"])

    def refusals(self):
        return self.checkout.refusals()

    def pack(self, path):
        harness = self.checkout.pack(path)
        if (harness.commit, harness.native_fingerprint) != self.signed:
            path.unlink(missing_ok=True)
            raise HarnessRefused("CLOUD_LAUNCH_PLAN_CHANGED")
        return harness

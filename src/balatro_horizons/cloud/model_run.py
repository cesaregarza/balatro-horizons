"""A play run's episode choice, and a model run's link to its provider.

The launch checks the choice before anything is recorded: the agent and the config, a
model run's caps and its config's model, the key in the controller's environment and the
proxy socket's path. Once the run is recorded, its link is the proxy, which holds the key
on the controller, and the SSH tunnel that carries the worker's requests from a socket on
the Droplet to the proxy's. The worker holds only the run's token, which only this run's
proxy accepts. Both live in the launch's process and stop at the run's teardown, or when
the run leaves that process's supervision: a restarted controller never restarts them.
"""

import os
import re
import secrets
import subprocess
import tarfile
import threading
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

import yaml
from pydantic import ValidationError

from balatro_horizons.config import Config, apply_effort
from balatro_horizons.cost_limits import require_capped_defaults
from balatro_horizons.harness.money import validate_caps, validate_paid_configuration
from balatro_horizons.harness.soul import POLICY as NO_SOUL
from balatro_horizons.harness.transport import (
    ProviderFailure,
    anthropic,
    claude_models,
    runtime_type,
)
from balatro_horizons.run_configuration import OPTIONS

from .hostkey import known_hosts_path
from .install import model_socket
from .ledger import ModelRun
from .model_proxy import ModelProxy
from .model_spend import (
    RunBudget,
    SpendBook,
    ceiling_charges,
    micro_usd,
    read_spend,
    spend_path,
    totals,
)
from .progress import Session
from .seed_checks import read_seed
from .ssh import tunnel_argv

DEFAULT_AGENT = "heuristic"
DEFAULT_CONFIG = "configs/smoke.yaml"
KEY_NAME = runtime_type("openai").key_name
PROVIDER_KEYS = (KEY_NAME, runtime_type("anthropic").key_name)
# The longest path a unix socket can bind, less its terminating NUL.
SOCKET_PATH_BYTES = 107
AGENT = re.compile(r"[A-Za-z0-9_-]{1,80}")
# A path inside the checkout: no part is empty, starts with a dot, or leaves it.
CONFIG_PATH = re.compile(r"(?:[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}/){0,8}"
                         r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")
CONFIG_BYTES = 1 << 20
TUNNEL_STOP_SECONDS = 5


class ChoiceRefused(ValueError):
    """The launch's episode choice cannot run; the message is the code."""


@dataclass(frozen=True)
class EpisodeChoice:
    """What a play run's episode runs: the heuristic on the smoke config unless told
    otherwise. Any other agent makes a model run, which needs paid execution allowed and
    both caps."""

    agent: str = DEFAULT_AGENT
    config: str = DEFAULT_CONFIG
    allow_paid: bool = False
    max_episode_cost_usd: float | None = None
    max_batch_cost_usd: float | None = None
    # The seed file on this machine: a check's slot of it, or a seeded play batch's seeds,
    # one a run in order.
    seed_file: Path | None = None
    slot: int = 0
    # A play launch's deck and stake, each replacing one half of the config's pair.
    deck: str | None = None
    stake: str | None = None
    # A seeded play batch's study policy: each run's game stops on The Soul, and one the
    # check reads clean to its end is attested for that policy. Unset, play is unchecked.
    soul_check: str | None = None
    reasoning_effort: str | None = None

    @property
    def model(self):
        return self.agent != DEFAULT_AGENT


def choice_refusal(choice, kind, size=1):
    """The checks of the choice itself, for a batch of `size` runs that each take it, before
    anything is read or recorded."""
    if choice.soul_check is not None:
        # First, so a check run's seed is never read for a policy it can't take.
        if kind != "play" or choice.seed_file is None:
            return "SOUL_CHECK_NEEDS_SEEDED_PLAY"
        if choice.soul_check != NO_SOUL:
            return "SOUL_CHECK_UNKNOWN"
    if (choice.deck, choice.stake) != (None, None):
        if kind != "play":
            return "EPISODE_OPTIONS_NEED_PLAY"
        for name, value in (("deck", choice.deck), ("stake", choice.stake)):
            if value is not None and value not in OPTIONS[name + "s"]:
                return "UNKNOWN_" + name.upper()
    if kind == "check":
        return check_refusal(choice)
    if kind != "play" and choice != EpisodeChoice():
        return "EPISODE_OPTIONS_NEED_PLAY"
    if not CONFIG_PATH.fullmatch(choice.config):
        return "CONFIG_OUTSIDE_HARNESS"
    caps = (choice.max_episode_cost_usd, choice.max_batch_cost_usd)
    if not choice.model:
        return "MODEL_RUN_NOT_PAID" if choice.allow_paid or caps != (None, None) else None
    if not AGENT.fullmatch(choice.agent):
        return "MODEL_AGENT_UNKNOWN"
    if not choice.allow_paid or None in caps:
        return "MODEL_RUN_NOT_PAID"
    try:
        validate_caps(*caps)
    except ValueError as error:
        return str(error)
    # The harness doesn't check this pair itself. The batch cap must cover every run's
    # episode cap, in the whole micro-dollars the proxies hold caps in.
    if (choice.max_batch_cost_usd < choice.max_episode_cost_usd
            or cap_micro_usd(choice.max_batch_cost_usd)
            < size * cap_micro_usd(choice.max_episode_cost_usd)):
        return "MODEL_RUN_NOT_PAID"
    return None


def check_refusal(choice):
    """A check takes the heuristic, no paid call, a config path in the harness, and a seed
    file only its owner can reach with the slot in it."""
    if choice.seed_file is None:
        return "CHECK_NEEDS_SEED_FILE"
    if choice.model or choice.allow_paid or (choice.max_episode_cost_usd,
                                             choice.max_batch_cost_usd) != (None, None):
        return "CHECK_TAKES_THE_HEURISTIC"
    if not CONFIG_PATH.fullmatch(choice.config):
        return "CONFIG_OUTSIDE_HARNESS"
    try:
        read_seed(choice.seed_file, choice.slot)
    except ValueError as refusal:
        return str(refusal)
    return None


def packed_config(archive, name):
    """The packed checkout's regular file at `name`, as bytes."""
    try:
        with tarfile.open(archive, "r:gz") as packed:
            member = packed.getmember(name)
            if not member.isreg() or member.size > CONFIG_BYTES:
                raise KeyError(name)
            data = packed.extractfile(member).read()
    except KeyError:
        raise ChoiceRefused("CONFIG_OUTSIDE_HARNESS") from None
    except (OSError, tarfile.TarError):
        raise ChoiceRefused("HARNESS_UNAVAILABLE") from None
    return data


def episode_config(archive, name):
    """The config the episode will run, loaded as `bh run` loads it, less the machine file
    the worker writes."""
    data = packed_config(archive, name)
    try:
        config = Config.model_validate(yaml.safe_load(data))
        require_capped_defaults(config.budgets.max_episode_cost_usd,
                                config.budgets.max_batch_cost_usd)
    except (ValueError, ValidationError, yaml.YAMLError):
        raise ChoiceRefused("CONFIG_INVALID") from None
    return config


def resolve_agent(config, agent, effort=None):
    """Pin even an implicit Claude default in the signed plan and the episode config."""
    model = config.models.get(agent)
    if model is None:
        raise ChoiceRefused("MODEL_AGENT_UNKNOWN")
    if model.provider == "anthropic":
        declared = claude_models.MODELS.get(model.model)
        if declared is None:
            raise ChoiceRefused("MODEL_AGENT_UNKNOWN")
        if model.long_context is not None:
            raise ChoiceRefused("CONFIG_INVALID")
        effort = effort or model.settings.get("reasoning_effort", declared.default_effort)
        try:
            anthropic.validate_config(model, config.budgets)
        except ProviderFailure as error:
            raise ChoiceRefused(error.code) from None
    if effort is not None:
        try:
            apply_effort(config, agent, effort)
        except ValueError:
            raise ChoiceRefused("REASONING_UNAVAILABLE") from None
    return config.models[agent]


def minimum_call(model, limits):
    """Smallest cap in micro-dollars that covers the harness and proxy reservations."""
    rates = model.rates(limits.max_input_tokens_per_call)
    minimum = micro_usd([(limits.max_input_tokens_per_call, rates.maximum_input_usd_per_million),
                         (limits.max_output_tokens_per_call, rates.output_usd_per_million)])
    # Unset, the provider's default effort reasons.
    if model.tool_history != "calls" and model.settings.get("reasoning_effort") != "none":
        ceiling = ceiling_charges(model, limits)
        if ceiling is None:
            raise ChoiceRefused("MODEL_REASONING_REPLAY_UNBOUNDED")
        minimum = max(minimum, micro_usd(ceiling))
    return minimum


def episode_model(config, choice):
    """Check the paid config and the proxy's maximum reservation before launch."""
    if not choice.model:
        return None
    model = resolve_agent(config, choice.agent, choice.reasoning_effort)
    limits = config.budgets.model_copy(update={
        "paid_calls_enabled": True, "max_episode_cost_usd": choice.max_episode_cost_usd,
        "max_batch_cost_usd": choice.max_batch_cost_usd})
    try:
        validate_paid_configuration(model, limits)
    except ValueError as error:
        raise ChoiceRefused(str(error)) from None
    if minimum_call(model, limits) > cap_micro_usd(choice.max_episode_cost_usd):
        raise ChoiceRefused("EPISODE_CAP_BELOW_RESERVATION")
    return model, limits


def cap_micro_usd(cap_usd):
    """A cap in whole micro-dollars, rounded down."""
    return int((Decimal(str(cap_usd)) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))


def socket_path(ledger_root, run_id):
    return Path(ledger_root) / "model" / run_id / "proxy.sock"


@dataclass
class Prepared:
    model: object
    limits: object
    key: str
    token: str
    budget: RunBudget | None = None
    progress: Session | None = None


@dataclass
class Link:
    proxy: ModelProxy
    tunnel: object = None


class ModelLinks:
    """The model runs' proxies and tunnels in the launch's process. Only this process holds
    a run's key and token, from its launch on; nothing writes either down."""

    def __init__(self, ledger_root, transport, access, *, environ=os.environ, upstream=None):
        self.root = Path(ledger_root).absolute()
        self.transport = transport
        self.access = access
        self.environ = environ
        self.upstream = upstream
        self.prepared = {}
        self.links = {}
        # Set by a shared stop: no link opens again in this process. The lock keeps each
        # open apart from the fence, so no link starts once the fence has passed.
        self.fenced = False
        self.lock = threading.Lock()

    def check(self, run_id):
        """Check the socket before packing. The packed config selects the required key."""
        if not any(self.environ.get(name) for name in PROVIDER_KEYS):
            return "MODEL_KEY_MISSING"
        if len(os.fsencode(socket_path(self.root, run_id))) > SOCKET_PATH_BYTES:
            return "MODEL_SOCKET_PATH_TOO_LONG"
        return None

    def key_for(self, model):
        key = self.environ.get(runtime_type(model.provider).key_name)
        if not key or not key.strip():
            raise ChoiceRefused("MODEL_KEY_MISSING")
        return key

    def prepare(self, run_id, choice, model, limits, *, budget=None, progress=None):
        """Each assignment gets its own provider, token and public record."""
        self.prepared[run_id] = Prepared(model, limits, self.key_for(model), secrets.token_hex(32),
                                         budget, progress)
        return ModelRun(agent=choice.agent, model=model.model, provider=model.provider,
                        reasoning_effort=model.settings.get("reasoning_effort"),
                        max_episode_cost_usd=choice.max_episode_cost_usd,
                        max_batch_cost_usd=choice.max_batch_cost_usd)

    def ready(self, game):
        return game.game_id in self.prepared

    def holds(self, run_id):
        """Whether this process holds anything of the run's: its key and token, or a link."""
        return run_id in self.prepared or run_id in self.links

    def token(self, run_id):
        return self.prepared[run_id].token

    def open(self, worker, game, *, private_seed=None):
        """Start the game's proxy over its spend file, then the tunnel to it on its worker;
        a link already open stays as it is. None once both started, else the failure that
        stops the game, which a fence makes every open. A fence waits while a link starts."""
        with self.lock:
            if self.fenced or (game.classification == "seeded" and not private_seed):
                return "model_link_unavailable"
            return self.start_link(worker, game, private_seed)

    def start_link(self, worker, game, private_seed):
        if game.game_id in self.links:
            return None
        prepared = self.prepared[game.game_id]
        try:
            book = SpendBook(spend_path(self.root, game.game_id), game.game_id,
                             prepared.model.model,
                             cap_micro_usd(game.model_run.max_episode_cost_usd),
                             seeded=game.classification == "seeded", budget=prepared.budget)
            proxy = ModelProxy(book, prepared.model, prepared.limits, prepared.key,
                               prepared.token, socket_path(self.root, game.game_id),
                               upstream=self.upstream, private_seed=private_seed,
                               progress=prepared.progress)
            proxy.start()
        except (OSError, ValueError):
            return "model_link_unavailable"
        link = self.links[game.game_id] = Link(proxy)
        try:
            link.tunnel = self.transport.start(tunnel_argv(
                self.access.ssh_key_path, known_hosts_path(self.root, worker.run_id),
                worker.address, model_socket(game.game_id), proxy.socket_path))
        except OSError:
            return "model_link_unavailable"
        return None

    def lost(self, game):
        """Whether the game's tunnel is gone: it exited, or this process never started it."""
        link = self.links.get(game.game_id)
        return link is None or link.tunnel is None or link.tunnel.poll() is not None

    def close(self, game):
        """Stop the game's proxy, which writes its final snapshot, then its tunnel, and keep
        the final spend on the game's record. With no proxy in this process, as after a
        restart, the final snapshot is written from the file. Never raises: the teardown
        goes on."""
        with self.lock:
            self.prepared.pop(game.game_id, None)
            link = self.links.pop(game.game_id, None)
        try:
            if link is not None:
                stop(link)
                if link.proxy.progress:
                    game.replay_failed = link.proxy.progress.replay_failed
                    game.replayed = link.proxy.progress.replayed
            game.model_spend = final_spend(self.root, game)
        except Exception:
            # The spend file keeps what was written; the teardown must not wait on it.
            pass
        if link is not None and link.proxy.book.boundary_unwritable:
            # The book's own snapshot, which holds the refusal even when no write landed.
            game.model_spend = link.proxy.book.totals()

    def boundary_unwritable(self, run_id):
        """Whether the run's proxy, in this process, failed to mark its boundary."""
        link = self.links.get(run_id)
        return link is not None and link.proxy.book.boundary_unwritable

    def fence(self):
        """On a shared stop, at once: close every proxy's admission for good, so no run's
        link sends another request upstream, stop every tunnel, and refuse every later
        open, so no run still installing starts one. Each link, key and token stays until
        its run's teardown closes it, which waits out an attempt in flight, takes the final
        snapshot and keeps the final spend on the record."""
        with self.lock:
            self.fenced = True
            for link in self.links.values():
                try:
                    # Admission closes before the book writes, so a write that fails
                    # still leaves every request refused.
                    link.proxy.book.close()
                except Exception:
                    pass
                try:
                    if link.tunnel is not None and link.tunnel.poll() is None:
                        link.tunnel.terminate()
                except Exception:
                    pass

    def close_all(self):
        """On the process's exit: stop every proxy and tunnel still running."""
        self.prepared.clear()
        for run_id in list(self.links):
            try:
                stop(self.links.pop(run_id))
            except Exception:
                pass


def final_spend(ledger_root, game):
    """A model game's final totals from its spend file, or None when it has none. A file that
    isn't final is finalized from disk first, so any attempt still open becomes exposure at
    its whole reservation. The caller holds the controller lock and no proxy of its own over
    the file, so no proxy can be writing it."""
    path = spend_path(ledger_root, game.game_id)
    spend = read_spend(path)
    if spend is None:
        return None
    if not spend.final:
        book = SpendBook(path, game.game_id, game.model_run.model,
                         cap_micro_usd(game.model_run.max_episode_cost_usd))
        book.finalize()
        spend = book.spend
    return totals(spend)


def stop(link):
    """The proxy first, which closes admission and writes the final snapshot, then the
    tunnel."""
    try:
        link.proxy.close()
    finally:
        tunnel = link.tunnel
        if tunnel is not None and tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(TUNNEL_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                tunnel.kill()
                tunnel.wait()

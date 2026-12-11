"""What a seeded run's import records of its game beside the ledger, for the results report.

The ledger's typed summary stays as it is, so an earlier release still reads every row. The
facts go in a file of their own per run, under the ledger root's `facts/`, created once and
never rewritten: the run's closing reason when it is a known code, the model the provider
served, the digest of the public config the run froze, its knowledge condition and its
protocol version. Nothing in them is private: codes, a model ID, a digest and two names.

A run launched under a study policy adds `soul_check`, the public coverage marker: the
check, the policy and how many observations it read, typed so no other text fits. It is
written only when the harness's private attestation names exactly what the controller
launched: this run's ID and the policy its record carries, the imported episode, a fresh
episode (no parent) that ended in a valid result, and as many observations as its journal holds.
An attestation for a run whose record carries no policy is ignored. Otherwise the field is
left out, as it is from every earlier file, whose bytes stay the same.

The served model is kept only in a form the controller's own record vouches for: the model
the run requested, or that ID with a dated snapshot suffix (`-YYYY-MM-DD` or `-YYYYMMDD`, a
real date). Any other ID a response names is written as `different`, never as itself, and a
run that requested no model, as a heuristic run, has no ID to keep. An untrusted ID in any
response outweighs a response that names none, so evidence of another model is never lost.
The protocol version is kept only when it is one the harness writes; any other is written as
`different`.

A run imported before facts existed has no file, and a run whose facts couldn't be written
keeps its import; the report reads either as unknown. What the worker's store names is not
trusted: the bytes are screened for the run's seed and seed reference before they're written,
and facts that hold either, or that have nothing to be screened against, aren't written.
"""

import json
import logging
import os
import re
import uuid
from datetime import datetime
from typing import Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_serializer,
)

from balatro_horizons.config import Config
from balatro_horizons.harness.soul import ATTESTATION, ATTESTATION_SCHEMA, CHECK, POLICY
from balatro_horizons.harness.terminals import VALID_GAME_OUTCOMES
from balatro_horizons.observations.projection import canonical_json
from balatro_horizons.results.categories import KNOWN_REASONS, known_reason
from balatro_horizons.results.screen import leaks
from balatro_horizons.storage.journal import Store, digest

from .durable import sync_directory
from .ledger import RUN_ID_PATTERN

UNKNOWN = "unknown"
UNWRITTEN = "RUN_FACTS_UNWRITTEN"
DIFFERENT = "different"
SNAPSHOT = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})")
MODEL_ID = re.compile(r"[A-Za-z0-9._:/@-]{1,200}")
VERSION = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
# The protocol versions the harness writes to a run's agent-protocol.json.
PROTOCOL_VERSIONS = frozenset({"agent-protocol-v1"})
# The knowledge conditions a config can name.
KNOWLEDGE = frozenset(get_args(Config.model_fields["skills"].annotation))
logger = logging.getLogger(__name__)


class SoulCheck(BaseModel):
    """The public coverage marker: two codes and a count, nothing of the seed or a path."""

    model_config = ConfigDict(extra="forbid")

    check: Literal[CHECK]
    policy: Literal[POLICY]
    observations: StrictInt = Field(ge=1)


class RunFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(pattern=RUN_ID_PATTERN)
    reason: str = UNKNOWN
    # The one trusted form every provider response named; "none" with no response, as for
    # a baseline, "mixed" for more than one trusted form, "different" when any names an
    # untrusted ID, and unknown when any names none.
    served_model: str = Field(default=UNKNOWN, pattern=rf"^{MODEL_ID.pattern}$")
    config_digest: str = Field(default=UNKNOWN, pattern=r"^(?:[0-9a-f]{64}|unknown)$")
    knowledge_condition: str = UNKNOWN
    protocol_version: str = Field(default=UNKNOWN, pattern=rf"^{VERSION.pattern}$")
    soul_check: SoulCheck | None = None

    @model_serializer(mode="wrap")
    def without_absent_marker(self, handler):
        """No marker, no field: every earlier file and dump keeps its keys and bytes."""
        found = handler(self)
        if found.get("soul_check") is None:
            found.pop("soul_check", None)
        return found

    @field_validator("reason")
    @classmethod
    def closed(cls, value):
        if value != UNKNOWN and value not in KNOWN_REASONS:
            raise ValueError("RUN_FACTS_REASON_UNKNOWN")
        return value

    @field_validator("knowledge_condition")
    @classmethod
    def condition(cls, value):
        if value != UNKNOWN and value not in KNOWLEDGE:
            raise ValueError("RUN_FACTS_KNOWLEDGE_UNKNOWN")
        return value


def facts_path(ledger_root, run_id):
    return ledger_root / "facts" / f"{run_id}.json"


def trusted(requested, model):
    """`model` when it is the requested ID, or that ID with a dated snapshot suffix whose
    date is real; else DIFFERENT. With no requested model, nothing is trusted."""
    if requested is None or not isinstance(model, str):
        return DIFFERENT
    if model == requested:
        return model
    suffix = model.removeprefix(requested) if model.startswith(requested) else ""
    if not SNAPSHOT.fullmatch(suffix):
        return DIFFERENT
    date = suffix[1:].replace("-", "")
    try:
        datetime.strptime(date, "%Y%m%d")
    except ValueError:
        return DIFFERENT
    return model


def served(events, requested):
    """What the provider responses say was served, in trusted forms only: DIFFERENT when
    any names an untrusted ID, else unknown when any names none."""
    models, nameless = set(), False
    for event in events:
        if event.get("type") != "provider_response":
            continue
        payload = event.get("payload")
        body = payload.get("body") if isinstance(payload, dict) else None
        model = body.get("model") if isinstance(body, dict) else None
        if not (isinstance(model, str) and MODEL_ID.fullmatch(model)):
            nameless = True
            continue
        models.add(trusted(requested, model))
    if DIFFERENT in models:
        return DIFFERENT
    if nameless:
        return UNKNOWN
    if not models:
        return "none"
    return models.pop() if len(models) == 1 else "mixed"


def read_facts(store_root, episode, run_id, requested, policy=None):
    """The facts of the run's imported store, which only the controller's import opens;
    `requested` is the model the controller's record says the run requested, or None, and
    `policy` the study policy it carries, or None."""
    store = Store(store_root, private=True)
    summary, events = store.summary(episode) or {}, store.events(episode)
    config = store.manifest(episode).get("config")
    protocol = store.episode_path(episode, True) / "agent-protocol.json"
    try:
        version = json.loads(protocol.read_text()).get("version")
    except (OSError, ValueError, AttributeError):
        version = None
    skills = config.get("skills") if isinstance(config, dict) else None
    # Each value the run recorded is kept only in its expected shape, else read unknown.
    return RunFacts(
        run_id=run_id,
        reason=known_reason(summary.get("reason")),
        served_model=served(events, requested),
        config_digest=digest(config) if isinstance(config, dict) else UNKNOWN,
        knowledge_condition=skills if skills in KNOWLEDGE else UNKNOWN,
        protocol_version=known_version(version),
        soul_check=coverage(store, episode, summary, events, run_id, policy))


def coverage(store, episode, summary, events, run_id, policy):
    """The coverage marker when the episode's attestation names what was launched, else
    None. It is compared with the launched record, never with what the episode says of
    itself: a copied, restored, stopped or unwrapped episode, or one from another run, has
    none that fits."""
    if policy is None or summary.get("outcome") not in VALID_GAME_OUTCOMES:
        return None
    if store.manifest(episode).get("parent_episode_id") is not None:
        return None
    try:
        found = json.loads((store.episode_path(episode, True) / ATTESTATION).read_text())
    except (OSError, ValueError):
        return None
    launched = {"schema": ATTESTATION_SCHEMA, "check": CHECK, "policy": policy,
                "run_id": run_id, "episode_id": episode,
                "observations": sum(event["type"] == "observation" for event in events)}
    # Equal dicts would take True for 1, so the count's type is checked first.
    if not isinstance(found, dict) or type(found.get("observations")) is not int or (
            found != launched):
        return None
    # The runner's completion: only a write whose file and folder syncs both returned puts
    # the attestation's digest in the summary. A matching file without it is no coverage.
    if summary.get("soul_coverage") != digest(found):
        return None
    try:
        return SoulCheck(check=CHECK, policy=policy, observations=launched["observations"])
    except ValidationError:
        return None


def known_version(version):
    """A protocol version the harness writes, DIFFERENT for any other string, else unknown."""
    if not isinstance(version, str):
        return UNKNOWN
    return version if version in PROTOCOL_VERSIONS else DIFFERENT


def serialized(facts):
    return (canonical_json(facts.model_dump()) + "\n").encode()


def write_facts(ledger_root, facts):
    """Create the run's facts file whole or not at all: written beside it and synced, then
    linked to its name, which fails when the name exists, and the folder synced so the name
    lasts. A file already there, as after a retried import, is left as it is."""
    path = facts_path(ledger_root, facts.run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(serialized(facts))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)
    sync_directory(path.parent)


def record_facts(ledger_root, store_root, episode, run_id, secrets, requested, policy=None):
    """Write the run's facts unless their bytes hold one of `secrets`, the run's seed and
    seed reference, or `secrets` is None because those couldn't be read. A failure is logged
    by its code and the run ID alone, and never fails the import."""
    try:
        facts = read_facts(store_root, episode, run_id, requested, policy)
        if secrets is None or leaks({"facts": serialized(facts)}, secrets):
            raise ValueError(UNWRITTEN)
        write_facts(ledger_root, facts)
    except Exception:
        logger.warning("%s %s", UNWRITTEN, run_id)


def load_facts(ledger_root, run_id):
    """The run's facts; None when it has no file, and an error when its file can't be read."""
    path = facts_path(ledger_root, run_id)
    if not path.exists():
        return None
    return RunFacts.model_validate_json(path.read_text())

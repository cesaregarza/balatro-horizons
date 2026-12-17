"""Read a private selection of completed benchmarks as one matched scorecard.

The selection names records, never outcomes, prices, model names or seeds. It has no
effect on admission, launch history, paid attempts, or the published study.
"""

import errno
import hashlib
import json
import os
import stat
from typing import Annotated, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from balatro_horizons.results.view import read_envelope

from .continuation import chains, failed_attempt, replaceable, scored_attempts
from .homecoming import manifest_evidence
from .ledger import GameId, GameRecord, LaterFields
from .model_run import DEFAULT_CONFIG
from .model_spend import spend_path
from .pool import Agent, Pool
from .seeded import bound_seed, marked_root, seeded_run
from .settings import Effort
from .stores import stores_path

Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class Revision(LaterFields):
    """A drained launch's own commit, `before`, and the commits whose games may fill its
    gaps: `after`, then each of `later` in display order. With no later commits it writes
    exactly as a revision did before `later` existed, so a published receipt keeps its
    digest."""

    model_config = ConfigDict(extra="forbid")
    LATER = ("later",)

    before: Commit
    after: Commit
    later: list[Commit] = []

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.commits)) != len(self.commits):
            raise ValueError("SCORE_REVISION_COMMIT_REPEATED")
        return self

    @property
    def commits(self):
        return [self.before, self.after, *self.later]

    @property
    def fills(self):
        """The commits a gap's fill may come from."""
        return self.commits[1:]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    launches: list[GameId] = Field(min_length=1)
    restarts: dict[GameId, GameId] = {}
    revisions: dict[GameId, Revision] = {}
    study: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class Comparison(NamedTuple):
    sources: list[Pool]
    variants: list[Agent]
    columns: list[list[GameRecord | None]]
    revisions: dict[GameId, Revision]


def require(ok):
    if not ok:
        raise ValueError("SCORE_COMPARISON_MISMATCH")


def read_private(path, code):
    """The bytes of a regular file, not a link, that only its owner, this user, can read or
    write. A selection and a receipt both name private runs. The file is checked and read
    through one open, so a file swapped in after the check is never read. A pipe can't
    block the open. A missing file raises FileNotFoundError; anything else refuses with
    the caller's code."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(code) from None
        raise
    try:
        info = os.fstat(fd)
        if not (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600):
            raise ValueError(code)
        chunks = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def require_source(ok):
    if not ok:
        raise ValueError("SCORE_COMPARISON_REDO_SOURCE")


def binding(root, name, *, untouched=False):
    run = seeded_run(root, name)
    require(run and run.run_id == name and run.configuration)
    if untouched:
        require(not run.start_sent and not run.attempt and not run.episode and not run.archive)
    else:
        require(run.start_sent)
    return bound_seed(root, run.seed_ref), run.configuration.deck, run.configuration.stake


def same_player(original, game):
    require(game.certificate_used == original.certificate_used
            and game.soul_check == original.soul_check and game.model_run and original.model_run
            and all(getattr(game.model_run, field) == getattr(original.model_run, field)
                    for field in ("provider", "agent", "model", "reasoning_effort"))
            and game.config == original.config)


def restarted(root, original, previous, game, workers):
    """`game` replaced `previous`, an attempt a redo may replace, with the inputs of the
    position's original game."""
    require(replaceable(previous, workers) and game.harness and game.harness == original.harness
            and binding(root, original.game_id) == binding(root, game.game_id))
    same_player(original, game)
    return game


def study_game(root, game, key):
    """The legacy ledger lacks effort and native evidence. Verify its retained manifests
    before filling either field on an in-memory copy. Opening a Store would write SQLite."""
    seed, deck, stake = key
    episode = seeded_run(root, game.game_id).episode
    require(episode and game.model_run and game.seeded_summary
            and game.seeded_summary.evidence in (None, "native"))
    store = stores_path(root) / game.game_id

    def manifest(folder):
        return json.loads((store / folder / episode.episode_id / "manifest.json").read_bytes())

    public = manifest("public_runs")
    config = public["config"]
    model = game.model_run
    effort = config["models"][model.agent]["settings"]["reasoning_effort"]
    require(effort and model.reasoning_effort in (None, effort)
            and (config["deck"], config["stake"]) == (deck, stake))
    played = model.model_copy(update={"reasoning_effort": effort})
    require(manifest_evidence(public, played, lambda: manifest("private_runs")["seed"] == seed)
            == "native")
    summary = game.seeded_summary.model_copy(update={"evidence": "native"})
    return game.model_copy(update={"model_run": played, "seeded_summary": summary})


def study_column(root, ledger, plan, games, keys, template):
    links = read_envelope(ledger.root.parent, plan).crosswalk.links
    by_key = {}
    for link in links:
        game = games[link.run_id]
        if game.result != "succeeded":
            continue
        key = binding(root, game.game_id)
        require(key in keys and key not in by_key)
        by_key[key] = study_game(root, game, key)
    require(len(by_key) == len(keys))
    entries = [by_key[key] for key in keys]
    model = entries[0].model_run
    require(model.model == template.model)
    # Validate the recorded alias before adopting the matching launch's display name.
    variant = Agent.model_validate(template.model_dump() | {
        "agent": model.agent, "effort": model.reasoning_effort})
    return variant, entries


def revised_column(ledger, root, source, games, keys, extra, revision):
    """Admit a named change on a drained launch. Only gaps can use the new revision."""
    first = games[source.key]
    require(source.state == "stopped" and first.harness and first.start_sent_at
            and first.harness.commit == revision.before and not chains(source))
    column = []
    changed = False
    for name, key in zip(source.order, keys, strict=True):
        original = games.get(name)
        require(binding(root, name, untouched=original is None) == key)
        if original is not None:
            require(original.harness == first.harness and original.ended and original.start_sent_at)
            same_player(first, original)
            if not failed_attempt(original):
                # An extra entry for a scored game remains unused and blocks publication.
                column.append(original)
                continue
        else:
            require(not spend_path(ledger.root, name).exists()
                    and not any(e.game == name and e.action == "start" for e in source.history))
        if name not in extra:
            column.append(None)
            continue
        game = games[extra.pop(name)]
        require(game.harness and game.harness.commit in revision.fills and game.start_sent_at
                and game.harness.native_fingerprint == first.harness.native_fingerprint
                and binding(root, game.game_id) == key)
        if failed_attempt(game):
            # Named here, ahead of the card's own check that every filled slot scores.
            raise ValueError("SCORE_COMPARISON_FILL_FAILED")
        same_player(first, game)
        column.append(game)
        changed = True
    require(changed)
    return column


def launch_column(root, source, games, workers, keys, extra):
    shown = scored_attempts(source, games, workers)
    column = []
    for name, key in zip(source.order, keys, strict=True):
        require(binding(root, name) == key)
        game = games[shown[name]]
        # A restart may itself be restarted; only the chain's last game is scored.
        while game.game_id in extra:
            game = restarted(root, games[name], game, games[extra.pop(game.game_id)], workers)
        if game.game_id != name:
            require(binding(root, game.game_id) == key)
        column.append(game)
    return column


def selected(ledger, settings, reports, games, workers, archive, selection):
    """Controller only. Verify the private inputs and recover the recorded effort."""
    root = marked_root(settings, ledger.root)
    visible = {view.key: view for view, hidden in reports if not hidden}
    sources = [visible[name] for name in selection.launches]
    require(selection.revisions.keys() <= set(selection.launches))
    manual = {name for v in visible.values() if not v.variants and v.state in ("complete", "stopped")
              for name in v.order}
    require(set(selection.restarts.values()) <= manual)
    variants, columns = [], []
    first = sources[0]
    keys = [binding(root, name, untouched=first.key in selection.revisions and name not in games)
            for name in first.order]
    require(len(set(keys)) == len(keys) and all(k[2] == sources[0].stake for k in keys))
    extra = selection.restarts.copy()
    for source in sources:
        require(source.state in ("complete", "stopped") and len(source.variants) == 1
                and source.stake == sources[0].stake and len(source.order) == len(keys))
        variant = source.variants[0]
        require(variant.model and (not variants or (variant.agent, variant.model) ==
                                   (variants[0].agent, variants[0].model)))
        variants.append(variant)
        revision = selection.revisions.get(source.key)
        columns.append(revised_column(ledger, root, source, games, keys, extra, revision)
                       if revision else launch_column(root, source, games, workers, keys, extra))
    require(not extra)
    if selection.study:
        require(selection.study in archive.studies)
        variant, column = study_column(root, ledger, selection.study, games, keys, variants[0])
        variants.insert(0, variant)
        columns.insert(0, column)
    require(len({v.effort for v in variants}) == len(variants) >= 2)
    return Comparison(sources, variants, columns, selection.revisions)


# A term the records don't carry. A missing term never reads as a match.
UNRECORDED = object()


def launch_harness(harness, revision):
    """The harness a game was launched with. A gap a named revision filled, from any of its
    commits, counts as the revised launch's own harness, so the revision shows on its own
    lines, not as a difference."""
    if harness is None:
        return UNRECORDED
    commit = harness.commit
    if revision and commit in revision.fills:
        commit = revision.before
    return commit, harness.native_fingerprint


def game_terms(game, source, revision):
    """The protocol a selected game played under. Only a launch records its tool-history
    mode, so a restart or a study game, which has no launch of its own here, lacks it."""
    run = game.model_run
    own = source is not None and (game.game_id in source.order
                                  or any(game.game_id in later for later in chains(source).values()))
    return {
        "configuration": game.config or DEFAULT_CONFIG,
        "provider": run.provider if run else UNRECORDED,
        "tool_history": source.variants[0].tool_history if own else UNRECORDED,
        "harness": launch_harness(game.harness, revision),
        "scoring_policy": game.soul_check,
    }


def protocol(comparison):
    """For each term, whether every selected game played under one value: "same",
    "differs", or "not_recorded" when some game lacks it and the rest agree. Values never
    leave this function."""
    sources, _, columns, revisions = comparison
    offset = len(columns) - len(sources)
    seen = {}
    for i, column in enumerate(columns):
        source = sources[i - offset] if i >= offset else None
        revision = revisions.get(source.key) if source else None
        for game in column:
            if game is not None:
                for term, value in game_terms(game, source, revision).items():
                    seen.setdefault(term, []).append(value)
    labels = {}
    for term, values in seen.items():
        if len({value for value in values if value is not UNRECORDED}) > 1:
            labels[term] = "differs"
        elif any(value is UNRECORDED for value in values):
            labels[term] = "not_recorded"
        else:
            labels[term] = "same"
    return labels


class Published(BaseModel):
    """The controller attests to a match. No seeds, seed hashes, manifests or prices."""
    model_config = ConfigDict(extra="forbid")
    sources: list[GameId] = Field(min_length=1)
    columns: list[list[GameId | None]] = Field(min_length=2)
    revisions: dict[GameId, Revision] = {}
    study: str | None
    study_effort: Effort | None
    digest: str = ""

    def fingerprint(self, sources, games):
        # Only the selected records matter. A new launch cannot invalidate old results.
        # Preserve receipts issued before revision changes were supported.
        omit = {"digest"} if self.revisions else {"digest", "revisions"}
        h = hashlib.sha256(self.model_dump_json(exclude=omit).encode())
        for source in sources:
            # A source is a launch's own view; a redo pool joins the run it redoes. Without
            # the empty field, a source hashes as receipts already published hashed it.
            require_source(source.redo_of is None)
            h.update(source.model_dump_json(exclude={"redo_of"}).encode())
        names = {name for column in self.columns for name in column if name}
        names.update(name for source in sources for name in source.order)
        for name in sorted(names):
            if name in games:
                h.update(games[name].model_dump_json().encode())
            else:
                require(self.revisions)
                h.update(f"unstarted:{name}".encode())
        return h.hexdigest()

    @classmethod
    def attest(cls, comparison, games, study, *, historical=False):
        differs = [term for term, label in protocol(comparison).items() if label == "differs"]
        if differs and not (historical and set(differs) <= {"configuration", "harness"}):
            raise ValueError("SCORE_COMPARISON_PROTOCOL_DIFFERS: " + ", ".join(differs))
        if historical:
            # The receipt still binds every selected record. Readers derive the
            # differences from those records, including for older mixed panels.
            native = {g.harness.native_fingerprint if g and g.harness else None
                      for column in comparison.columns for g in column}
            if None in native or len(native) != 1:
                raise ValueError("SCORE_HISTORY_REQUIRES_COMPLETE_NATIVE_MATCH")
        record = cls(sources=[v.key for v in comparison.sources], study=study,
                     study_effort=comparison.variants[0].effort if study else None,
                     revisions=comparison.revisions,
                     columns=[[g.game_id if g else None for g in column]
                              for column in comparison.columns])
        record.digest = record.fingerprint(comparison.sources, games)
        return record


def receipt(ledger):
    """The controller's published receipt, once its file passes the owner and mode checks and
    it parses, or None when nothing is published. A file that fails either check raises."""
    try:
        data = read_private(ledger.root / "score-comparison.json", "SCORE_COMPARISON_MISMATCH")
    except FileNotFoundError:
        return None
    return Published.model_validate_json(data)


def unpublished(ledger, key):
    """Refuse a redo of the run `key` while the published comparison draws on it. A redo
    joins the run it redoes, and the receipt hashes each source run, so it would silently
    invalidate the receipt. Changing a published comparison is a re-publication of its own,
    so a source refuses, as does a receipt that can't be read. Its caller holds the ledger
    lock when it admits the redo, so no publication can come between the check and the
    write."""
    try:
        proof = receipt(ledger)
    except (OSError, ValueError) as error:
        raise ValueError("REDO_PUBLISHED_UNREADABLE") from error
    if proof is not None and key in proof.sources:
        raise ValueError("REDO_SOURCE_PUBLISHED")


def published(ledger, history, games, archive):
    """Dashboard only. Check the controller's receipt against the current ledger, without
    opening the private root. The score reader still checks every result and soul policy."""
    proof = receipt(ledger)
    require(proof is not None)
    visible = {v.key: v for v, hidden in history if not hidden}
    sources = [visible[name] for name in proof.sources]
    require(proof.digest == proof.fingerprint(sources, games))
    variants = [v.variants[0] for v in sources]
    columns = [[games[name] if name else None for name in column] for column in proof.columns]
    require(len(columns) == len(variants) + int(proof.study is not None)
            and all(len(c) == len(sources[0].order) for c in columns))
    manual = {name for v in visible.values() if not v.variants for name in v.order}
    for v, column in zip(sources, columns[-len(sources):], strict=True):
        allowed = set(v.order) | {game for attempts in chains(v).values() for game in attempts} | manual
        require(all(game.game_id in allowed if game else v.key in proof.revisions for game in column))
    if proof.study:
        require(proof.study in archive.studies and proof.study_effort)
        study = []
        for game in columns[0]:
            run = game.model_run.model_copy(update={"reasoning_effort": proof.study_effort})
            summary = game.seeded_summary.model_copy(update={"evidence": "native"})
            study.append(game.model_copy(update={"model_run": run, "seeded_summary": summary}))
        columns[0] = study
        variants.insert(0, variants[0].model_copy(update={"agent": study[0].model_run.agent,
                                                         "effort": proof.study_effort}))
    return Comparison(sources, variants, columns, proof.revisions)

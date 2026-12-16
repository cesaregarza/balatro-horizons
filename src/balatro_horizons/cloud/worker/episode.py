"""The play job's own stages: install the selected certificate where the run gate reads it,
check a model run's link to its proxy, run one harness episode, then pack the episode's
store for the controller.

The episode is `bh run` with the job's config, the smoke config unless it names another,
and its agent. The heuristic builds no model client and reads no key. A model run's agent
runs paid with the job's caps, with the run's token where the key would be, and reaches
its provider only through the socket its tunnel forwards to the controller's proxy, which
holds the key. Root alone can open that socket, so the game's run user can't. An ordinary
episode runs with neither calibration nor a seed file, so the run gate holds and the seed is
fresh.

A seeded episode plays the one seed the controller pushed, slot 0 of a root-only file
beside the worker, never in an argument list. `bh run` checks the engine started exactly
that seed before the agent sees the game, and writes the boundary file before the game's
first action; each failure exits with its own status, which ends the run under its own
name. Its reasons are closed as the check job's are, and once its store is packed, the
check job's cleanup deletes everything the seed reached here, the store included.

The worker loads this file by its path for a play job, beside the stages both jobs share,
and hands it the worker, the worker's module and those stages. It uses only the standard
library and imports nothing from the controller's package.
"""

import json
import os
import re
import stat
import time

CERTIFICATE_NAME = "certificate.json"
# Where the run gate reads the certificate, under the harness.
INSTALLED = "private/capability-certificate.json"
# A model run's token and the tunnel's socket, beside the worker, as the controller names
# them.
TOKEN_NAME = "model-token"
SOCKET_NAME = "model.sock"
TOKEN = re.compile(r"[0-9a-f]{64}")
# A seeded episode's seed, as the controller pushes it, and `bh run`'s two exits of its own.
SEED_NAME = "seed.json"
SEEDED_EXITS = {80: "seed_not_applied", 81: "boundary_unwritable"}
# `bh run`'s exit when the config it plays lost the job's pair; the dispatch check's name too.
NOT_APPLIED = "configuration_not_applied"
PAIR_EXIT = 82
# The harness's catalog of decks and stakes, as `bh run` reads it.
CATALOG = "src/balatro_horizons/run_options.json"
# A seeded episode's own fixed messages, beside the check job's.
SEEDED_REASONS = (r"seed_not_applied", r"boundary_unwritable", NOT_APPLIED,
                  r"catalog unreadable", r"bh run exit \d{1,3}",
                  r"model (socket missing|socket not a socket|socket owner wrong|"
                  r"socket open to others|token missing|token malformed)")
# Only the game's own runtime receives the disposable socket token.
KEY_VARIABLES = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
SOCKET_VARIABLE = "BH_MODEL_PROXY_SOCKET"
# The store's episode folders, and the episode folder's lock, which is never packed.
FOLDERS = ("public_runs", "private_runs")
WRITER_LOCK = ".writer.lock"
# The names the controller's import accepts in a folder, and for an episode.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
EPISODE = re.compile(r"[0-9a-f]{32}")


class PackRefused(Exception):
    """The store is not one episode the controller can import; the message names why."""


class KindStages:
    def __init__(self, worker, base, setup):
        self.worker = worker
        # The worker's module: its failure, its checks and its launch recipe.
        self.base = base
        self.setup = setup
        # Each in the game's own directory, as the controller names them.
        game = worker.layout.game_dir
        self.certificate = game / CERTIFICATE_NAME
        self.store = game / "store"
        self.journal_offset = 0
        self.token_file = game / TOKEN_NAME
        self.socket = game / SOCKET_NAME
        self.seed = game / SEED_NAME
        self.boundary = game / base.BOUNDARY_NAME
        self.token = None
        # How the game process ran, kept privately in the episode; a capture that cannot
        # load costs the game nothing.
        try:
            self.capture = base.load_beside("capture").Capture(worker, base)
        except base.StageFailed:
            self.capture = None

    def stages(self):
        link = (("model_link", self.model_link),) if self.model_run else ()
        return (("certificate", self.install_certificate), *link, ("episode", self.episode))

    @property
    def model_run(self):
        return self.worker.job.agent != self.base.HEURISTIC

    def install_certificate(self):
        """Check the pushed certificate against its descriptor, then install it root-only
        where the run gate reads it, written beside it and renamed into place."""
        job = self.worker.job
        self.base.verify(self.certificate, job.certificate_bytes, job.certificate_sha256)
        install(self.setup.harness / INSTALLED, self.certificate.read_bytes())

    def model_link(self):
        """The tunnel's socket is there, a socket, the worker's own and open to no one
        else; then the pushed token is read."""
        StageFailed = self.base.StageFailed
        try:
            found = os.lstat(self.socket)
        except FileNotFoundError:
            raise StageFailed("model socket missing") from None
        if not stat.S_ISSOCK(found.st_mode):
            raise StageFailed("model socket not a socket")
        if found.st_uid != self.worker.layout.owner:
            raise StageFailed("model socket owner wrong")
        if found.st_mode & 0o077:
            raise StageFailed("model socket open to others")
        if not self.base.regular(self.token_file):
            raise StageFailed("model token missing")
        token = self.token_file.read_text().strip()
        if not TOKEN.fullmatch(token):
            raise StageFailed("model token malformed")
        self.token = token

    @property
    def pair(self):
        job = self.worker.job
        deck = getattr(job, "deck", None)
        return None if deck is None else {"deck": deck, "stake": job.stake}

    @property
    def study(self):
        """A seeded job's policy and run ID, or None: an unchecked game."""
        job = self.worker.job
        policy = getattr(job, "soul_check", None)
        return None if policy is None else {"soul-check": policy, "soul-run-id": job.run_id}

    def episode(self):
        """One episode into a fresh root-only store beside the worker, run as the harness's
        long commands are, with a heartbeat while it runs. A job's pair is checked against
        the harness's catalog first; then its arguments are built, and checked to carry
        exactly the job's pair before `bh run` starts."""
        self.check_catalog()
        self.store.mkdir(mode=0o700)
        if self.capture is not None:
            self.capture.start()
        self.dispatch(*self.arguments())

    def check_catalog(self):
        """A job's deck and stake are both in the catalog the harness's `bh run` reads."""
        if self.pair is None:
            return
        try:
            catalog = json.loads((self.setup.harness / CATALOG).read_text())
            known = self.pair["deck"] in catalog["decks"] and (
                self.pair["stake"] in catalog["stakes"])
        except (OSError, ValueError, KeyError, TypeError):
            raise self.base.StageFailed("catalog unreadable") from None
        if not known:
            raise self.base.StageFailed("bad arguments")

    def arguments(self):
        """`bh run`'s arguments and variables for the job. A model run's adds paid execution
        with its caps, and the token and the socket beside the machine variables."""
        setup, job = self.setup, self.worker.job
        arguments = ["--data-dir", str(self.store), "run",
                     "--config", str(setup.harness / job.config), "--agent", job.agent]
        env = None
        if self.model_run:
            arguments += ["--allow-paid",
                          "--max-episode-cost-usd", repr(job.max_episode_cost_usd),
                          "--max-batch-cost-usd", repr(job.max_batch_cost_usd)]
            if getattr(job, "reasoning_effort", None):
                arguments += ["--reasoning-effort", job.reasoning_effort]
            key = KEY_VARIABLES[getattr(job, "model_provider", None) or "openai"]
            env = {key: self.token, SOCKET_VARIABLE: str(self.socket)}
        if self.worker.seeded:
            if not self.base.regular(self.seed):
                raise self.base.StageFailed("seed file missing")
            arguments += ["--seed-file", str(self.seed), "--slot", "0",
                          "--boundary-file", str(self.boundary)]
        if self.pair is not None:
            arguments += ["--deck", self.pair["deck"], "--stake", self.pair["stake"]]
        if self.worker.seeded and self.study is not None:
            for flag, value in self.study.items():
                arguments += [f"--{flag}", value]
        return arguments, env

    def dispatch(self, arguments, env):
        """Start `bh run` only once its arguments carry exactly the job's pair, or none
        without one: a pair lost on the way plays nothing. `bh run` checks it again against
        the config it plays, and exits with its own status if that lost it."""
        if passed_pair(arguments) != self.pair:
            raise self.base.StageFailed(NOT_APPLIED)
        # Likewise the study's policy and run ID: a game that lost them would play unchecked.
        if passed_flags(arguments, ("soul-check", "soul-run-id")) != self.study:
            raise self.base.StageFailed(NOT_APPLIED)
        code = self.setup.run_bh(*arguments, env=env)
        self.update_actions()
        if code != 0:
            if self.worker.seeded and code in SEEDED_EXITS:
                raise self.base.StageFailed(SEEDED_EXITS[code])
            if self.pair is not None and code == PAIR_EXIT:
                raise self.base.StageFailed(NOT_APPLIED)
            raise self.base.StageFailed(f"bh run exit {code}")

    def update_actions(self):
        """Read new, complete journal lines only. No event content leaves this game."""
        public = self.store / "public_runs"
        try:
            names = listing(public)
            if len(names) != 1 or not EPISODE.fullmatch(names[0]):
                return
            path = public / names[0] / "events.jsonl"
            if path.parent.is_symlink() or not self.base.regular(path):
                return
            with path.open("rb") as stream:
                stream.seek(self.journal_offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break  # The harness may still be writing this event.
                    if b'"action_commit"' in line:
                        event = json.loads(line)
                        if isinstance(event, dict) and event.get("type") == "action_commit":
                            status = self.worker.status
                            status["actions"] = status.get("actions", 0) + 1
                    self.journal_offset = stream.tell()
        except (OSError, ValueError, RecursionError, PackRefused):
            # A progress read must never abort play. Import verifies the final count.
            return

    def closed_reason(self, reason):
        """A seeded episode's reason, closed as the check job's are; any other as it is."""
        if not self.worker.seeded:
            return reason
        return self.base.load_beside("check").closed(reason, SEEDED_REASONS)

    def cleanup(self):
        """The check job's cleanup, with the store as the episode's scratch."""
        return self.base.load_beside("check").clean(self.worker.layout, self.seed, self.store)

    def pack(self):
        """Pack the store's one episode; None once packed, else the check or the error's
        code that stopped it. The episode's own files are packed first and are the result;
        only then may the capture add its diagnostics, before the cleanup deletes what they
        copy, and nothing it does can change that result."""
        try:
            members = self.members()
        except PackRefused as refused:
            return str(refused)
        except OSError as error:
            return self.base.error_code(error)
        began = time.monotonic()
        problem = self.setup.pack(members)
        if problem is None and self.capture is not None and self.capture.began_us is not None:
            self.base.guarded("capture", self.capture.augment, self.store, members,
                              self.setup.evidence, time.monotonic() - began)
        return problem

    def members(self):
        """Each file of the episode's folders but its lock, and its exposure log when it
        has one, with its name in the store. The index and the rest stay behind."""
        episodes = sorted({name for folder in FOLDERS for name in listing(self.store / folder)})
        if not episodes:
            raise PackRefused("no_episode")
        if len(episodes) > 1:
            raise PackRefused("several_episodes")
        (episode,) = episodes
        if not EPISODE.fullmatch(episode):
            raise PackRefused("bad_member_name")
        names = [f"{folder}/{episode}/{name}" for folder in FOLDERS
                 for name in listing(self.store / folder / episode) if name != WRITER_LOCK]
        exposure = f"review/{episode}-exposure.jsonl"
        if os.path.lexists(self.store / exposure):
            names.append(exposure)
        return [self.member(name) for name in names]

    def member(self, name):
        """Only a regular file with a name the import accepts; no link is followed."""
        path = self.store / name
        if not NAME.fullmatch(path.name):
            raise PackRefused("bad_member_name")
        if not self.base.regular(path):
            raise PackRefused("unexpected_entry")
        return path, name


def passed_pair(arguments):
    """The deck and stake `arguments` pass, each once; None when they pass neither, and a
    mark that matches no pair when a flag repeats or comes alone."""
    return passed_flags(arguments, ("deck", "stake"))


def passed_flags(arguments, names):
    """The value each of `names` passes in `arguments`, each once; None when they pass
    none, and a mark that matches no job when a flag repeats or comes alone."""
    found = {name: [arguments[index + 1] for index, argument in enumerate(arguments[:-1])
                    if argument == f"--{name}"] for name in names}
    if not any(found.values()):
        return None
    if any(len(values) != 1 for values in found.values()):
        return {"malformed": True}
    return {name: values[0] for name, values in found.items()}


def listing(folder):
    """The folder's names, sorted, or none when it is missing. A link in its place is
    refused, not followed."""
    if os.path.islink(folder):
        raise PackRefused("unexpected_entry")
    try:
        return sorted(os.listdir(folder))
    except FileNotFoundError:
        return []


def install(path, data):
    """Root-only bytes in place of whatever is at `path`, written beside it and renamed, so
    nothing is written through a link there."""
    partial = path.with_name(path.name + ".part")
    partial.unlink(missing_ok=True)
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    os.replace(partial, path)

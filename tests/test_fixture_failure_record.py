"""The failure record a failed audited fixture leaves, offline.

The package's fake game stands in for the game, failing the call a test names. The shop
reroll's own failure runs the real native session over the real Linux bridge instead,
against the loopback game server of the bridge's tests, so its exceptions are raised as a
live run raises them. Nothing here starts a game, a unit or a command.
"""

import errno
import json
import os
import stat
from collections import Counter
from types import SimpleNamespace

import pytest
from test_linux_bridge import bridge, no_commands, server  # noqa: F401 - shared fakes
from test_native_reorder import state

from balatro_horizons.config import Config
from balatro_horizons.evidence.collect import acceptance, action_table, invalid, orchestrator
from balatro_horizons.evidence.collect.action_rows import ActionRow, require
from balatro_horizons.game.contract import NativeFailure, NativeRejected
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.game.session import NativeGame
from balatro_horizons.storage.journal import Store

KEYS = {
    "schema_version", "case", "episode_id", "observation_id", "phase", "action", "stage",
    "failure_class", "failure_code", "upstream_name", "rpc_method", "context_code",
    "inner_context_code",
}
# Plainly synthetic text, none of which may reach a record.
MESSAGE = "Zq9 synthetic message"
BEARER = "tok_zq9_synthetic_0123456789abcdef"
PATH = "/srv/zq9-synthetic/key.pem"


class Game(FakeGame):
    """The package's fake game, with fixtures. Each keyword names a call that raises the
    exception given for it; a test may add one once the episode has started. It counts its
    calls by name."""

    def __init__(self, **failures):
        super().__init__()
        self.failures, self.closed, self.calls = failures, False, Counter()

    def _call(self, name):
        self.calls[name] += 1
        if name in self.failures:
            raise self.failures[name]

    def wait_ready(self):
        self._call("wait_ready")

    def apply_public_action(self, action, issuer, request_id=None):
        self._call("action")
        super().apply_public_action(action, issuer, request_id)

    def fixture(self, case):
        self._call("fixture")

    def checkpoint(self):
        self._call("checkpoint")
        return {"kind": "synthetic"}

    def terminal_status(self):
        self._call("terminal_status")
        return super().terminal_status()

    def close(self):
        self.closed = True
        self._call("close")


class Sessions:
    """A session factory whose one session hands out the one game."""

    def __init__(self, game):
        self.game = game

    def __call__(self, environment, *, reason):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def new_game(self, environment, seed):
        return self.game


def lost_reply():
    """ACTION_STATUS_UNKNOWN raised while a lost reply's RPC_TRANSPORT_UNKNOWN is handled,
    as the native session raises it for a status check that answers pending."""
    try:
        raise NativeFailure("RPC_TRANSPORT_UNKNOWN")
    except NativeFailure:
        try:
            raise NativeFailure("ACTION_STATUS_UNKNOWN") from None
        except NativeFailure as error:
            return error


def raised_during(context, error):
    """`error`, raised while `context` is handled."""
    try:
        raise context
    except BaseException:
        try:
            raise error
        except BaseException as raised:
            return raised


def no_space(*_args, **_keywords):
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def failed_collection(monkeypatch, root, game):
    """What the functional collection stage raised, run with its evidence under `root` over
    a fake session that hands out `game`."""
    monkeypatch.setattr(acceptance, "ROOT", root)
    monkeypatch.setattr(acceptance, "implementation_fingerprint", lambda: "source")
    monkeypatch.setattr(orchestrator, "implementation_fingerprint", lambda: "source")
    monkeypatch.setattr(orchestrator, "load_config", lambda path: Config())
    monkeypatch.setattr(orchestrator, "_validate_prior_profiles", lambda root, linux: "environment")
    with pytest.raises(NativeFailure) as raised:
        orchestrator.collect(
            from_stage="functional collection", session_factory=Sessions(game), root=root
        )
    return raised.value


def record_in(root):
    """The one failure record, and the episode whose private folder holds it."""
    records = list((root / "data/private_runs").glob("*/failure.json"))
    assert len(records) == 1
    return records[0].parent.name, json.loads(records[0].read_text())


def no_record_in(root):
    return not list((root / "data/private_runs").glob("*/failure.json"))


def summary_in(root):
    (episode,) = (root / "data/public_runs").iterdir()
    return Store(root / "data").summary(episode.name)


def select_blind(audit):
    return {"type": "select_blind", "blind_id": audit.obs.state.revealed_blinds[0].id}


def starting(game):
    return lambda environment, seed: game


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(acceptance, "ROOT", tmp_path)
    monkeypatch.setattr(acceptance, "implementation_fingerprint", lambda: "source")
    return tmp_path


@pytest.mark.parametrize(
    ("collect", "case", "stage", "action", "reason"),
    [
        (acceptance.exercise_shop, "native_action_coverage", "native_action", "skip_blind",
         "NATIVE_FIXTURE_FAILED"),
        (acceptance.exercise_win, "native_win_detection", "native_fixture", "win_setup",
         "NATIVE_FIXTURE_FAILED"),
        (acceptance.exercise_reorder, "native_reorder_boundaries", "native_fixture",
         "reorder_inventory", "NATIVE_REORDER_FAILED"),
        (invalid.collect, "invalid_consumables", "native_action", "select_blind",
         "NATIVE_FIXTURE_FAILED"),
    ],
    ids=["shop", "win", "reorder", "invalid"],
)
def test_each_failed_case_reraises_its_exception_and_records_why(root, collect, case, stage,
                                                                 action, reason):
    error = lost_reply()
    game = Game(action=error, fixture=error)
    with pytest.raises(NativeFailure) as raised:
        collect(Config(), game_factory=starting(game))
    assert raised.value is error
    assert raised.value.__context__.code == "RPC_TRANSPORT_UNKNOWN"
    episode, record = record_in(root)
    assert record == {
        "schema_version": "1.0", "case": case, "episode_id": episode, "observation_id": 0,
        "phase": "BLIND_SELECT", "action": action, "stage": stage,
        "failure_class": "NativeFailure", "failure_code": "ACTION_STATUS_UNKNOWN",
        "upstream_name": None, "rpc_method": None, "context_code": "RPC_TRANSPORT_UNKNOWN",
        "inner_context_code": None,
    }
    assert summary_in(root)["reason"] == reason
    assert game.closed


def test_a_failed_start_reraises_its_exception_and_records_why(root):
    error = lost_reply()

    def game_factory(environment, seed):
        raise error

    with pytest.raises(NativeFailure) as raised:
        acceptance.Audit(Config(), "native_action_coverage", game_factory=game_factory)
    assert raised.value is error
    episode, record = record_in(root)
    # No observation exists yet, and no action is under way.
    assert record == {
        "schema_version": "1.0", "case": "native_action_coverage", "episode_id": episode,
        "observation_id": None, "phase": None, "action": None, "stage": "start",
        "failure_class": "NativeFailure", "failure_code": "ACTION_STATUS_UNKNOWN",
        "upstream_name": None, "rpc_method": None, "context_code": "RPC_TRANSPORT_UNKNOWN",
        "inner_context_code": None,
    }
    # A start writes no terminal.
    assert summary_in(root) is None


@pytest.mark.parametrize("close", [None, OSError(errno.EIO, MESSAGE)], ids=["closes", "fails"])
def test_a_start_that_fails_once_the_game_exists_closes_it_and_keeps_the_exception(root,
                                                                                    close):
    error = NativeFailure("NATIVE_SETTLING_TIMEOUT")
    game = Game(wait_ready=error, **({"close": close} if close else {}))
    with pytest.raises(NativeFailure) as raised:
        acceptance.Audit(Config(), "native_win_detection", game_factory=starting(game))
    assert raised.value is error and game.closed
    episode, record = record_in(root)
    assert record == {
        "schema_version": "1.0", "case": "native_win_detection", "episode_id": episode,
        "observation_id": None, "phase": None, "action": None, "stage": "observe",
        "failure_class": "NativeFailure", "failure_code": "NATIVE_SETTLING_TIMEOUT",
        "upstream_name": None, "rpc_method": None, "context_code": None,
        "inner_context_code": None,
    }
    assert summary_in(root) is None


@pytest.mark.parametrize(
    ("error", "values"),
    [
        (raised_during(OSError(errno.EACCES, MESSAGE, PATH),
                       NativeFailure(BEARER, name=BEARER, raw_message=MESSAGE)),
         ("NativeFailure", "UNLISTED", "UNLISTED", "EACCES")),
        (AssertionError(f"{MESSAGE} at {PATH} with {BEARER}"),
         ("AssertionError", "UNLISTED", None, None)),
        (raised_during(KeyError(BEARER), FileNotFoundError(errno.ENOENT, MESSAGE, PATH)),
         ("OSError", "ENOENT", None, "UNLISTED")),
    ],
    ids=["native", "assertion", "os"],
)
def test_no_message_token_or_path_reaches_the_record(root, error, values):
    with pytest.raises(type(error)) as raised:
        invalid.collect(Config(), game_factory=starting(Game(action=error)))
    assert raised.value is error
    (path,) = (root / "data/private_runs").glob("*/failure.json")
    text = path.read_text()
    assert not any(sentinel in text for sentinel in (MESSAGE, BEARER, PATH, "zq9", "Zq9"))
    record = json.loads(text)
    fields = ("failure_class", "failure_code", "upstream_name", "context_code")
    assert tuple(record[field] for field in fields) == values


@pytest.mark.parametrize(
    "code",
    # A listed code with more after it, and the Windows bridge's code with an errno in it:
    # each list is matched whole, never by pattern or prefix.
    ["ZQ_SYNTHETIC_CODE", "RPC_TRANSPORT_UNKNOWN_SUFFIX", "WINDOWS_BRIDGE_OS_ERROR_5"],
)
def test_a_value_off_its_list_is_recorded_as_unlisted(root, monkeypatch, code):
    error = raised_during(NativeFailure("ZQ_SYNTHETIC_CONTEXT"),
                          NativeFailure(code, name="ZQ_SYNTHETIC_NAME"))
    error.method = "zq_synthetic_method"
    error.__context__.__context__ = NativeFailure("ZQ_SYNTHETIC_INNER")
    game = Game(fixture=error)
    game.phase = "ZQ_SYNTHETIC_PHASE"
    monkeypatch.setattr(acceptance, "run_shop_table",
                        lambda audit: audit.fixture("zq_synthetic_case"))
    with pytest.raises(NativeFailure):
        acceptance.exercise_shop(Config(), game_factory=starting(game))
    _, record = record_in(root)
    fields = ("phase", "action", "failure_code", "upstream_name", "rpc_method", "context_code",
              "inner_context_code")
    assert {field: record[field] for field in fields} == dict.fromkeys(fields, "UNLISTED")
    assert set(record) == KEYS


@pytest.mark.parametrize("failing", ["build", "write"])
def test_a_failed_record_keeps_the_exception_and_still_ends_the_episode(root, monkeypatch,
                                                                        failing):
    if failing == "build":
        monkeypatch.setattr(acceptance, "_code", no_space)
    else:
        write = Store.private_json

        def private_json(store, episode, name, value):
            if name == "failure.json":
                no_space()
            return write(store, episode, name, value)

        monkeypatch.setattr(Store, "private_json", private_json)
    error = lost_reply()
    game = Game(action=error)
    with pytest.raises(NativeFailure) as raised:
        invalid.collect(Config(), game_factory=starting(game))
    assert raised.value is error
    assert no_record_in(root)
    assert summary_in(root)["reason"] == "NATIVE_FIXTURE_FAILED"
    assert game.closed


@pytest.mark.parametrize("failing", ["terminal", "close"])
def test_a_failed_terminal_or_close_keeps_the_exception_and_the_record(root, monkeypatch,
                                                                       failing):
    error = lost_reply()
    if failing == "terminal":
        monkeypatch.setattr(Store, "finish", no_space)
        game = Game(action=error)
    else:
        game = Game(action=error, close=OSError(errno.EIO, MESSAGE))
    with pytest.raises(NativeFailure) as raised:
        invalid.collect(Config(), game_factory=starting(game))
    assert raised.value is error
    _, record = record_in(root)
    assert (record["stage"], record["failure_code"]) == ("native_action", "ACTION_STATUS_UNKNOWN")
    if failing == "terminal":
        assert summary_in(root) is None
    else:
        assert summary_in(root)["reason"] == "NATIVE_FIXTURE_FAILED"
    assert game.closed


def _fixture_check_fails(audit):
    action_table.run_action_table(audit, [ActionRow(
        "select_blind", select_blind,
        expected=lambda _audit, _before: require(False, "CREDIT_FIXTURE_MISMATCH"),
    )])


STEPS = {
    "select": lambda audit: audit.take(select_blind(audit)),
    "cash_out": lambda audit: audit.take({"type": "cash_out"}),
    "fixture": lambda audit: audit.fixture("credit"),
    "capture": lambda audit: audit.capture(),
    "row": _fixture_check_fails,
}
APPENDS = ("action_intent", "action_commit", "evaluator_fixture")
# Each stage, what fails in it, the step that reaches it, and what the record then holds.
STAGE_CASES = [
    ("start", "factory", None, None, "NativeFailure", "ACTION_STATUS_UNKNOWN"),
    ("validate", None, "cash_out", "cash_out", "InvalidAction", "ACTION_NOT_AVAILABLE"),
    ("intent", "action_intent", "select", "select_blind", "OSError", "ENOSPC"),
    ("native_action", "action", "select", "select_blind", "NativeFailure",
     "ACTION_STATUS_UNKNOWN"),
    ("commit", "action_commit", "select", "select_blind", "OSError", "ENOSPC"),
    ("observe", "wait_ready", "select", "select_blind", "NativeFailure", "ACTION_STATUS_UNKNOWN"),
    ("fixture_event", "evaluator_fixture", "fixture", "credit", "OSError", "ENOSPC"),
    ("native_fixture", "fixture", "fixture", "credit", "NativeFailure", "ACTION_STATUS_UNKNOWN"),
    ("checkpoint", "checkpoint", "capture", None, "NativeFailure", "ACTION_STATUS_UNKNOWN"),
    ("expected", None, "row", "select_blind", "AssertionError", "CREDIT_FIXTURE_MISMATCH"),
]


@pytest.mark.parametrize(
    ("stage", "failing", "step", "action", "failure_class", "code"),
    STAGE_CASES,
    ids=[case[0] for case in STAGE_CASES],
)
def test_the_stage_names_the_operation_that_failed(root, monkeypatch, stage, failing, step,
                                                   action, failure_class, code):
    game = Game()
    if failing == "factory":
        def game_factory(environment, seed):
            raise lost_reply()
    else:
        game_factory = starting(game)
    if failing in APPENDS:
        append = Store.append

        def append_unless(store, episode, kind, payload, **keywords):
            if kind == failing:
                no_space()
            return append(store, episode, kind, payload, **keywords)

        monkeypatch.setattr(Store, "append", append_unless)

    def steps(audit):
        if failing in ("action", "wait_ready", "fixture", "checkpoint"):
            game.failures[failing] = lost_reply()
        STEPS[step](audit)

    monkeypatch.setattr(acceptance, "run_shop_table", steps)
    with pytest.raises(Exception):  # noqa: B017 - each case raises its own kind
        acceptance.exercise_shop(Config(), game_factory=game_factory)
    _, record = record_in(root)
    assert (record["stage"], record["action"]) == (stage, action)
    assert (record["failure_class"], record["failure_code"]) == (failure_class, code)


def test_a_row_starts_with_no_action_of_its_own(root, monkeypatch):
    def unbuilt(_audit):
        raise AssertionError("SHOP_INVENTORY_MISMATCH")

    rows = [ActionRow("select_blind", select_blind), ActionRow("discard", unbuilt)]
    monkeypatch.setattr(acceptance, "run_shop_table",
                        lambda audit: action_table.run_action_table(audit, rows))
    with pytest.raises(AssertionError):
        acceptance.exercise_shop(Config(), game_factory=starting(Game()))
    _, record = record_in(root)
    # The first row's action went through. The second row failed while it built its own,
    # so the record names no action, not the first row's.
    assert (record["observation_id"], record["phase"]) == (1, "SELECTING_HAND")
    assert (record["action"], record["stage"]) == (None, "validate")
    assert record["failure_code"] == "SHOP_INVENTORY_MISMATCH"


def no_read(*_args, **_keywords):
    raise OSError(errno.EIO, os.strerror(errno.EIO))


def terminals(monkeypatch):
    """The reason of each terminal the store is asked to write, in order."""
    reasons, finish = [], Store.finish

    def recording(store, episode, summary):
        reasons.append(summary["reason"])
        return finish(store, episode, summary)

    monkeypatch.setattr(Store, "finish", recording)
    return reasons


def test_a_reorder_failure_whose_journal_cannot_be_read_keeps_its_exception(root, monkeypatch):
    error = lost_reply()

    class Unreadable(Game):
        """Once its fixture has failed, the episode's journal cannot be read back."""

        def fixture(self, case):
            monkeypatch.setattr(Store, "summary", no_read)
            super().fixture(case)

    game, reasons = Unreadable(fixture=error), terminals(monkeypatch)
    # Only the failure may come out, never the read's own error.
    with pytest.raises((NativeFailure, OSError)) as raised:
        acceptance.exercise_reorder(Config(), game_factory=starting(game))
    assert raised.value is error
    _, record = record_in(root)
    assert (record["case"], record["stage"], record["failure_code"]) == (
        "native_reorder_boundaries", "native_fixture", "ACTION_STATUS_UNKNOWN")
    # The terminal and the close were each tried once.
    assert reasons == ["NATIVE_REORDER_FAILED"] and game.calls["close"] == 1


class PassingReorder(acceptance.Audit):
    """The reorder case's audit with every fixture and action passing, each leaving the view
    the case checks next. Its start and its finish are the real ones."""

    # The phase each fixture case or action type leaves the game in.
    AFTER = {"reorder_inventory": "BLIND_SELECT", "select_blind": "SELECTING_HAND",
             "play_hand": "ROUND_EVAL", "cash_out": "SHOP", "shop": "SHOP",
             "buy": "SMODS_BOOSTER_OPENED", "skip_pack": "SHOP"}

    def fixture(self, case):
        self.obs = self.view(self.AFTER[case])

    def take(self, action):
        self.obs = self.view(self.AFTER[action["type"]])

    def capture(self):
        pass

    @staticmethod
    def view(phase):
        offer = SimpleNamespace(kind="pack", id="offer-1", acquire_allowed=True)
        state = SimpleNamespace(
            jokers=[None] * 6, revealed_blinds=[SimpleNamespace(id="blind-1")], hand=[],
            resources=SimpleNamespace(money=0), settlement=SimpleNamespace(rows=[]),
            offers=[offer])
        return SimpleNamespace(phase=phase, state=state)


def test_a_failure_once_the_reorder_case_has_ended_writes_no_second_terminal_or_record(
        root, monkeypatch):
    error = OSError(errno.ENOSPC, MESSAGE)

    def report_write(path, value, **options):
        raise error

    # The probe and the swaps have tests of their own, so here they stand aside.
    monkeypatch.setattr(acceptance, "Audit", PassingReorder)
    monkeypatch.setattr(acceptance, "ReorderProbe", lambda audit, report: SimpleNamespace(
        move_negative_joker=lambda phase, checks, *, front: None))
    monkeypatch.setattr(acceptance, "_reorder_one", lambda audit, area, checks, **options: None)
    monkeypatch.setattr(acceptance, "atomic_json", report_write)
    game, reasons = Game(), terminals(monkeypatch)
    game.lock = {"platform": "synthetic"}
    with pytest.raises(OSError) as raised:
        acceptance.exercise_reorder(Config(), game_factory=starting(game))
    assert raised.value is error
    assert reasons == ["NATIVE_FIXTURE_COMPLETE"]
    assert no_record_in(root)


def test_a_terminal_that_fails_once_the_steps_passed_is_recorded_and_kept(root, monkeypatch):
    error = NativeFailure("NATIVE_SETTLING_TIMEOUT")
    game = Game(terminal_status=error, close=OSError(errno.EIO, MESSAGE))
    monkeypatch.setattr(acceptance, "run_shop_table", STEPS["select"])
    with pytest.raises((NativeFailure, OSError)) as raised:
        acceptance.exercise_shop(Config(), game_factory=starting(game))
    assert raised.value is error
    _, record = record_in(root)
    assert (record["stage"], record["action"]) == ("terminal", None)
    assert (record["failure_class"], record["failure_code"]) == (
        "NativeFailure", "NATIVE_SETTLING_TIMEOUT")
    assert (game.calls["terminal_status"], game.calls["close"]) == (1, 1)
    assert summary_in(root) is None


def test_a_terminal_the_store_took_before_it_failed_stays_the_only_one(root, monkeypatch):
    error = OSError(errno.EIO, MESSAGE)
    reindex = Store.reindex

    def unindexed(store, episode):
        # The index cannot take an episode once it has ended.
        if store.summary(episode):
            raise error
        return reindex(store, episode)

    monkeypatch.setattr(Store, "reindex", unindexed)
    monkeypatch.setattr(acceptance, "run_shop_table", STEPS["select"])
    game, reasons = Game(), terminals(monkeypatch)
    with pytest.raises(OSError) as raised:
        acceptance.exercise_shop(Config(), game_factory=starting(game))
    assert raised.value is error
    episode, record = record_in(root)
    assert (record["stage"], record["failure_class"], record["failure_code"]) == (
        "terminal", "OSError", "EIO")
    events = Store(root / "data").events(episode)
    ended = [event["payload"]["reason"] for event in events if event["type"] == "terminal"]
    # The store was asked for its terminal once, and the close was still tried.
    assert ended == reasons == ["NATIVE_FIXTURE_COMPLETE"] and game.calls["close"] == 1


def test_the_record_is_owner_only_whatever_the_umask(root):
    previous = os.umask(0o022)
    try:
        with pytest.raises(NativeFailure):
            invalid.collect(Config(), game_factory=starting(Game(action=lost_reply())))
    finally:
        os.umask(previous)
    (path,) = (root / "data/private_runs").glob("*/failure.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_failed_collection_leaves_its_failure_record(tmp_path, monkeypatch):
    error = lost_reply()
    assert failed_collection(monkeypatch, tmp_path, Game(action=error)) is error
    episode, record = record_in(tmp_path)
    assert record == {
        "schema_version": "1.0", "case": "invalid_consumables", "episode_id": episode,
        "observation_id": 0, "phase": "BLIND_SELECT", "action": "select_blind",
        "stage": "native_action", "failure_class": "NativeFailure",
        "failure_code": "ACTION_STATUS_UNKNOWN", "upstream_name": None, "rpc_method": None,
        "context_code": "RPC_TRANSPORT_UNKNOWN", "inner_context_code": None,
    }


class Refused:
    """A connection to the game's port once nothing listens there, as when its unit is gone."""

    def __init__(self, *_args, **_keywords):
        pass

    def request(self, *_args, **_keywords):
        raise ConnectionRefusedError(errno.ECONNREFUSED, os.strerror(errno.ECONNREFUSED))

    def close(self):
        pass


class Reset(Refused):
    """A connection the kernel took for the game, then reset unread, as when the game dies
    with the request still queued."""

    def request(self, *_args, **_keywords):
        raise ConnectionResetError(errno.ECONNRESET, os.strerror(errno.ECONNRESET))


def shop_like_observation_22(game):
    """The run's observation 22: the shop after the credit fixture, $-5 with a $20 credit
    limit and a $5 reroll, as the launched instance reports it."""
    raw = state("SHOP")
    raw.update(money=-5, round={"reroll_cost": 5})
    raw["bh"] = {**game["bh"], **raw["bh"], "credit_limit": 20}
    return raw


def credit_then_reroll(audit):
    """The shop table's credit fixture and its reroll row, exactly as the table runs them."""
    steps = action_table._shop_sequence()
    credit = next(step for step in steps if step.kind == "fixture" and step.value == "credit")
    reroll = next(step for step in steps
                  if step.kind == "row" and step.value.name == "reroll_shop")
    for step in (credit, reroll):
        action_table._run_shop_step(audit, step)


# A rejection as the pinned server sends one: the message on top, the name under data, and
# the name's number.
NOT_ALLOWED = {"code": -32003, "message": MESSAGE, "data": {"name": "NOT_ALLOWED"}}


@pytest.mark.parametrize(
    ("case", "failure_class", "code", "name", "method", "context", "inner"),
    [
        # The reroll's reply is lost, and the server answers the status check with an error.
        # The lost reply's own context is a close with no errno, which no list holds.
        ("status_check_refused", "NativeFailure", "RPC_TRANSPORT_UNKNOWN", None,
         "bh_request_status", "RPC_TRANSPORT_UNKNOWN", "UNLISTED"),
        # The reroll's reply is lost, and the status check answers pending. The session
        # raises that itself, so no request names it.
        ("status_check_pending", "NativeFailure", "ACTION_STATUS_UNKNOWN", None, None,
         "RPC_TRANSPORT_UNKNOWN", "UNLISTED"),
        # The game rejects the reroll in its reply.
        ("rejected_at_once", "NativeRejected", "NATIVE_ACTION_REJECTED", "NOT_ALLOWED",
         "reroll", None, None),
        # The reroll's reply is lost, and nothing listens for the status check. The context
        # is then the socket's refusal: a lost reply reads by how the status check failed,
        # so the context narrows the cause and never names it. The inner context is the
        # lost reply.
        ("game_unit_gone", "NativeFailure", "RPC_TRANSPORT_UNKNOWN", None,
         "bh_request_status", "ECONNREFUSED", "RPC_TRANSPORT_UNKNOWN"),
        # The reroll is answered, and the readiness poll after it is reset unread: the
        # request that failed is the poll, with nothing lost before it.
        ("readiness_poll_reset", "NativeFailure", "RPC_TRANSPORT_UNKNOWN", None,
         "bh_inspect", "ECONNRESET", None),
    ],
    ids=["status_check_refused", "status_check_pending", "rejected_at_once", "game_unit_gone",
         "readiness_poll_reset"],
)
def test_the_shop_reroll_failure_offline(
    root, monkeypatch, bridge, server,  # noqa: F811 - the bridge's shared fakes
    case, failure_class, code, name, method, context, inner,
):
    bridge.calibration = True
    bridge.launch()
    server.game = shop_like_observation_22(server.game)
    game = NativeGame(bridge.env, "SEED", calibration=True, launch=False, bridge=bridge)
    game.checkpoint = lambda: {"kind": "native"}

    def reply(request):
        method = request["method"]
        if method == "reroll" and case == "readiness_poll_reset":
            bridge.connect = Reset
            return server.answer(request)
        if method == "reroll" and case == "rejected_at_once":
            return {"jsonrpc": "2.0", "id": request["id"], "error": NOT_ALLOWED}
        if method == "reroll":
            if case == "game_unit_gone":
                bridge.connect = Refused
            return "close"
        if method == "bh_request_status" and case == "status_check_refused":
            return 503
        if method == "bh_request_status":
            return {"jsonrpc": "2.0", "id": request["id"], "result": {"status": "pending"}}
        return server.answer(request)

    server.reply = reply
    monkeypatch.setattr(acceptance, "run_shop_table", credit_then_reroll)
    with pytest.raises((NativeFailure, NativeRejected)) as raised:
        acceptance.exercise_shop(Config(), game_factory=starting(game))
    error = raised.value
    assert (type(error).__name__, error.code, error.name) == (failure_class, code, name)
    episode, record = record_in(root)
    events = Store(root / "data").events(episode)
    # The journal ends with the reroll's intent, never its commit, then the terminal.
    assert [event["type"] for event in events] == [
        "observation", "evaluator_fixture", "observation", "action_intent", "terminal",
    ]
    assert events[1]["payload"] == {"case": "credit"}
    assert events[3]["payload"]["action"]["type"] == "reroll_shop"
    assert events[4]["payload"]["reason"] == "NATIVE_FIXTURE_FAILED"
    assert record == {
        "schema_version": "1.0", "case": "native_action_coverage", "episode_id": episode,
        "observation_id": 1, "phase": "SHOP", "action": "reroll_shop", "stage": "native_action",
        "failure_class": failure_class, "failure_code": code, "upstream_name": name,
        "rpc_method": method, "context_code": context, "inner_context_code": inner,
    }

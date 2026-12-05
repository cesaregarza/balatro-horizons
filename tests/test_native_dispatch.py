"""Offline characterization of authentication, replay, and settlement dispatch."""

import pytest
from native_dispatch_harness import NativeHarness, assert_error_unchanged


@pytest.fixture
def harness():
    return NativeHarness()


def test_authentication_rejects_wrong_token_and_strips_valid_token(harness):
    assert_error_unchanged(harness, "UNAUTHORIZED", "select", token="wrong-token")
    assert harness.eval("upstream_count()") == 0

    assert harness.request("select", request_id=2) is None
    assert harness.eval("upstream_count()") == 1
    assert harness.globals.upstream_requests[1].params["_bh_token"] is None


def test_method_allowlist_rejects_unknown_method_without_mutating_game(harness):
    assert_error_unchanged(harness, "METHOD_FORBIDDEN", "private_debug")
    assert harness.eval("upstream_count()") == 0


@pytest.mark.parametrize("method", ["save", "load"])
def test_checkpoint_path_guard_rejects_outside_paths(harness, method):
    assert_error_unchanged(harness, "PATH_FORBIDDEN", method, {"path": "/tmp/save.jkr"})
    assert harness.eval("upstream_count()") == 0


@pytest.mark.parametrize(
    "method,params",
    [
        ("bh_inspect", {}),
        ("bh_request_status", {"request_id": "missing"}),
        ("bh_rules", {}),
    ],
)
def test_reads_never_enter_the_ledger_or_set_busy(harness, method, params):
    before = harness.snapshot()
    assert harness.request(method, params, request_id=10) is not None
    assert harness.snapshot() == before
    assert harness.status(10).status == "unknown"

    harness.globals.auto_respond = False
    assert harness.request("select", {"blind": "Small"}, request_id=11) is None
    assert harness.status(11).status == "pending"


def test_write_while_another_write_is_pending_returns_busy(harness):
    harness.globals.auto_respond = False
    assert harness.request("select", {"blind": "Small"}, request_id=1) is None
    assert_error_unchanged(harness, "BUSY", "select", {"blind": "Big"}, request_id=2)
    assert harness.eval("upstream_count()") == 1


def test_committed_replay_uses_recorded_response_without_clearing_current_busy(harness):
    harness.execute("next_response={accepted='first'}")
    assert harness.request("select", {"blind": "Small"}, request_id=1) is None
    harness.advance(40)
    first = harness.globals.responses[harness.eval("response_count()")]
    assert first.accepted == "first"

    harness.globals.auto_respond = False
    assert harness.request("select", {"blind": "Big"}, request_id=2) is None
    forwarded = harness.eval("upstream_count()")
    replay = harness.request("select", {"blind": "Small"}, request_id=1)
    assert replay.accepted == "first"
    assert harness.eval("upstream_count()") == forwarded
    assert_error_unchanged(harness, "BUSY", "select", {"blind": "Boss"}, request_id=3)


def test_reused_request_id_with_different_intent_is_rejected(harness):
    harness.request("select", {"blind": "Small"}, request_id=1)
    assert_error_unchanged(
        harness,
        "REQUEST_ID_REUSED",
        "select",
        {"blind": "Big"},
        request_id=1,
    )


def test_replay_of_pending_request_reports_unknown_action_status(harness):
    harness.globals.auto_respond = False
    assert harness.request("select", {"blind": "Small"}, request_id=1) is None
    assert_error_unchanged(
        harness,
        "ACTION_STATUS_UNKNOWN",
        "select",
        {"blind": "Small"},
        request_id=1,
    )


def test_read_while_write_is_pending_does_not_clobber_pending_record(harness):
    harness.globals.auto_respond = False
    assert harness.request("select", {"blind": "Small"}, request_id=1) is None
    harness.globals.auto_respond = True
    assert harness.request("bh_inspect", request_id=2) is not None
    assert harness.status(1).status == "pending"
    assert_error_unchanged(harness, "BUSY", "select", {"blind": "Big"}, request_id=3)


def test_start_from_menu_runs_calibration_reset_once(harness):
    harness.execute("G.STATE=G.STATES.MENU; auto_respond=false")
    assert harness.request("start", request_id=1) is None
    assert harness.globals.reset_calls == 1
    assert harness.request("start", request_id=1).message == "ACTION_STATUS_UNKNOWN"
    assert harness.globals.reset_calls == 1


def test_send_response_records_outcome_persists_and_releases_writer(harness):
    harness.execute("next_response={ok=true}")
    assert harness.request("select", request_id=1) is None
    harness.advance(40)
    assert harness.globals.responses[harness.eval("response_count()")].ok is True
    committed = harness.status(1)
    assert committed.status == "committed" and committed.response.ok is True

    harness.execute("next_response={message='UPSTREAM_REJECTED'}")
    assert harness.request("select", request_id=2).message == "UPSTREAM_REJECTED"
    rejected = harness.status(2)
    assert rejected.status == "rejected"
    assert rejected.response.message == "UPSTREAM_REJECTED"
    assert harness.globals.persist_count == 4

    harness.globals.auto_respond = False
    assert harness.request("select", request_id=3) is None
    assert harness.status(3).status == "pending"


def test_current_error_name_classification_is_pinned_for_issue_8():
    # Issue #8 changes definite infrastructure errors away from NOT_ALLOWED.
    pending = NativeHarness()
    pending.globals.auto_respond = False
    pending.request("select", request_id=1)
    unknown = pending.request("select", request_id=1)

    busy = NativeHarness()
    busy.globals.auto_respond = False
    busy.request("select", request_id=1)
    busy_response = busy.request("select", request_id=2)

    not_ready = NativeHarness()
    not_ready.execute("G.STATE_COMPLETE=false")
    unavailable = not_ready.request("bh_action", {"action": "skip_pack"})

    assert unknown.message == "ACTION_STATUS_UNKNOWN"
    assert busy_response.message == "BUSY"
    assert unavailable.message == "NOT_READY"
    assert {unknown.name, busy_response.name, unavailable.name} == {"INFRASTRUCTURE_NAME"}


LEDGER = "/isolated-runtime/request-ledger.json"
TEMP = LEDGER + ".tmp"
PREVIOUS = LEDGER + ".prev"
WRITE_STEPS = ["encode", "open", "write", "flush", "close", "replace"]


def _commit(harness, request_id, blind="Small"):
    assert harness.request("select", {"blind": blind}, request_id=request_id) is None
    harness.advance(40)
    assert harness.status(request_id).status == "committed"


def _plant_fault(harness, step):
    if step == "encode":
        harness.execute("encode_fault = ledger_value")
    elif step == "replace":
        harness.execute("fs_fault = function(step) return step == 'rename' end")
    else:
        harness.execute(f"fs_fault = function(step) return step == '{step}' end")


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_failed_ledger_write_keeps_last_file_and_still_replies(harness, step):
    _commit(harness, 1)
    last_good = harness.globals.files[LEDGER]
    assert '"1"' in last_good
    _plant_fault(harness, step)
    harness.execute("next_response={accepted='second'}")
    upstream = harness.eval("upstream_count()")

    ran, response = harness.request_quietly("select", {"blind": "Big"}, request_id=2)
    assert ran and response is None
    assert harness.advance_quietly(40)

    assert harness.globals.responses[harness.eval("response_count()")].accepted == "second"
    assert harness.eval("upstream_count()") == upstream + 1
    assert harness.status(2).status == "committed"
    assert harness.globals.files[LEDGER] == last_good
    assert harness.globals.files[TEMP] is None
    assert harness.globals.warnings[1] == f"BH.LEDGER :: request ledger write failed: {step}"
    assert harness.request("bh_inspect", request_id=3).bh.busy is False


@pytest.mark.parametrize("step", WRITE_STEPS)
def test_failed_ledger_write_never_turns_pending_or_unknown_into_committed(harness, step):
    _commit(harness, 1)
    last_good = harness.globals.files[LEDGER]
    _plant_fault(harness, step)

    ran, response = harness.request_quietly("select", {"blind": "Big"}, request_id=2)
    assert ran and response is None
    assert harness.status(2).status == "pending"
    harness.execute("G.STATE_COMPLETE=false")
    assert harness.advance_quietly(1800)

    assert harness.globals.responses[harness.eval("response_count()")].message == (
        "ACTION_STATUS_UNKNOWN"
    )
    assert harness.status(2).status == "unknown"
    assert harness.globals.files[LEDGER] == last_good
    upstream = harness.eval("upstream_count()")
    ran, replay = harness.request_quietly("select", {"blind": "Big"}, request_id=2)
    assert ran and replay.message == "ACTION_STATUS_UNKNOWN"
    assert harness.eval("upstream_count()") == upstream


def _watch_for_a_complete_copy(harness):
    harness.execute(
        """
        gaps = 0
        local function complete(text) return text ~= nil and text:sub(-1) == '}' end
        fs_watch = function()
          local ledger = '/isolated-runtime/request-ledger.json'
          if not complete(files[ledger]) and not complete(files[ledger .. '.prev']) then
            gaps = gaps + 1
          end
        end
        """
    )


@pytest.mark.parametrize("replaces", [False, True])
def test_ledger_write_always_leaves_a_complete_copy(harness, replaces):
    harness.globals.rename_replaces = replaces
    _commit(harness, 1)
    _watch_for_a_complete_copy(harness)
    for request_id in (2, 3):
        _commit(harness, request_id, blind=f"blind-{request_id}")

    assert harness.globals.gaps == 0
    assert '"3"' in harness.globals.files[LEDGER]
    assert harness.globals.files[TEMP] is None
    assert harness.globals.files[PREVIOUS] is None


def test_refused_second_rename_moves_the_old_file_back(harness):
    _commit(harness, 1)
    last_good = harness.globals.files[LEDGER]
    # The Windows C runtime refuses the first rename, as the file exists; the bridge
    # then fails the rename that would put the new file in place.
    harness.execute(
        "fs_fault = function(step, source, target) "
        "return step == 'rename' and source:match('%.tmp$') ~= nil end"
    )
    _commit(harness, 2, blind="Big")

    assert harness.globals.files[LEDGER] == last_good
    assert harness.globals.files[PREVIOUS] is None
    assert harness.globals.files[TEMP] is None


def test_a_refused_rename_without_a_ledger_file_leaves_the_previous_copy(harness):
    # A stop between the two renames left only the previous copy. The next write's rename
    # is then refused for a cause other than an existing target.
    previous = '{"planted-previous-copy":"committed"}'
    harness.globals.files[PREVIOUS] = previous
    harness.execute(
        "fs_fault = function(step, source) "
        "return step == 'rename' and source:match('%.tmp$') ~= nil end"
    )
    ran, response = harness.request_quietly("select", {"blind": "Small"}, request_id=1)
    assert ran and response is None

    assert harness.globals.files[PREVIOUS] == previous
    assert harness.globals.files[LEDGER] is None
    assert harness.globals.files[TEMP] is None


def test_replay_and_status_give_the_reply_as_sent_not_live_game_state(harness):
    harness.execute("next_response={accepted='first', profile=G.PROFILES[1]}")
    _commit(harness, 1)
    harness.execute("G.PROFILES[1].name='changed-later'")

    assert harness.status(1).response.profile.name == "test-profile"
    upstream = harness.eval("upstream_count()")
    replay = harness.request("select", {"blind": "Small"}, request_id=1)
    assert replay.accepted == "first" and replay.profile.name == "test-profile"
    assert harness.eval("upstream_count()") == upstream


def test_reply_that_cannot_be_encoded_is_never_replayed(harness):
    harness.execute(
        "next_response={unencodable=true}; "
        "encode_fault = function(value) return type(value) == 'table' "
        "and value.unencodable == true end"
    )
    _commit(harness, 1)
    assert harness.status(1).response is None

    upstream = harness.eval("upstream_count()")
    replay = harness.request("select", {"blind": "Small"}, request_id=1)
    assert replay.message == "ACTION_STATUS_UNKNOWN"
    assert harness.eval("upstream_count()") == upstream


def test_every_admitted_id_stays_and_replays_without_running_again(harness):
    harness.execute("next_response={accepted='first'}")
    _commit(harness, "first")
    harness.execute("next_response={ok=true}")
    for request_id in range(200):
        _commit(harness, request_id, blind=f"blind-{request_id}")

    upstream = harness.eval("upstream_count()")
    replay = harness.request("select", {"blind": "Small"}, request_id="first")
    assert replay.accepted == "first"
    assert harness.eval("upstream_count()") == upstream
    assert harness.status("first").status == "committed"


def test_ledger_write_cost_does_not_grow_with_earlier_replies(harness):
    harness.execute("next_response={body=string.rep('reply-body ', 200)}")

    def encoded_for(request_id):
        before = harness.globals.encoded_bytes
        _commit(harness, request_id, blind=f"blind-{request_id}")
        return harness.globals.encoded_bytes - before

    first = encoded_for(1)
    for request_id in range(2, 40):
        encoded_for(request_id)
    assert encoded_for(40) <= first + 64
    ledger = harness.globals.files[LEDGER]
    assert "reply-body" not in ledger and "reply_bytes" in ledger

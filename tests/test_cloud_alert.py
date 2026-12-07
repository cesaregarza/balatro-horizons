"""`bh cloud alert`: one message for each change in the alerts status shows, a reminder a day
later, one all-clear when they end, and nothing in a message but codes and IDs. The URL and
the token reach no output and no log record."""

import json
import logging
import shutil
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cloud_support import Cloud

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud import alert
from balatro_horizons.cloud.alert import AlertsSent, decide
from balatro_horizons.cloud.launch.identity import mint_identity
from balatro_horizons.cloud.ledger import RunRecord

# Opaque stand-ins. The URL names no host that resolves, and neither may appear in output.
URL = "https://opaque-alert-url"
TOKEN = "opaque-alert-token"
DAY = 24 * 3600
LOGGERS = ("httpx", "httpcore")


class Phone:
    """The notification service as the alert's HTTP client meets it: each request kept and
    answered with `status`, or failed with `error`, and the loggers' levels while it is."""

    def __init__(self):
        self.requests, self.levels, self.status, self.error = [], [], 200, None

    def handle(self, request):
        self.levels.append([logging.getLogger(name).getEffectiveLevel() for name in LOGGERS])
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status)

    def bodies(self):
        return [request.content.decode() for request in self.requests]


class AlertTimer:
    """What the alert's timer runs against: a data directory with a minted ledger, the
    controller's settings file, the two variables, and the phone. Each pass reads the fake
    clock."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.data = tmp_path / "data"
        self.cloud = Cloud(self.data / "cloud")
        self.settings_path = tmp_path / "cloud.yaml"
        self.settings_path.write_text(json.dumps(self.cloud.settings.model_dump()))
        self.ledger_id = mint_identity(self.cloud.root, self.cloud.settings.controller_id,
                                       self.cloud.clock()).ledger_id
        self.phone = Phone()
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                            lambda transport, request: self.phone.handle(request))
        monkeypatch.setattr(cloud_cli, "utc_now", self.cloud.clock)
        monkeypatch.setenv(alert.URL_VARIABLE, URL)
        monkeypatch.setenv(alert.TOKEN_VARIABLE, TOKEN)
        self.capsys, self.printed = capsys, ""

    @property
    def state_path(self):
        return self.cloud.root / alert.STATE_NAME

    def run(self, ledger_id=None, settings=True):
        """One pass: its exit status and the result it printed."""
        self.capsys.readouterr()
        config = ["--cloud-config", str(self.settings_path)] if settings else []
        try:
            code = main(["cloud", "alert", "--data-dir", str(self.data), *config,
                         "--ledger-id", ledger_id or self.ledger_id])
        except SystemExit as stop:
            code = stop.code
        out, err = self.capsys.readouterr()
        self.printed = out + err
        return code, json.loads(out) if out else None

    def overdue(self, run_id="r1", droplets=()):
        """A run left mid-teardown an hour past its deadline, holding `droplets`."""
        now = self.cloud.clock()
        record = RunRecord(run_id=run_id, state="tearing_down",
                           created_at=now - timedelta(hours=3), deadline=now - timedelta(hours=1),
                           reserved_usd=self.cloud.settings.worst_case_usd)
        for droplet in droplets:
            record.remember(droplet)
        record.move("tearing_down", now, "deadline")
        self.cloud.ledger.save(record)
        return record

    def end(self, run_id="r1"):
        """The run as a verified teardown leaves it."""
        record = self.cloud.ledger.get(run_id)
        record.verified_at, record.settled_usd = self.cloud.clock(), 0.0
        record.move("torn_down", self.cloud.clock(), "deadline")
        self.cloud.ledger.save(record)


@pytest.fixture
def timer(tmp_path, monkeypatch, capsys):
    return AlertTimer(tmp_path, monkeypatch, capsys)


NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
ONE = {"RUN_OVERDUE:r1": "RUN_OVERDUE: run r1"}
ALERT = "Balatro cloud: 1 alert\nRUN_OVERDUE: run r1"
REMINDER = "Balatro cloud: 1 alert, still active after 24 hours\nRUN_OVERDUE: run r1"
CLEAR = "Balatro cloud: all clear."


def sent(keys, seconds_ago):
    return AlertsSent(keys=keys, sent_at=NOW - timedelta(seconds=seconds_ago))


@pytest.mark.parametrize(("last", "lines", "expected"), [
    # Nothing recorded: the alerts as they stand, even none.
    (None, {}, CLEAR),
    (None, ONE, ALERT),
    # A change, either way.
    (sent([], 60), ONE, ALERT),
    (sent(["RUN_OVERDUE:r1"], 60), {}, CLEAR),
    (sent(["RUN_OVERDUE:r1"], 60), ONE | {"INVENTORY_UNVERIFIED": "INVENTORY_UNVERIFIED"},
     "Balatro cloud: 2 alerts\nINVENTORY_UNVERIFIED\nRUN_OVERDUE: run r1"),
    # The same alerts: again only a day after the last message; an all-clear never again.
    (sent(["RUN_OVERDUE:r1"], 60), ONE, None),
    (sent(["RUN_OVERDUE:r1"], DAY - 1), ONE, None),
    (sent(["RUN_OVERDUE:r1"], DAY), ONE, REMINDER),
    (sent([], 2 * DAY), {}, None),
])
def test_decide(last, lines, expected):
    assert decide(last, lines, NOW) == expected


def test_a_first_pass_with_nothing_recorded_posts_one_all_clear(timer):
    assert timer.run() == (0, {"alert": "SENT", "keys": []})
    assert timer.run() == (0, {"alert": "NOT_DUE", "keys": []})
    assert timer.phone.bodies() == [CLEAR]


def test_one_message_for_each_change_in_the_alerts(timer):
    timer.overdue("r1")
    timer.run()
    timer.run()
    timer.overdue("r2")
    timer.run()
    timer.end("r1")
    timer.run()
    timer.run()
    assert timer.phone.bodies() == [
        ALERT, "Balatro cloud: 2 alerts\nRUN_OVERDUE: run r1\nRUN_OVERDUE: run r2",
        "Balatro cloud: 1 alert\nRUN_OVERDUE: run r2"]


def test_one_all_clear_when_the_alerts_end(timer):
    timer.overdue()
    timer.cloud.ledger.save_inventory(False, timer.cloud.clock())
    timer.run()
    timer.end()
    timer.cloud.ledger.save_inventory(True, timer.cloud.clock())
    for _ in range(3):
        timer.run()
    timer.cloud.clock.advance(2 * DAY)
    assert timer.run() == (0, {"alert": "NOT_DUE", "keys": []})
    assert timer.phone.bodies() == [
        "Balatro cloud: 2 alerts\nINVENTORY_UNVERIFIED\nRUN_OVERDUE: run r1", CLEAR]


def test_the_same_alerts_are_posted_again_a_day_after_the_last_message_and_not_before(timer):
    timer.overdue()
    timer.run()
    for seconds, result in ((DAY - 1, "NOT_DUE"), (1, "SENT"), (DAY - 1, "NOT_DUE")):
        timer.cloud.clock.advance(seconds)
        assert timer.run() == (0, {"alert": result, "keys": ["RUN_OVERDUE:r1"]})
    assert timer.phone.bodies() == [ALERT, REMINDER]


def test_a_droplet_learned_later_is_no_change_and_shows_on_the_reminder(timer):
    record = timer.overdue()
    timer.run()
    record.remember(7)
    timer.cloud.ledger.save(record)
    assert timer.run() == (0, {"alert": "NOT_DUE", "keys": ["RUN_OVERDUE:r1"]})
    timer.cloud.clock.advance(DAY)
    timer.run()
    assert timer.phone.bodies() == [ALERT, REMINDER + ", Droplet 7"]


def test_each_line_names_the_code_then_the_run_and_its_droplets_or_the_droplet(timer):
    timer.overdue("r1", droplets=[41, 7])
    timer.overdue("r2")
    held = timer.overdue("r3", droplets=[5])
    held.move("create_unresolved", timer.cloud.clock())
    timer.cloud.ledger.save(held)
    timer.cloud.ledger.note_unmatched(4242, timer.cloud.clock())
    timer.cloud.ledger.save_inventory(False, timer.cloud.clock())
    assert timer.run()[0] == 0
    # Codes and IDs only: no path, no settings value, no time and no count of minutes.
    assert timer.phone.bodies() == ["\n".join([
        "Balatro cloud: 5 alerts", "CREATE_UNRESOLVED: run r3, Droplet 5", "INVENTORY_UNVERIFIED",
        "RUN_OVERDUE: run r1, Droplets 7, 41", "RUN_OVERDUE: run r2",
        "UNMATCHED_DROPLET: Droplet 4242"])]


@pytest.mark.parametrize("failure", ["rejected", "unreachable"])
def test_a_failed_post_leaves_the_record_and_the_next_pass_posts_again(timer, failure):
    timer.run()
    recorded = timer.state_path.read_bytes()
    timer.overdue()
    if failure == "rejected":
        timer.phone.status = 500
        expected = {"error": "ALERT_SEND_REJECTED", "status": 500}
    else:
        timer.phone.error = httpx.ConnectError("unreachable")
        expected = {"error": "ALERT_SEND_FAILED"}
    assert timer.run() == (1, expected | {"keys": ["RUN_OVERDUE:r1"]})
    assert timer.state_path.read_bytes() == recorded
    timer.phone.status, timer.phone.error = 200, None
    assert timer.run() == (0, {"alert": "SENT", "keys": ["RUN_OVERDUE:r1"]})
    assert timer.phone.bodies() == [CLEAR, ALERT, ALERT]


def test_a_record_that_cant_be_written_after_a_post_exits_1_and_posts_again(timer,
                                                                             monkeypatch):
    def unwritable(path, value, **options):
        raise OSError("no space left on device")

    monkeypatch.setattr(alert, "durable_json", unwritable)
    for _ in range(2):
        assert timer.run() == (1, {"alert": "SENT", "error": "ALERT_STATE_UNWRITTEN",
                                   "keys": []})
    assert timer.phone.bodies() == [CLEAR, CLEAR]


@pytest.mark.parametrize(("damage", "code"), [
    ("unbound", "CLOUD_SETTINGS_UNBOUND"), ("settings", "CLOUD_SETTINGS_INVALID"),
    ("record", "CLOUD_LEDGER_UNREADABLE")])
def test_a_report_that_cant_be_built_is_posted_as_its_code(timer, damage, code):
    timer.overdue()
    if damage == "settings":
        timer.settings_path.write_text("controller_id: [")
    if damage == "record":
        (timer.cloud.root / "runs" / "r1.json").write_text("{not json")
    assert timer.run(settings=damage != "unbound") == (0, {"alert": "SENT", "keys": [code]})
    assert timer.phone.bodies() == [f"Balatro cloud: 1 alert\n{code}"]


@pytest.mark.parametrize("identity", ["another", "missing", "copied", "controller"])
def test_alerts_from_any_other_ledger_are_posted_as_the_mismatch_alone(timer, tmp_path,
                                                                       identity):
    timer.overdue()
    ledger_id = "0" * 32 if identity == "another" else timer.ledger_id
    if identity == "missing":
        (timer.cloud.root / "identity.json").unlink()
    if identity == "copied":
        # A copy of the data directory, identity file and all, is another ledger.
        shutil.copytree(timer.data, tmp_path / "copy")
        timer.data = tmp_path / "copy"
    if identity == "controller":
        # The ledger named, but the settings of a controller it wasn't minted for.
        other = timer.cloud.settings.model_dump() | {"controller_id": "other-ctl"}
        timer.settings_path.write_text(json.dumps(other))
    keys = ["CONTROLLER_IDENTITY_MISMATCH"]
    assert timer.run(ledger_id) == (0, {"alert": "SENT", "keys": keys})
    assert timer.phone.bodies() == ["Balatro cloud: 1 alert\nCONTROLLER_IDENTITY_MISMATCH"]


@pytest.mark.parametrize(("url", "token", "code"), [
    (None, TOKEN, "BH_ALERT_URL_MISSING"), ("", TOKEN, "BH_ALERT_URL_MISSING"),
    (URL, None, "BH_ALERT_TOKEN_MISSING"), (URL, "", "BH_ALERT_TOKEN_MISSING"),
    # The token would travel in clear text, or to no host at all.
    ("http://opaque-alert-url", TOKEN, "BH_ALERT_URL_INVALID"),
    ("https://", TOKEN, "BH_ALERT_URL_INVALID"),
    ("opaque-alert-url", TOKEN, "BH_ALERT_URL_INVALID"),
    # Not a header value: a space, or a character outside printable ASCII.
    (URL, "opaque alert token", "BH_ALERT_TOKEN_INVALID"),
    (URL, "opaque-alert-tökén", "BH_ALERT_TOKEN_INVALID")])
def test_a_missing_or_unusable_variable_exits_2_and_posts_nothing(timer, monkeypatch, url,
                                                                   token, code):
    for name, value in ((alert.URL_VARIABLE, url), (alert.TOKEN_VARIABLE, token)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert timer.run() == (2, {"error": code})
    assert (timer.phone.requests, timer.state_path.exists()) == ([], False)


def test_each_post_is_one_bearer_plain_text_request_and_only_alerts_ask_to_sound(timer):
    timer.run()
    timer.overdue()
    timer.run()
    timer.cloud.clock.advance(DAY)
    timer.run()
    assert timer.phone.bodies() == [CLEAR, ALERT, REMINDER]
    for request, sounds in zip(timer.phone.requests, (False, True, True), strict=True):
        assert (request.method, str(request.url)) == ("POST", URL)
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["content-type"] == "text/plain; charset=utf-8"
        assert request.headers.get("priority") == ("high" if sounds else None)
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), alert.SEND_SECONDS)


@pytest.mark.parametrize("answer", ["accepted", "refused", "unreachable"])
def test_no_output_or_log_record_holds_the_url_or_the_token(timer, caplog, answer):
    caplog.set_level(logging.DEBUG)
    for name in LOGGERS:
        caplog.set_level(logging.DEBUG, logger=name)
    expected = (0, {"alert": "SENT", "keys": []})
    if answer == "refused":
        timer.phone.status = 403
        expected = (1, {"error": "ALERT_SEND_REJECTED", "status": 403, "keys": []})
    if answer == "unreachable":
        timer.phone.error = httpx.ConnectError(f"cannot reach {URL} with {TOKEN}")
        expected = (1, {"error": "ALERT_SEND_FAILED", "keys": []})
    assert timer.run() == expected
    # Raised past INFO while the post is in flight, and back as they were once it is done.
    assert timer.phone.levels == [[logging.WARNING] * len(LOGGERS)]
    assert [logging.getLogger(name).level for name in LOGGERS] == [logging.DEBUG] * 2
    # Both the URL and the token hold this, and so would any trace of the host.
    for surface in (timer.printed, caplog.text):
        assert "opaque-alert" not in surface

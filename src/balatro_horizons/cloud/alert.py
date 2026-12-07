"""`bh cloud alert`: post the alerts status shows to the owner's phone when they change.

Each pass builds the report `bh cloud status` prints, compares its alerts with the last
message posted, and posts at most one message: the alerts when they changed, an all-clear
when they ended, and a reminder when the same alerts are still active a day later. The URL
and the token come from the environment and appear in no output and no log record.
"""

import logging
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict

from .durable import durable_json
from .launch.identity import ledger_refusal
from .status import CloudStatusError, read_report, read_settings

URL_VARIABLE = "BH_ALERT_URL"
TOKEN_VARIABLE = "BH_ALERT_TOKEN"
# The sender's own memory, beside the ledger's records. Status and the gate never read it.
STATE_NAME = "alerts_sent.json"
REMINDER = timedelta(hours=24)
# The limit on each phase of the post: connecting, writing, reading and waiting for a pooled
# connection each get this long, and the unit's start timeout bounds the whole pass.
SEND_SECONDS = 20


class AlertsSent(BaseModel):
    """The keys of the last message the service accepted, and when it was posted."""

    model_config = ConfigDict(extra="forbid")

    keys: list[str]
    sent_at: AwareDatetime


def key(alert):
    """The code, with the run's ID or the Droplet's when the alert names one. A Droplet ID
    learned later leaves a run's key as it was, so it is not a change."""
    subject = alert["run_id"] if alert["run_id"] is not None else alert["droplet_id"]
    return alert["code"] if subject is None else f"{alert['code']}:{subject}"


def line(alert):
    """The alert as the phone shows it: its code, then its run and the Droplets the run's
    record holds, or the Droplet it names."""
    droplets = [*alert["droplet_ids"],
                *([] if alert["droplet_id"] is None else [alert["droplet_id"]])]
    named = [] if alert["run_id"] is None else [f"run {alert['run_id']}"]
    if droplets:
        noun = "Droplet" if len(droplets) == 1 else "Droplets"
        named.append(f"{noun} {', '.join(map(str, droplets))}")
    return f"{alert['code']}: {', '.join(named)}" if named else alert["code"]


def report_lines(data_dir, settings_path, ledger_id, now):
    """Each alert's key and line, from the report status builds at `now`. A report that can't
    be built, or one read from a ledger other than `ledger_id` or minted for a controller
    other than the settings', is a single alert: its code."""
    try:
        settings = read_settings(settings_path)
        report = read_report(data_dir, settings, now)
    except CloudStatusError as error:
        return {error.code: error.code}
    except Exception:
        # The error's text may name a path or a settings value, so only a code is sent.
        return {"CLOUD_STATUS_FAILED": "CLOUD_STATUS_FAILED"}
    refusal = ledger_refusal(Path(data_dir) / "cloud", ledger_id, settings.controller_id)
    if refusal:
        return {refusal: refusal}
    return {key(alert): line(alert) for alert in report["alerts"]}


def message(lines, reminder=False):
    """The text posted: a first line that counts the alerts, then each alert's line."""
    if not lines:
        return "Balatro cloud: all clear."
    count = f"{len(lines)} alert{'s' if len(lines) > 1 else ''}"
    head = f"Balatro cloud: {count}{', still active after 24 hours' if reminder else ''}"
    return "\n".join([head, *(lines[k] for k in sorted(lines))])


def decide(last, lines, now):
    """The message due now, or None. With no record of a message sent, the alerts go out as
    they stand, even none; a changed set goes out; the same alerts go out again a day after
    the last message."""
    keys = sorted(lines)
    if last is None or keys != last.keys:
        return message(lines)
    if keys and now - last.sent_at >= REMINDER:
        return message(lines, reminder=True)
    return None


def input_refusal(url, token):
    """Why the variables can't be used, or None. The URL must be https with a host, so the
    token never travels in clear text; the token must be printable ASCII without spaces, as
    a header value must be, so no encoding error can quote it."""
    if not url:
        return "BH_ALERT_URL_MISSING"
    if not token:
        return "BH_ALERT_TOKEN_MISSING"
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "BH_ALERT_URL_INVALID"
    if parsed.scheme != "https" or not parsed.host:
        return "BH_ALERT_URL_INVALID"
    if not all("!" <= character <= "~" for character in token):
        return "BH_ALERT_TOKEN_INVALID"
    return None


def read_sent(path):
    """The last message's record, or None when none can be read. A pass then posts, so a lost
    record repeats a message rather than losing one."""
    try:
        return AlertsSent.model_validate_json(path.read_bytes())
    except (OSError, ValueError):
        return None


@contextmanager
def quiet_http_logs():
    """httpx logs each request's URL at INFO, and httpcore traces its host at DEBUG. For the
    post both loggers are raised to WARNING, so no record holding either is ever made."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.setLevel(level)


def post(url, token, body, high):
    """One POST and no retry; the failure's code, or None once a 2xx accepts it. Redirects are
    not followed, so the token goes to no other host. Only httpx's own errors are caught,
    and their text, which may hold the URL, is dropped."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "text/plain; charset=utf-8"}
    if high:
        headers["Priority"] = "high"
    try:
        with quiet_http_logs(), httpx.Client(timeout=SEND_SECONDS, trust_env=False) as client:
            response = client.post(url, content=body.encode("utf8"), headers=headers)
    except httpx.HTTPError:
        return {"error": "ALERT_SEND_FAILED"}
    if not response.is_success:
        return {"error": "ALERT_SEND_REJECTED", "status": response.status_code}
    return None


def alert_pass(data_dir, settings_path, ledger_id, url, token, now):
    """One pass at `now`: the result to print and the exit status. The record of what was
    sent is written only once the service accepts the message, so a failed post leaves it as
    it was and the next pass posts again."""
    lines = report_lines(data_dir, settings_path, ledger_id, now)
    keys = sorted(lines)
    path = Path(data_dir) / "cloud" / STATE_NAME
    body = decide(read_sent(path), lines, now)
    if body is None:
        return {"alert": "NOT_DUE", "keys": keys}, 0
    # Alerts and reminders ask the phone to sound; the all-clear doesn't.
    failure = post(url, token, body, high=bool(keys))
    if failure:
        return failure | {"keys": keys}, 1
    try:
        durable_json(path, AlertsSent(keys=keys, sent_at=now).model_dump(mode="json"))
    except OSError:
        # Unrecorded, the message goes out again on every pass until a write succeeds.
        return {"alert": "SENT", "error": "ALERT_STATE_UNWRITTEN", "keys": keys}, 1
    return {"alert": "SENT", "keys": keys}, 0

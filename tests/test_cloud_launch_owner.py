"""Only the owner's passkey authorizes a launch. The dashboard checks each confirmation as the
launcher will and files only one that passes; the launcher checks it again before it acts,
and only notes one that fails. The passkey is enrolled once, in person, at the owner's
terminal."""

import asyncio
import json
import os
import re
import socket

import pytest
from cloud_launch_support import (
    AT,
    ED,
    ORIGIN,
    RP_ID,
    UP,
    UV,
    Passkey,
    b64,
    run_cli,
    unb64,
)
from cloud_support import snapshot
from fastapi.testclient import TestClient

from balatro_horizons.cloud.launch.enroll import BODY_BYTES


def bad_confirmations(launch, challenge):
    """Confirmations that each fail one check, with the check's name."""
    passkey, stranger = launch.passkey, Passkey()
    return [
        ("shape", {"id": "x", "rawId": "x", "type": "public-key", "response": {}}),
        ("type", passkey.assertion(challenge, kind="webauthn.create")),
        ("challenge", passkey.assertion(os.urandom(32))),
        # The same host on another port: only the whole origin tells them apart.
        ("origin", passkey.assertion(challenge, origin=ORIGIN + ":8443")),
        ("rp_id", passkey.assertion(challenge, rp_id="other-" + RP_ID)),
        ("user_present", passkey.assertion(challenge, flags=UV)),
        ("user_verified", passkey.assertion(challenge, flags=UP)),
        ("credential", stranger.assertion(challenge)),
        ("signature", passkey.assertion(challenge, key=stranger.key)),
        # Flags that promise extensions the authenticator data doesn't hold.
        ("signature", passkey.assertion(challenge, flags=UP | UV | ED)),
    ]


def test_each_bad_confirmation_is_refused_by_its_check_and_filed_nowhere(launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        challenge = unb64(launch.view(client, request_id)["options"]["challenge"])
        for check, assertion in bad_confirmations(launch, challenge):
            response = launch.confirm(client, request_id, assertion)
            assert (response.status_code, response.json()) == (
                403, {"error": "OWNER_CONFIRMATION_INVALID", "check": check})
            assert launch.inbox() == []
            # Written straight into the inbox, past the dashboard, it is only noted.
            launch.file_item(f"{request_id}.confirm.json",
                             {"request_id": request_id, "assertion": assertion})
            launch.started("--allow-provider-calls")
            record = launch.record(request_id)
            assert record.get("state") == "issued"
            assert record.get("notes", [{}])[-1].get("check") == check
            assert record["notes"][-1]["code"] == "OWNER_CONFIRMATION_INVALID"
        assert launch.clients == [] and launch.creates() == []
        # The owner's own answer is filed, once.
        assert launch.confirm(client, request_id,
                              launch.signed(client, request_id)).status_code == 202
        assert launch.inbox() == [f"{request_id}.confirm.json"]


@pytest.mark.parametrize("left_out,origin,code", [
    ("--view-only", ORIGIN, "CLOUD_LAUNCH_NEEDS_VIEW_ONLY"),
    ("--cloud-config", ORIGIN, "CLOUD_LAUNCH_NEEDS_CLOUD_CONFIG"),
    ("--public-origin", ORIGIN, "CLOUD_LAUNCH_NEEDS_PUBLIC_ORIGIN"),
    (None, ORIGIN + "/", "CLOUD_LAUNCH_NEEDS_PUBLIC_ORIGIN"),
    (None, ORIGIN + ":443", "CLOUD_LAUNCH_NEEDS_PUBLIC_ORIGIN"),
    (None, ORIGIN.upper(), "CLOUD_LAUNCH_NEEDS_PUBLIC_ORIGIN"),
], ids=["view-only", "settings", "origin", "slash", "port-443", "upper-case"])
def test_launches_need_a_view_only_server_bound_to_settings_and_one_exact_origin(
        launch, monkeypatch, capsys, left_out, origin, code):
    apps = []
    monkeypatch.setattr("uvicorn.run", lambda app, **options: apps.append(app))
    flags = {"--view-only": [], "--cloud-config": [str(launch.settings_path)],
             "--public-origin": [origin]}
    argv = ["--data-dir", str(launch.data), "review", "--cloud-launch"]
    for flag, values in flags.items():
        argv += [] if flag == left_out else [flag, *values]
    before = snapshot(launch.root)
    capsys.readouterr()
    assert run_cli(argv) == 1
    assert json.loads(capsys.readouterr().err) == {"error": code}
    assert apps == [] and snapshot(launch.root) == before


def test_without_an_owner_an_identity_or_settings_nothing_is_offered_or_filed(launch):
    with launch.browser() as client:
        assert launch.preview(client)["refusals"] == []
        (launch.launch_dir / "owner" / "owner.json").unlink()
        preview = launch.preview(client)
        assert preview.get("owner_enrolled") is False
        assert preview["refusals"] == ["OWNER_NOT_ENROLLED"]
        response = launch.start(client, preview)
        assert (response.status_code, response.json()["error"]) == (409, "OWNER_NOT_ENROLLED")

        launch.enroll(launch.passkey)
        (launch.ledger_root / "identity.json").unlink()
        preview = launch.preview(client)
        assert preview["ledger"] == {"id": None, "state": "CLOUD_LEDGER_UNIDENTIFIED"}
        assert all("CLOUD_LEDGER_UNIDENTIFIED" in count["refusals"]
                   for count in preview["counts"])
        response = launch.start(client, preview)
        assert (response.status_code, response.json()["error"]) == (
            409, "CLOUD_LEDGER_UNIDENTIFIED")

        launch.settings_path.unlink()
        response = client.get("/api/cloud/launch/preview",
                              params={"preset": "baseline", "count": 1})
        assert (response.status_code, response.json()) == (
            503, {"error": "CLOUD_SETTINGS_INVALID"})
        response = launch.start(client, preview)
        assert (response.status_code, response.json()) == (
            503, {"error": "CLOUD_SETTINGS_INVALID"})
    assert launch.inbox() == [] and not (launch.launch_dir / "records").exists()


def test_a_confirmation_after_its_expiry_or_after_its_take_files_nothing(launch):
    with launch.browser() as client:
        late = launch.issued(client)
        assertion = launch.signed(client, late)
        launch.clock.advance(300)
        response = launch.confirm(client, late, assertion)
        assert (response.status_code, response.json()) == (
            409, {"error": "CLOUD_LAUNCH_EXPIRED"})
        view = launch.view(client, late)
        assert (view["state"], view["final"], view["options"]) == ("expired", True, None)
        assert launch.inbox() == []

        taken = launch.issued(client)
        assertion = launch.confirmed(client, taken)
        launch.started()
        again = launch.confirm(client, taken, assertion)
        assert (again.status_code, again.json()["state"]) == (200, "admitted")
        assert launch.inbox() == []
        # Refiled past the dashboard, it finds the request no longer issued.
        launch.file_item(f"{taken}.confirm.json", {"request_id": taken, "assertion": assertion})
        launch.started()
    record = launch.record(taken)
    assert [entry["state"] for entry in record["history"]] == ["issued", "taken", "admitted"]
    assert record["notes"][-1]["code"] == "CLOUD_LAUNCH_NOT_ISSUED"


def test_two_confirmations_that_each_report_a_zero_counter_are_each_admitted_once(launch):
    with launch.browser() as client:
        requests = [launch.issued(client), launch.issued(client)]
        for request_id in requests:
            assertion = launch.confirmed(client, request_id)
            assert unb64(assertion["response"]["authenticatorData"])[33:37] == bytes(4)
            launch.started()
    for request_id in requests:
        assert [entry["state"] for entry in launch.record(request_id)["history"]] == [
            "issued", "taken", "admitted"]


def test_an_unanswered_challenge_expires_and_gives_up_its_place(launch):
    with launch.browser() as client:
        unanswered = [launch.issued(client) for _ in range(4)]
        preview = launch.preview(client)
        assert preview["refusals"] == ["CLOUD_LAUNCH_BUSY"]
        response = launch.start(client, preview)
        assert (response.status_code, response.json()["error"]) == (409, "CLOUD_LAUNCH_BUSY")
        # The launcher holds the same cap for an item filed past the dashboard.
        launch.file_item(f"{preview['request_id']}.prepare.json", {
            "request_id": preview["request_id"], "ledger_id": launch.ledger_id,
            "preset": "baseline", "count": 1, "preview_hash": preview["preview_hash"]})
        launch.started()
        assert launch.record(preview["request_id"])["reasons"] == ["CLOUD_LAUNCH_BUSY"]

        launch.clock.advance(300)
        assert {launch.view(client, request_id)["state"] for request_id in unanswered} == {
            "expired"}
        fresh = launch.preview(client)
        assert fresh["refusals"] == []
        assert launch.start(client, fresh).status_code == 202


def test_with_provider_calls_off_a_confirmed_request_is_admitted_once_without_a_client(
        launch):
    with launch.browser() as client:
        request_id = launch.issued(client)
        launch.confirmed(client, request_id)
        launch.started()
        record = launch.record(request_id)
        launch.started()
        assert launch.view(client, request_id)["state"] == "admitted"
    assert launch.record(request_id) == record
    assert [entry["state"] for entry in record["history"]] == ["issued", "taken", "admitted"]
    assert record["final_at"] is not None
    assert launch.clients == [] and launch.creates() == [] and launch.ledger.runs() == []


# Enrollment ------------------------------------------------------------------------------

def enroll(launch, monkeypatch, steps, answer="y"):
    """`bh cloud owner-enroll`, its server replaced by `steps`, which act as the phone does:
    given the page's app and the code the terminal showed, and the server, to stop."""

    class Server:
        def __init__(self, config):
            self.app, self.should_exit = config.app, False

        def run(self, sockets):
            shown = re.search(r"code (\d{8})", launch.capsys.readouterr().out)
            steps(TestClient(self.app, base_url=ORIGIN), shown.group(1), self)

    monkeypatch.setattr("uvicorn.Server", Server)
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    return launch.cloud("owner-enroll", "--deployment", str(launch.deployment_path))


def registered(passkey, outcomes, **options):
    """The phone's steps: the page, a challenge for the code, and the new passkey. `header`
    is the Origin the phone's requests send."""
    headers = {"Origin": options.pop("header", ORIGIN)}

    def steps(client, code, server):
        assert client.get("/").status_code == 200
        created = client.post("/enroll/options", json={"code": code}, headers=headers)
        challenge = unb64(created.json().get("challenge", "")) if created.is_success else b""
        outcomes.append(created)
        outcomes.append(client.post(
            "/enroll/register", headers=headers,
            json={"code": code, "credential": passkey.registration(challenge, **options)}))

    return steps


def owner_file(launch):
    path = launch.launch_dir / "owner" / "owner.json"
    return json.loads(path.read_text()) if path.exists() else None


def test_enrollment_saves_the_verified_passkey_only_on_a_yes(launch, monkeypatch):
    (launch.launch_dir / "owner" / "owner.json").unlink()
    phone, outcomes = Passkey(), []
    assert enroll(launch, monkeypatch, registered(phone, outcomes), answer="n") == (
        1, [{"saved": False}])
    assert owner_file(launch) is None
    assert [response.status_code for response in outcomes] == [200, 200]
    assert enroll(launch, monkeypatch, registered(phone, outcomes)) == (
        0, [{"saved": True, "credential_id": b64(phone.credential_id)}])
    saved = owner_file(launch)
    assert (saved["credential_id"], saved["rp_id"], saved["origin"]) == (
        b64(phone.credential_id), RP_ID, ORIGIN)
    with launch.browser() as client:
        request_id = launch.issued(client)
        assertion = launch.signed(client, request_id, passkey=phone)
        assert launch.confirm(client, request_id, assertion).status_code == 202


def test_enrolling_again_replaces_the_passkey(launch, monkeypatch):
    phone = Passkey()
    assert enroll(launch, monkeypatch, registered(phone, []))[0] == 0
    with launch.browser() as client:
        request_id = launch.issued(client)
        response = launch.confirm(client, request_id, launch.signed(client, request_id))
        assert response.json() == {"error": "OWNER_CONFIRMATION_INVALID", "check": "credential"}
        assertion = launch.signed(client, request_id, passkey=phone)
        assert launch.confirm(client, request_id, assertion).status_code == 202


@pytest.mark.parametrize("case", ["user_verified", "origin", "origin_header"])
def test_a_registration_failing_a_check_saves_nothing(launch, monkeypatch, case):
    before, outcomes = owner_file(launch), []
    options = {"user_verified": {"flags": UP | AT}, "origin": {"origin": ORIGIN + ":8443"},
               "origin_header": {"header": ORIGIN + ":8443"}}[case]
    assert enroll(launch, monkeypatch, registered(Passkey(), outcomes, **options)) == (
        1, [{"error": "OWNER_NOT_ENROLLED"}])
    expected = {"user_verified": (400, {"error": "OWNER_REGISTRATION_INVALID",
                                        "check": "user_verified"}),
                "origin": (400, {"error": "OWNER_REGISTRATION_INVALID", "check": "origin"}),
                "origin_header": (403, {"error": "ORIGIN_FORBIDDEN"})}[case]
    assert (outcomes[-1].status_code, outcomes[-1].json()) == expected
    assert owner_file(launch) == before


def test_five_wrong_codes_end_the_ceremony(launch, monkeypatch):
    before, answers = owner_file(launch), []

    def steps(client, code, server):
        wrong = f"{(int(code) + 1) % 10**8:08d}"
        for _ in range(5):
            answers.append(client.post("/enroll/options", json={"code": wrong},
                                       headers={"Origin": ORIGIN}).status_code)
        answers.append(server.should_exit)
        answers.append(client.post("/enroll/options", json={"code": code},
                                   headers={"Origin": ORIGIN}).status_code)

    assert enroll(launch, monkeypatch, steps) == (1, [{"error": "OWNER_NOT_ENROLLED"}])
    assert answers == [403] * 5 + [True, 403]
    assert owner_file(launch) == before


CHUNK = 4096


def streamed(app, path, body):
    """POST `body` straight to the ceremony's app a chunk at a time, as a client streams it,
    and count the bytes the app asks for: TestClient hands over the whole body first. The
    status, the answer and the bytes read."""
    chunks = [body[start:start + CHUNK] for start in range(0, len(body), CHUNK)]
    handed, sent = [], []

    async def receive():
        if sent or len(handed) == len(chunks):
            return {"type": "http.disconnect"}
        handed.append(chunks[len(handed)])
        return {"type": "http.request", "body": handed[-1],
                "more_body": len(handed) < len(chunks)}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
             "http_version": "1.1", "method": "POST", "scheme": "https", "path": path,
             "raw_path": path.encode(), "root_path": "", "query_string": b"",
             "headers": [(b"host", RP_ID.encode()), (b"origin", ORIGIN.encode()),
                         (b"content-type", b"application/json")]}
    asyncio.run(app(scope, receive, send))
    status = next(message["status"] for message in sent
                  if message["type"] == "http.response.start")
    answer = b"".join(message.get("body", b"") for message in sent
                      if message["type"] == "http.response.body")
    return status, json.loads(answer), sum(map(len, handed))


def test_an_oversized_enrollment_body_is_read_only_to_its_cap(launch, monkeypatch):
    """Anyone who reaches the page can send a body before any code is checked. Reading stops
    at the first chunk past the cap, and the body is answered as a wrong code, even with the
    right one inside, and counted as an attempt: four more wrong codes end the ceremony."""
    before, answers = owner_file(launch), []

    def steps(client, code, server):
        body = b'{"code": "' + code.encode() + b'"' + b" " * (4 * BODY_BYTES) + b"}"
        answers.append(streamed(server.app, "/enroll/options", body))
        wrong = f"{(int(code) + 1) % 10**8:08d}"
        for _ in range(4):
            client.post("/enroll/options", json={"code": wrong}, headers={"Origin": ORIGIN})
        answers.append(server.should_exit)

    assert enroll(launch, monkeypatch, steps) == (1, [{"error": "OWNER_NOT_ENROLLED"}])
    assert answers == [(403, {"error": "ENROLL_CODE_INVALID"}, BODY_BYTES + CHUNK), True]
    assert owner_file(launch) == before


def test_a_taken_port_ends_the_ceremony_before_it_shows_a_code(launch, monkeypatch):
    before = owner_file(launch)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    with socket.socket() as holder:
        holder.bind(("localhost", launch.port))
        holder.listen()
        result = launch.cloud("owner-enroll", "--deployment", str(launch.deployment_path))
    assert result == (1, [{"error": "OWNER_ENROLL_PORT_BUSY"}])
    assert "the code" not in launch.out and owner_file(launch) == before

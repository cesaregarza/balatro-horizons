"""Offline fixtures for starting games from the dashboard: a passkey made when the test runs,
a deployment over a ledger minted through the command line, and the dashboard and the
launcher reached only as `bh review` and `bh cloud launcher` reach them. Every provider, SSH
and git call is faked; the origin is a made-up tailnet name, and every path is under the
test's own directory."""

import base64
import hashlib
import json
import os
import socket
from datetime import UTC, datetime, timedelta

import yaml
from cloud_support import (
    BUNDLE_BYTES,
    BUNDLE_NAME,
    COMMIT,
    EPISODE_ARCHIVE,
    FINGERPRINT,
    FIREWALL_ID,
    FakeGit,
    FakeTransport,
    admit_preflight,
    cloud_settings,
    finished,
    seed_certificate,
    snapshot,
    worker_status,
)
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from model_support import FAKE_KEY, LUNA

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cloud import model_run
from balatro_horizons.cloud.controller import Controller
from balatro_horizons.cloud.durable import durable_json
from balatro_horizons.cloud.fake import FakeProvider
from balatro_horizons.cloud.harness import Checkout
from balatro_horizons.cloud.ledger import Ledger, RunRecord
from balatro_horizons.cloud.model_run import KEY_NAME

ORIGIN = "https://example.ts.net"
RP_ID = "example.ts.net"
UP, UV, AT, ED = 0x01, 0x04, 0x40, 0x80
BASELINE = """\
launch_presets:
  baseline:
    agent: heuristic
    config: configs/smoke.yaml
"""


def paid_preset(cap="0.30", name="luna"):
    """A paid preset's lines under launch_presets, its cap written as the file writes USD."""
    return (f"  {name}:\n    agent: luna6\n    config: {LUNA}\n    paid: true\n"
            f"    max_episode_cost_usd: {cap}\n")


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def cbor(value):
    """The few CBOR shapes a passkey writes, in their shortest heads: maps, byte and text
    strings, and small integers. Written here, so the tests don't lean on the library they
    check."""
    def head(major, length):
        if length < 24:
            return bytes([major << 5 | length])
        if length < 256:
            return bytes([major << 5 | 24, length])
        return bytes([major << 5 | 25]) + length.to_bytes(2, "big")

    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    return head(5, len(value)) + b"".join(cbor(key) + cbor(item) for key, item in value.items())


class Passkey:
    """A passkey made when the test runs: a P-256 key in memory, answering as a phone's
    platform authenticator does, in the JSON form a browser hands the page. Its signature
    counter is always zero, as a synced passkey's commonly is."""

    def __init__(self, rp_id=RP_ID, origin=ORIGIN):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(16)
        self.rp_id, self.origin = rp_id, origin

    def cose_key(self):
        numbers = self.key.public_key().public_numbers()
        return {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big")}

    def client_data(self, kind, challenge, origin):
        return json.dumps({"type": kind, "challenge": b64(challenge), "origin": origin,
                           "crossOrigin": False}).encode()

    def authenticator_data(self, rp_id, flags, attested=b""):
        return hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + bytes(4) + attested

    def registration(self, challenge, *, origin=None, rp_id=None, flags=UP | UV | AT,
                     kind="webauthn.create"):
        attested = (bytes(16) + len(self.credential_id).to_bytes(2, "big") + self.credential_id
                    + cbor(self.cose_key()))
        attestation = cbor({"fmt": "none", "attStmt": {},
                            "authData": self.authenticator_data(rp_id or self.rp_id, flags,
                                                                attested)})
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id),
                "type": "public-key", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(self.client_data(kind, challenge,
                                                                    origin or self.origin)),
                             "attestationObject": b64(attestation)}}

    def assertion(self, challenge, *, origin=None, rp_id=None, flags=UP | UV,
                  kind="webauthn.get", key=None, credential_id=None):
        client_data = self.client_data(kind, challenge, origin or self.origin)
        auth_data = self.authenticator_data(rp_id or self.rp_id, flags)
        signature = (key or self.key).sign(auth_data + hashlib.sha256(client_data).digest(),
                                           ec.ECDSA(hashes.SHA256()))
        raw_id = b64(credential_id or self.credential_id)
        return {"id": raw_id, "rawId": raw_id, "type": "public-key",
                "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(client_data),
                             "authenticatorData": b64(auth_data), "signature": b64(signature)}}

    def owner(self):
        """The owner file enrollment writes for this passkey."""
        return {"credential_id": b64(self.credential_id), "public_key": b64(cbor(self.cose_key())),
                "rp_id": self.rp_id, "origin": self.origin, "aaguid": "00" * 16,
                "backup_eligible": True, "backup_state": True,
                "enrolled_at": "2026-12-01T12:00:00+00:00"}


class Clock:
    """Real time, moved on when a test says; the launcher and the dashboard both read it."""

    def __init__(self):
        self.offset = timedelta()

    def __call__(self):
        return datetime.now(UTC) + self.offset

    def advance(self, seconds):
        self.offset += timedelta(seconds=seconds)


def run_cli(argv):
    """A command's exit status; one the parser refuses exits with its status."""
    try:
        return main(argv)
    except SystemExit as stop:
        return stop.code


def json_values(text):
    """Each JSON object printed in `text`, one line or indented; other lines are skipped."""
    decoder, values, index = json.JSONDecoder(), [], 0
    while index < len(text):
        if text[index] == "{":
            value, index = decoder.raw_decode(text, index)
            values.append(value)
        else:
            following = text.find("\n", index)
            index = len(text) if following < 0 else following + 1
    return values


class Git(FakeGit):
    """Fake git whose HEAD a test can move to another commit, or to another tree."""

    def __init__(self):
        super().__init__()
        self.head = COMMIT
        self.on_archive = None

    def __call__(self, argv, **options):
        command = argv[3]
        if command == "archive" and self.on_archive is not None:
            self.on_archive()
        if command == "rev-parse" and command not in self.failing:
            self.commands.append(argv[3:])
            return finished(argv, 0, stdout=f"{self.head}\n".encode())
        return super().__call__(argv, **options)


def run_record(run_id, state, at, reserved=0.0, settled=None):
    """A run another controller recorded, in `state`."""
    record = RunRecord(run_id=run_id, state=state, created_at=at,
                       deadline=at + timedelta(hours=1), reserved_usd=reserved,
                       settled_usd=settled)
    record.move(state, at, "succeeded" if state == "torn_down" else None)
    return record


def allow_paid(monkeypatch):
    """What a paid preset needs of the launcher's environment: the model key, here a made-up
    one. A test's directory sits deeper than a deployment's data directory, so the socket
    path's limit is lifted here; a test of its own holds that limit."""
    monkeypatch.setenv(KEY_NAME, FAKE_KEY)
    monkeypatch.setattr(model_run, "SOCKET_PATH_BYTES", 4096)


def free_port():
    with socket.socket() as probe:
        probe.bind(("localhost", 0))
        return probe.getsockname()[1]


class Launch:
    """A deployment as the deploy writes one: a data directory whose ledger is minted through
    the command line, the controller's settings and access files, the owner's passkey
    enrolled, and the deployment file naming them all. Settings are fast and in real time, so
    a batch runs to its teardown in seconds. Nothing here asserts: a test's own steps do."""

    def __init__(self, root, monkeypatch, capsys, presets=BASELINE, **settings):
        root.mkdir(parents=True, exist_ok=True)
        self.root, self.monkeypatch, self.capsys = root, monkeypatch, capsys
        self.data = root / "data"
        self.ledger_root = self.data / "cloud"
        self.ledger = Ledger(self.ledger_root)
        self.launch_dir = self.ledger_root / "launch"
        self.settings = cloud_settings(**{
            "heartbeat_grace_seconds": 1, "poll_seconds": 0.05, "max_run_hours": 0.001,
            "cleanup_verify_seconds": 2, "retry_base_seconds": 0.1,
            "retry_max_seconds": 0.5} | settings)
        self.settings_path = root / "cloud.yaml"
        self.write_settings(presets)
        self.access_path = self.write_access()
        self.clock = Clock()
        monkeypatch.setattr(cloud_cli, "utc_now", self.clock)
        self.minted = self.cloud("mint-identity", "--data-dir", str(self.data),
                                 "--cloud-config", str(self.settings_path))
        self.ledger_id = (self.minted[1] or [{}])[0].get("ledger_id") or "0" * 32
        self.port = free_port()
        self.deployment_path = root / "deployment.json"
        self.write_deployment()
        self.passkey = Passkey()
        self.enroll(self.passkey)
        self.wire()
        seed_certificate(self.ledger_root)

    # Files ---------------------------------------------------------------------------------

    def write_settings(self, presets, **changes):
        values = self.settings.model_copy(update=changes).model_dump(
            mode="json", exclude={"launch_presets"})
        self.settings_path.write_text(yaml.safe_dump(values, sort_keys=True) + presets)

    def write_access(self):
        operator = self.root / "operator"
        operator.mkdir()
        (operator / "access_key").write_text("stand-in for the access key; never used\n")
        (operator / BUNDLE_NAME).write_bytes(BUNDLE_BYTES)
        path = self.root / "cloud-access.yaml"
        path.write_text(json.dumps({
            "ssh_key_path": str(operator / "access_key"), "ssh_key_fingerprint": FINGERPRINT,
            "firewall_id": FIREWALL_ID,
            "bundle": {"path": str(operator / BUNDLE_NAME), "name": BUNDLE_NAME,
                       "bytes": len(BUNDLE_BYTES),
                       "sha256": hashlib.sha256(BUNDLE_BYTES).hexdigest()}}))
        return path

    def write_deployment(self, **changes):
        self.deployment_path.write_text(json.dumps({
            "data_dir": str(self.data), "settings": str(self.settings_path),
            "access": str(self.access_path), "ledger_id": self.ledger_id, "rp_id": RP_ID,
            "origin": ORIGIN, "dashboard_port": self.port} | changes))

    def enroll(self, passkey):
        durable_json(self.launch_dir / "owner" / "owner.json", passkey.owner(), private=True)

    def record(self, request_id):
        path = self.launch_dir / "records" / f"{request_id}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def inbox(self):
        inbox = self.launch_dir / "inbox"
        return sorted(os.listdir(inbox)) if inbox.is_dir() else []

    def rejected(self):
        rejected = self.launch_dir / "rejected"
        return sorted(os.listdir(rejected)) if rejected.is_dir() else []

    def file_item(self, name, body):
        """An item as only the dashboard's user can write one, straight into the inbox."""
        inbox = self.launch_dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / name).write_text(body if isinstance(body, str) else json.dumps(body))

    def ledger_files(self):
        """Everything the ledger holds but the launcher's own directory."""
        return {path: found for path, found in snapshot(self.ledger_root).items()
                if not path.startswith("launch")}

    # Fakes ---------------------------------------------------------------------------------

    def wire(self):
        """The command line's own names, faked: the provider, SSH and git. A batch's
        controller is `controller_class`, given `wiring` as well."""
        self.provider = FakeProvider()
        admit_preflight(self.provider, self.settings)
        self.clients = []
        self.transport = FakeTransport()
        self.transport.statuses = [worker_status(beats=1),
                                   worker_status("finished", beats=2, evidence=EPISODE_ARCHIVE)]
        self.git = Git()
        self.controller_class = Controller
        self.wiring = {"checkout": Checkout(self.root / "checkout", run=self.git)}
        self.monkeypatch.setattr(cloud_cli, "client_from_environment", self.client)
        self.monkeypatch.setattr(cloud_cli, "OpenSsh", lambda: self.transport)
        self.monkeypatch.setattr(
            cloud_cli, "Controller",
            lambda *arguments, **wiring: self.controller_class(*arguments,
                                                               **wiring | self.wiring))

    def client(self):
        self.clients.append("built")
        return self.provider

    def creates(self):
        return [call for call in self.provider.calls if call[0] == "create"]

    # Commands ------------------------------------------------------------------------------

    def cloud(self, *arguments):
        """`bh cloud ARGUMENTS`: the exit status, each JSON line printed, and stderr."""
        self.capsys.readouterr()
        code = run_cli(["cloud", *arguments])
        printed = self.capsys.readouterr()
        self.out, self.err = printed.out, printed.err
        return code, json_values(printed.out)

    def launcher(self, *flags):
        """One start of the launcher, as its path unit starts it."""
        return self.cloud("launcher", "--deployment", str(self.deployment_path), *flags)

    def started(self, *flags, code=0):
        """A start that reaches its exit: its status, and an inbox it left empty."""
        found, lines = self.launcher(*flags)
        assert (found, self.inbox()) == (code, []), (lines, self.err)
        return lines

    def dashboard(self, data=None):
        """The app `bh review` serves with launches on, captured instead of listening."""
        apps = []
        self.monkeypatch.setattr("uvicorn.run", lambda app, **options: apps.append(app))
        code = run_cli(["--data-dir", str(data or self.data), "review", "--view-only",
                        "--cloud-config", str(self.settings_path), "--public-origin", ORIGIN,
                        "--cloud-launch"])
        assert (code, len(apps)) == (0, 1)
        apps[0].state.launch.clock = self.clock
        return apps[0]

    def browser(self, data=None):
        """The phone's browser on the dashboard: the operator token, and the origin it sends."""
        client = TestClient(self.dashboard(data), base_url=ORIGIN)
        token = client.get("/api/bootstrap").json()["operator_token"]
        client.headers.update({"X-BH-Operator": token, "Origin": ORIGIN})
        return client

    # The browser's steps --------------------------------------------------------------------

    def preview(self, client, preset="baseline", count=1):
        response = client.get("/api/cloud/launch/preview",
                              params={"preset": preset, "count": count})
        assert response.status_code == 200, response.text
        return response.json()

    def start(self, client, preview, **changes):
        body = {"request_id": preview.get("request_id"), "preset": preview.get("preset"),
                "count": preview.get("count"), "preview_hash": preview.get("preview_hash")}
        return client.post("/api/cloud/launch/start", json=body | changes)

    def view(self, client, request_id):
        response = client.get(f"/api/cloud/launch/requests/{request_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def signed(self, client, request_id, passkey=None, **options):
        """The passkey's answer to the challenge the request's view shows."""
        challenge = unb64(self.view(client, request_id)["options"]["challenge"])
        return (passkey or self.passkey).assertion(challenge, **options)

    def confirm(self, client, request_id, assertion):
        return client.post("/api/cloud/launch/confirm",
                           json={"request_id": request_id, "assertion": assertion})

    def issued(self, client, preset="baseline", count=1):
        """A request previewed, started and issued by one launcher start."""
        preview = self.preview(client, preset, count)
        assert self.start(client, preview).status_code == 202
        self.started()
        assert self.view(client, preview["request_id"])["state"] == "issued"
        return preview["request_id"]

    def confirmed(self, client, request_id):
        """The owner's confirmation, filed."""
        assertion = self.signed(client, request_id)
        response = self.confirm(client, request_id, assertion)
        assert response.status_code == 202, response.text
        return assertion

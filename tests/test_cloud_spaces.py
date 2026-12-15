"""Private release staging and worker transfers. No external network or provider."""

import hashlib
import io
import json
import stat
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.exceptions import ClientError
from cloud_support import BUNDLE_BYTES, BUNDLE_NAME, HEAD_ARCHIVE, Cloud

from balatro_horizons.cli import main
from balatro_horizons.cloud import spaces
from balatro_horizons.cloud.worker import worker

CONFIG = {"bucket": "example-workers", "key_id": "test-access", "secret": "test-secret"}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv(spaces.VARIABLE, json.dumps(CONFIG))


def test_stage_is_private_and_skips_matching_archives(tmp_path, monkeypatch, capsys):
    cloud = Cloud(tmp_path / "cloud")
    access = tmp_path / "access.yaml"
    access.write_text(json.dumps(cloud.access_file()))
    monkeypatch.setattr(spaces, "Checkout", lambda: cloud.wiring()["checkout"])
    client = Mock()
    monkeypatch.setattr(spaces, "publisher", lambda: (CONFIG["bucket"], client))
    anon = Mock(return_value=SimpleNamespace(status_code=403))
    monkeypatch.setattr(spaces.httpx, "head", anon)
    client.head_object.side_effect = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": 404}, "Error": {"Code": "404"}}, "HeadObject")
    args = ["cloud", "stage", "--access-config", str(access), "--allow-provider-calls"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"bundle": "uploaded", "harness": "uploaded"}
    assert anon.call_count == 3
    objects = {}
    for call in client.put_object.call_args_list:
        data = call.kwargs
        sha = hashlib.sha256(data["Body"]).hexdigest()
        assert data["ACL"] == "private" and data["Bucket"] == CONFIG["bucket"]
        assert data["Key"] == f"worker/v1/{sha}"
        objects[data["Key"]] = {"ContentLength": len(data["Body"]), "Metadata": data["Metadata"]}
    assert [c.kwargs["Body"] for c in client.put_object.call_args_list] == [BUNDLE_BYTES, HEAD_ARCHIVE]
    client.head_object.side_effect = lambda **params: objects[params["Key"]]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"bundle": "cached", "harness": "cached"}
    anon.return_value.status_code = 200
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "SPACES_STAGE_FAILED"}
    assert client.put_object.call_count == 2
    cloud.bundle_path.write_bytes(b"changed")
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "BUNDLE_MISMATCH"}


def test_signed_reads_only_for_archives_after_probe(cloud, configured):
    cloud.launched()
    calls = cloud.transport.calls
    reads = [c for c in calls if c[0] == "fetch"]
    assert calls[0][0] == "probe" and len(reads) == 2
    assert not {"push_bundle", "push_harness"} & set(cloud.transport.steps())
    for call, body in zip(reads, (BUNDLE_BYTES, HEAD_ARCHIVE), strict=True):
        _, argv, stdin, timeout = call
        assert timeout <= 60
        assert "X-Amz" not in str(argv) and CONFIG["secret"] not in stdin.decode()
        ticket = json.loads(stdin)
        url = urlsplit(ticket["url"])
        assert url.netloc == "example-workers.nyc3.digitaloceanspaces.com"
        assert url.path == "/worker/v1/" + hashlib.sha256(body).hexdigest()
        query = parse_qs(url.query)
        assert query["X-Amz-Expires"] == ["120"] and "X-Amz-Signature" in query
    for file in cloud.ledger.root.rglob("*.json"):
        assert b"X-Amz" not in file.read_bytes()
    facts = list((cloud.ledger.root / "transfers").rglob("*.json"))
    assert len(facts) == 2 and all(json.loads(p.read_text())["spaces"] == "ok" for p in facts)


def test_cache_miss_uses_original_ssh_files_with_remaining_time(cloud, configured):
    cloud.transport.failures["fetch"] = "timed_out"
    cloud.launched()
    pushes = [c for c in cloud.transport.calls if c[0] in ("push_bundle", "push_harness")]
    assert pushes[0][2] == cloud.bundle_path
    assert pushes[1][2].read_bytes() == HEAD_ARCHIVE
    assert [call[3] for call in pushes] == [240, 180]


def test_cache_skipped_for_wrong_region_or_bad_config(tmp_path, configured, monkeypatch):
    bundle = Cloud(tmp_path / "cloud").wiring()["access"].bundle
    assert spaces.ticket("sfo3", bundle.name, bundle) is None
    monkeypatch.setenv(spaces.VARIABLE, "bad credentials")
    assert spaces.ticket("nyc3", bundle.name, bundle) is None


@pytest.mark.parametrize("case", ["ok", "redirect", "host", "short", "large", "digest", "expired"])
def test_worker_replaces_only_verified_bytes(tmp_path, monkeypatch, configured, case, capsys):
    bundle = Cloud(tmp_path / "cloud").wiring()["access"].bundle
    ticket = spaces.ticket("nyc3", bundle.name, bundle)
    data = BUNDLE_BYTES
    if case == "short":
        data = data[:-1]
    if case == "digest":
        data = bytes(len(data))
    if case == "host":
        ticket = ticket.replace(b"nyc3.digitaloceanspaces.com", b"wrong.example")
    response = io.BytesIO(data)
    response.status = {"redirect": 307, "expired": 403}.get(case, 200)
    response.length = bundle.bytes + (case == "large")
    connect = Mock()
    connect.return_value.getresponse.return_value = response
    monkeypatch.setattr(worker.http.client, "HTTPSConnection", connect)
    target = tmp_path / BUNDLE_NAME
    target.write_bytes(b"previous")
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(ticket)))
    assert worker.main(["fetch"], layout=worker.Layout(worker=tmp_path)) == int(case != "ok")
    assert target.read_bytes() == (BUNDLE_BYTES if case == "ok" else b"previous")
    if case == "ok":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert connect.call_count == int(case != "host")
    assert capsys.readouterr() == ("", "")

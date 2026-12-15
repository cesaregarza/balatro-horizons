"""Private release staging and worker transfers. No external network or provider."""

import hashlib
import io
import json
import logging
import stat
from contextlib import closing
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


class Anonymous:
    """Unsigned requests to the bucket, answered by a fake transport: 403 unless `status` or
    `answers` say otherwise. A GET's body raises if anything reads it."""

    def __init__(self, monkeypatch, status=403, answers=None):
        self.status, self.answers, self.requests = status, answers or {}, []
        client = spaces.httpx.Client
        transport = spaces.httpx.MockTransport(self.answer)

        def fake(**options):
            return client(transport=transport, **options)

        def one(method):
            def call(url, *, headers=None, **client_options):
                with fake(**client_options) as each:
                    return each.request(method, url, headers=headers)
            return call

        # Nothing reaches the network, whichever httpx entry point the code uses.
        monkeypatch.setattr(spaces.httpx, "Client", fake)
        for method in ("head", "get"):
            monkeypatch.setattr(spaces.httpx, method, one(method.upper()))

    def answer(self, request):
        self.requests.append(request)
        assert "authorization" not in request.headers and "X-Amz" not in str(request.url)
        assert request.url.host == CONFIG["bucket"] + ".nyc3.digitaloceanspaces.com"
        operation = (request.method, request.url.path.lstrip("/"), request.url.query.decode())
        if request.method == "GET" and operation[1]:
            assert request.headers["range"] == "bytes=0-0"
        status = self.answers.get(operation[::2] if operation[1] else operation, self.status)
        if request.method == "HEAD":
            return spaces.httpx.Response(status)
        return spaces.httpx.Response(status, stream=Unread())

    def operations(self):
        return [(r.method, r.url.path.lstrip("/"), r.url.query.decode()) for r in self.requests]

    def keys(self):
        return list(dict.fromkeys(key for _, key, _ in self.operations() if key))


class Unread(spaces.httpx.SyncByteStream):
    def __iter__(self):
        raise AssertionError("an anonymous check read a response body")


def test_stage_is_private_and_skips_matching_archives(tmp_path, monkeypatch, capsys):
    cloud = Cloud(tmp_path / "cloud")
    access = tmp_path / "access.yaml"
    access.write_text(json.dumps(cloud.access_file()))
    monkeypatch.setattr(spaces, "Checkout", lambda: cloud.wiring()["checkout"])
    client = Mock()
    monkeypatch.setattr(spaces, "publisher", lambda: (CONFIG["bucket"], client))
    anon = Anonymous(monkeypatch)
    client.head_object.side_effect = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": 404}, "Error": {"Code": "404"}}, "HeadObject")
    args = ["cloud", "stage", "--access-config", str(access), "--allow-provider-calls"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"bundle": "uploaded", "harness": "uploaded"}
    # The bucket's listing, then a HEAD and a ranged GET of each archive, all unsigned.
    assert anon.operations() == [("GET", "", "list-type=2"),
                                 *[(method, key, "") for key in anon.keys() for method in
                                   ("HEAD", "GET")]]
    assert len(anon.keys()) == 2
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
    anon.status = 200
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


@pytest.mark.parametrize("readable", [("GET", "", "list-type=2"), ("GET", ""), ("HEAD", "")],
                         ids=["bucket-listing", "object-get", "object-head"])
def test_stage_fails_unless_anonymous_listing_and_reads_are_each_denied(tmp_path, monkeypatch,
                                                                         capsys, readable):
    cloud = Cloud(tmp_path / "cloud")
    access = tmp_path / "access.yaml"
    access.write_text(json.dumps(cloud.access_file()))
    monkeypatch.setattr(spaces, "Checkout", lambda: cloud.wiring()["checkout"])
    client = Mock()
    monkeypatch.setattr(spaces, "publisher", lambda: (CONFIG["bucket"], client))
    client.head_object.side_effect = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": 404}, "Error": {"Code": "404"}}, "HeadObject")
    # HEAD alone was the old check: an object GET that succeeds must fail staging too.
    status = 206 if readable == ("GET", "") else 200
    Anonymous(monkeypatch, answers={readable: status})
    args = ["cloud", "stage", "--access-config", str(access), "--allow-provider-calls"]
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "SPACES_STAGE_FAILED"}


SENSITIVE = ("CanonicalRequest", "StringToSign", "Signature", "X-Amz-Signature",
             "Authorization", CONFIG["secret"])


def debug_everywhere(caplog):
    """The SDK's loggers at DEBUG, as a debugging operator might leave them."""
    for name in ("botocore", "botocore.auth", "botocore.endpoint", "urllib3"):
        caplog.set_level(logging.DEBUG, logger=name)
    return {name: logging.getLogger(name).level for name in ("botocore", "botocore.auth")}


def assert_sealed(caplog, levels):
    shown = "\n".join(record.getMessage() for record in caplog.records)
    assert not [word for word in SENSITIVE if word in shown], shown[:500]
    assert {name: logging.getLogger(name).level for name in levels} == levels


def test_signing_a_worker_read_logs_nothing_sensitive_even_at_sdk_debug(tmp_path, configured,
                                                                        caplog):
    levels = debug_everywhere(caplog)
    bundle = Cloud(tmp_path / "cloud").wiring()["access"].bundle
    signed = json.loads(spaces.ticket("nyc3", bundle.name, bundle))
    assert "X-Amz-Signature" in signed["url"]
    assert_sealed(caplog, levels)


def test_staging_requests_log_nothing_sensitive_even_at_sdk_debug(tmp_path, configured, caplog,
                                                                  monkeypatch):
    from botocore.awsrequest import AWSResponse
    from botocore.httpsession import URLLib3Session

    sent = []

    class Raw:
        def stream(self, *args, **kwargs):
            yield b""

    def send(session, request):
        sent.append(request)
        status = 404 if request.method == "HEAD" else 200
        return AWSResponse(request.url, status, {"Content-Length": "0"}, Raw())

    monkeypatch.setattr(URLLib3Session, "send", send)
    Anonymous(monkeypatch)
    data = b"synthetic archive"
    path = tmp_path / "archive.tar.gz"
    path.write_bytes(data)
    archive = SimpleNamespace(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
    levels = debug_everywhere(caplog)
    bucket, client = spaces.publisher()
    with closing(client):
        assert spaces.publish(client, bucket, archive, path) == "uploaded"
    assert [request.method for request in sent] == ["HEAD", "PUT"]
    assert all("authorization" in {name.lower() for name in r.headers} for r in sent)
    assert_sealed(caplog, levels)

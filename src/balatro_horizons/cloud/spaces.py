"""Stage immutable release archives once. Launchers only sign short-lived reads."""

import hashlib
import json
import logging
import os
import re
import tempfile
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx

from .harness import Checkout
from .preflight import bundle_matches

REGION = "nyc3"
HOST = f"{REGION}.digitaloceanspaces.com"
VARIABLE = "BH_WORKER_SPACES"
LIFETIME = 120
_private = ContextVar("spaces_private_request", default=False)


def _allow_diagnostic(record):
    return not _private.get()


@contextmanager
def _private_requests():
    # Logger filters aren't inherited by children. Guard the SDK emitters that
    # print canonical requests, signatures, headers and bodies, even on errors.
    # addFilter deduplicates, and concurrent calls never change each other's level.
    for name in ("botocore.auth", "botocore.endpoint", "botocore.parsers", "botocore.awsrequest",
                 "botocore.httpsession", "botocore.handlers", "botocore.utils",
                 "urllib3.connectionpool", "httpx", "httpcore.http11"):
        logging.getLogger(name).addFilter(_allow_diagnostic)
    token = _private.set(True)
    try:
        yield
    finally:
        _private.reset(token)


def credentials():
    values = json.loads(os.environ[VARIABLE])
    bucket, key, secret = values["bucket"], values["key_id"], values["secret"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket) or not key or not secret:
        raise ValueError("SPACES_CONFIG_INVALID")
    return bucket, key, secret


def object_key(archive):
    return f"worker/v1/{archive.sha256}"


def ticket(region, name, archive):
    """A single GET, only for pinned SSH stdin. No network or uploads during admission."""
    if region != REGION or not os.environ.get(VARIABLE):
        return None
    try:
        from botocore.auth import S3SigV4QueryAuth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials

        bucket, key, secret = credentials()
        request = AWSRequest(method="GET", url=f"https://{bucket}.{HOST}/{object_key(archive)}")
        with _private_requests():
            signer = S3SigV4QueryAuth(Credentials(key, secret), "s3", REGION, expires=LIFETIME)
            signer.add_auth(request)
        return json.dumps({"url": request.url, "name": name, "bytes": archive.bytes,
                           "sha256": archive.sha256}).encode()
    except Exception:
        # Even a signing failure must leave the existing SSH path available. Never log
        # the exception: it could include credentials or a signed request.
        return None


def publisher():
    import botocore.session
    from botocore.config import Config

    bucket, key, secret = credentials()
    config = Config(signature_version="s3v4", s3={"addressing_style": "virtual"},
                    request_checksum_calculation="when_required", proxies={},
                    connect_timeout=10, read_timeout=120, retries={"total_max_attempts": 2})
    return bucket, botocore.session.get_session().create_client(
        "s3", region_name=REGION, endpoint_url=f"https://{HOST}", config=config,
        aws_access_key_id=key, aws_secret_access_key=secret)


def require_private(bucket, path=""):
    """Exercise anonymous ListObjects and GetObject. Never consume a response body."""
    probes = ([{"headers": {"Range": "bytes=0-0"}}] if path else
              [{"params": {"max-keys": "1"}}, {"params": {"list-type": "2", "max-keys": "1"}}])
    for options in probes:
        with httpx.stream("GET", f"https://{bucket}.{HOST}/{path}", trust_env=False,
                          follow_redirects=False, timeout=10, **options) as response:
            if response.status_code != 403:
                raise ValueError("SPACES_PRIVACY_UNVERIFIED")


@_private_requests()
def publish(client, bucket, archive, path):
    """Only a private, matching object can satisfy a later release without a PUT."""
    from botocore.exceptions import ClientError

    target = {"Bucket": bucket, "Key": object_key(archive)}
    try:
        info = client.head_object(**target)
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        info = None
    if (info and info["ContentLength"] == archive.bytes
            and info["Metadata"].get("sha256") == archive.sha256):
        require_private(bucket, target["Key"])
        return "cached"
    # Hash the very bytes sent, even if the operator's bundle changed during staging.
    with path.open("rb") as source:
        body = source.read(archive.bytes + 1)
    if len(body) != archive.bytes or hashlib.sha256(body).hexdigest() != archive.sha256:
        raise ValueError("ARCHIVE_MISMATCH")
    client.put_object(**target, ACL="private", CacheControl="private, no-store",
                      Metadata={"sha256": archive.sha256}, Body=body)
    require_private(bucket, target["Key"])
    return "uploaded"


@_private_requests()
def stage(bundle):
    """Deployment only. No ledger, worker creation, models, certificates or game inputs."""
    checkout = Checkout()
    reasons = checkout.refusals()
    if reasons:
        raise ValueError(reasons[0])
    if not bundle_matches(bundle):
        raise ValueError("BUNDLE_MISMATCH")
    try:
        bucket, client = publisher()
        with tempfile.TemporaryDirectory() as directory, closing(client):
            require_private(bucket)
            path = Path(directory) / "harness.tar.gz"
            harness = checkout.pack(path)
            return {"bundle": publish(client, bucket, bundle, bundle.path),
                    "harness": publish(client, bucket, harness, path)}
    except Exception:
        raise ValueError("SPACES_STAGE_FAILED") from None

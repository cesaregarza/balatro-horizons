"""Stage immutable release archives once. Launchers only sign short-lived reads."""

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import httpx

from .harness import Checkout
from .preflight import bundle_matches

REGION = "nyc3"
HOST = f"{REGION}.digitaloceanspaces.com"
VARIABLE = "BH_WORKER_SPACES"
LIFETIME = 120
# The SDK and its HTTP library log canonical requests, strings to sign, signatures and
# signed headers at DEBUG.
SDK_LOGGERS = ("botocore", "urllib3")
_sealing = threading.Lock()


@contextmanager
def sealed_sdk_logs():
    """Hold the SDK's loggers and every logger under them at WARNING, so no record of a
    signing step is ever made, whatever level an operator set. One block at a time, so
    each restores exactly the levels it found."""
    with _sealing:
        names = [name for name in list(logging.root.manager.loggerDict)
                 if any(name == top or name.startswith(top + ".") for top in SDK_LOGGERS)]
        loggers = [logging.getLogger(name) for name in {*SDK_LOGGERS, *names}]
        levels = [logger.level for logger in loggers]
        for logger in loggers:
            logger.setLevel(logging.WARNING)
        try:
            yield
        finally:
            for logger, level in zip(loggers, levels, strict=True):
                logger.setLevel(level)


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
        with sealed_sdk_logs():
            S3SigV4QueryAuth(Credentials(key, secret), "s3", REGION,
                             expires=LIFETIME).add_auth(request)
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
    """Unsigned, each operation the bucket must deny: listing the bucket, or a HEAD and a
    one-byte GET of an object. No body is ever read, and no redirect followed."""
    checks = ([("GET", "?list-type=2", {})] if not path else
              [("HEAD", path, {}), ("GET", path, {"Range": "bytes=0-0"})])
    with httpx.Client(trust_env=False, timeout=10, follow_redirects=False) as client:
        for method, target, headers in checks:
            with client.stream(method, f"https://{bucket}.{HOST}/{target}",
                               headers=headers) as response:
                if response.status_code != 403:
                    raise ValueError("SPACES_PRIVACY_UNVERIFIED")


def publish(client, bucket, archive, path):
    """Only a private, matching object can satisfy a later release without a PUT."""
    from botocore.exceptions import ClientError

    target = {"Bucket": bucket, "Key": object_key(archive)}
    try:
        with sealed_sdk_logs():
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
    with sealed_sdk_logs():
        client.put_object(**target, ACL="private", CacheControl="private, no-store",
                          Metadata={"sha256": archive.sha256}, Body=body)
    require_private(bucket, target["Key"])
    return "uploaded"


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

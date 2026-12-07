"""Which ledger this is, and which ledger the launcher is deployed for.

A ledger's identity is minted once into its own directory: a random ledger ID, the
controller ID, and the filesystem and inode of the directory it was minted in. Two stores
with equal records are told apart by it, and a copy, identity file and all, reads as moved:
the copy's directory is another inode, or on another filesystem. The filesystem is named by
statvfs's ID, which on ext4 comes from the filesystem's UUID, so a disk that comes back
under another device number still reads as the same store. Only where a filesystem reports
no ID does the device number stand in.
"""

import json
import os
import secrets
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..access import AbsolutePath
from ..durable import durable_json, ensure_directory

IDENTITY_NAME = "identity.json"
LEDGER_ID = r"^[0-9a-f]{32}$"
IDENTIFIED = "IDENTIFIED"
UNIDENTIFIED = "CLOUD_LEDGER_UNIDENTIFIED"
MOVED = "CLOUD_LEDGER_IDENTITY_MOVED"
IDENTITY_BYTES = 4096


class LedgerIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ledger_id: str = Field(pattern=LEDGER_ID)
    controller_id: str = Field(min_length=1, max_length=40)
    filesystem: int = Field(ge=0)
    inode: int = Field(ge=0)
    minted_at: AwareDatetime


def browser_origin(origin):
    """The origin as a browser sends it, with the host name it names: https, a lower-case
    host, no path or trailing slash, and the port only when it isn't 443. Anything else is
    None, so it can be refused rather than compared and never matched."""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except (TypeError, ValueError):
        return None
    host = parts.hostname
    if parts.scheme != "https" or not host or parts.username is not None:
        return None
    canonical = f"https://{host}" + ("" if port in (None, 443) else f":{port}")
    return (canonical, host) if origin == canonical else None


class Deployment(BaseModel):
    """What the launcher is deployed for, written by the deploy and never by the dashboard:
    its data directory, settings and access files, the ledger it expects, and the passkey's
    relying party: the exact origin and its host name. The dashboard's loopback port is
    where the enrollment ceremony serves its page."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    data_dir: AbsolutePath
    settings: AbsolutePath
    access: AbsolutePath
    ledger_id: str = Field(pattern=LEDGER_ID)
    rp_id: str = Field(min_length=1, max_length=253)
    origin: str = Field(min_length=1, max_length=300)
    dashboard_port: int = Field(ge=1, le=65535)

    @model_validator(mode="after")
    def relying_party(self):
        found = browser_origin(self.origin)
        if found is None or found[1] != self.rp_id:
            raise ValueError("rp_id must be the host name of a browser-form origin")
        return self

    @property
    def ledger_root(self):
        return self.data_dir / "cloud"


def strict_object(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def strict_json(data):
    """JSON as the standard writes it: no repeated key, NaN or Infinity, which Python's
    reader would otherwise take."""
    return json.loads(data, object_pairs_hook=strict_object, parse_constant=refuse_constant)


def load_deployment(path):
    try:
        return Deployment.model_validate(strict_json(Path(path).read_bytes()))
    except (OSError, ValueError, ValidationError):
        raise ValueError("CLOUD_LAUNCH_DEPLOYMENT_INVALID") from None


def place(directory):
    """The filesystem and inode of `directory`."""
    status, filesystem = os.stat(directory), os.statvfs(directory).f_fsid
    return (filesystem or status.st_dev), status.st_ino


def read_identity(ledger_root):
    """The ledger's state and identity, read without creating anything: IDENTIFIED, or
    UNIDENTIFIED with no valid identity file, or MOVED when the file names another
    directory than the one it is in."""
    path = Path(ledger_root) / IDENTITY_NAME
    try:
        with path.open("rb") as stream:
            identity = LedgerIdentity.model_validate(strict_json(stream.read(IDENTITY_BYTES + 1)))
        here = place(ledger_root)
    except (OSError, ValueError, ValidationError):
        return UNIDENTIFIED, None
    if here != (identity.filesystem, identity.inode):
        return MOVED, identity
    return IDENTIFIED, identity


def ledger_view(ledger_root):
    """What status shows of the identity: the ledger ID only while the store is where it was
    minted, so a copy never shows the original's ID."""
    state, identity = read_identity(ledger_root)
    return {"id": identity.ledger_id if state == IDENTIFIED else None, "state": state}


def mint_identity(ledger_root, controller_id, now: datetime):
    """Mint the ledger's identity once; a ledger that has one keeps it."""
    path = Path(ledger_root) / IDENTITY_NAME
    if path.exists():
        raise ValueError("CLOUD_LEDGER_ALREADY_IDENTIFIED")
    ensure_directory(Path(ledger_root))
    filesystem, inode = place(ledger_root)
    identity = LedgerIdentity(ledger_id=secrets.token_hex(16), controller_id=controller_id,
                              filesystem=filesystem, inode=inode, minted_at=now)
    durable_json(path, identity.model_dump(mode="json"))
    return identity


def ledger_refusal(ledger_root, ledger_id, controller_id):
    """CONTROLLER_IDENTITY_MISMATCH unless the ledger at `ledger_root` is the one named, still
    where it was minted, and minted for this controller. Reading it creates nothing."""
    state, identity = read_identity(ledger_root)
    if (state != IDENTIFIED or identity.ledger_id != ledger_id
            or identity.controller_id != controller_id):
        return "CONTROLLER_IDENTITY_MISMATCH"
    return None


def identity_refusal(deployment, settings, ledger_id=None):
    """Whether the ledger's identity file, the deployment and the settings name one ledger,
    and, given one, the request's ledger too."""
    if ledger_id not in (None, deployment.ledger_id):
        return "CONTROLLER_IDENTITY_MISMATCH"
    return ledger_refusal(deployment.ledger_root, deployment.ledger_id, settings.controller_id)

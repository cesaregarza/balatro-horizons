"""The certificate store: a passed battery's certificate, kept on the controller host under
the bundle it certifies.

Once a passed battery's evidence is copied, the controller reads exactly three members
of the archive by name: the lock, the certificate and the certificate's record. Each read
is capped, and the archive is never unpacked. They are stored only when all four checks
hold, in this order: the certificate passed on Linux; its environment hash is the lock's
digest; the lock binds the bundle the controller pushed; and its native hash is the
fingerprint recorded at launch. They are stored owner-only under
`certified/<bundle sha256>/`: the record first, then the lock, then the certificate,
which selects them, as publish writes them. A later pass for the same bundle replaces
the selection, and the older records stay.
"""

import json
import re
import tarfile
from pathlib import Path

from balatro_horizons.storage.journal import digest

from .durable import durable_bytes

MEMBER_BYTES = 1 << 20
LOCK = "private/environment.lock.json"
CERTIFICATE = "private/capability-certificate.json"
RECORD = re.compile(r"private/capability-record-[0-9a-f]{32}\.json")


def certified_path(ledger_root, bundle_sha256):
    return Path(ledger_root) / "certified" / bundle_sha256


def store_certificate(archive_path, record, bundle_sha256, ledger_root):
    """Store a passed battery's certificate from its evidence archive: "stored", or the
    name of the check that failed, in which case nothing is stored."""
    try:
        (lock_data, lock), (certificate_data, certificate), record_member = read_members(
            archive_path)
        lock_digest = digest(lock)
    except (OSError, tarfile.TarError, ValueError, RecursionError):
        return "evidence_unreadable"
    if certificate.get("status") != "passed" or certificate.get("platform") != "linux":
        return "not_passed_on_linux"
    if certificate.get("environment_hash") != lock_digest:
        return "environment_hash_mismatch"
    if lock.get("bundle_sha256") != bundle_sha256:
        return "bundle_mismatch"
    if certificate.get("native_implementation_hash") != record.harness.native_fingerprint:
        return "native_hash_mismatch"
    directory = certified_path(ledger_root, bundle_sha256)
    name, data = record_member
    try:
        durable_bytes(directory / Path(name).name, data, private=True)
        durable_bytes(directory / Path(LOCK).name, lock_data, private=True)
        durable_bytes(directory / Path(CERTIFICATE).name, certificate_data, private=True)
    except OSError:
        return "certificate_unwritable"
    return "stored"


def read_members(path):
    """The lock and the certificate, each as its bytes and its value, and the
    certificate's record as its name and bytes. A member that is missing, repeated, not a
    regular file, over the cap or not a JSON object raises ValueError."""
    with tarfile.open(path, "r:gz") as archive:
        found = {}
        for member in archive:
            if member.name in (LOCK, CERTIFICATE) or RECORD.fullmatch(member.name):
                if member.name in found:
                    raise ValueError("repeated member")
                found[member.name] = member
        certificate = read_member(archive, found.get(CERTIFICATE))
        name = f"private/capability-record-{certificate[1].get('certificate_id')}.json"
        if not RECORD.fullmatch(name):
            raise ValueError("no certificate ID")
        kept = read_member(archive, found.get(name))
        return read_member(archive, found.get(LOCK)), certificate, (name, kept[0])


def read_member(archive, member):
    if member is None or not member.isfile() or member.size > MEMBER_BYTES:
        raise ValueError("member unreadable")
    data = archive.extractfile(member).read(MEMBER_BYTES + 1)
    if len(data) > MEMBER_BYTES:
        raise ValueError("member unreadable")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("member unreadable")
    return data, value

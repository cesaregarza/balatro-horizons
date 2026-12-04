"""The certificate store: a passed battery's certificate, kept on the controller host under
the bundle it certifies.

Once a passed battery's evidence is copied, the controller reads exactly three members
of the archive by name: the lock, the certificate and the certificate's record. Each read
is capped, and the archive is never unpacked. They are stored only when all five checks
hold, in this order: the record's bytes are the certificate's, as publish writes both
from one object; the certificate passed on Linux; its environment hash is the lock's
digest; the lock binds the bundle the controller pushed; and its native hash is the
fingerprint recorded at launch.

Each store makes a new generation under `certified/<bundle sha256>/generations/`, an
owner-only directory holding the record, the lock and the certificate exactly as read.
Nothing writes to a generation once its store is done. Only once the generation's files
are durable does the store replace the pointer, `selected.json`, to name it: the one
file a store replaces. A store that fails before that replace leaves the previous
selection whole, and any partly written generation stays where it is, named by nothing.
If the pointer is replaced but the sync of its directory then fails, the store returns
`selection_uncertain`: the pointer names the new generation now, but after a power loss
it may name the previous one again, or be absent if there was none. Both generations are
complete, so whichever one the pointer names is whole. A reader reads the pointer, then
only the generation it names.
"""

import json
import re
import tarfile
import tempfile
from pathlib import Path

from balatro_horizons.storage.journal import digest

from .durable import (
    ReplacedNotSynced,
    durable_bytes,
    durable_json,
    ensure_directory,
    sync_directory,
)

MEMBER_BYTES = 1 << 20
LOCK = "private/environment.lock.json"
CERTIFICATE = "private/capability-certificate.json"
RECORD = re.compile(r"private/capability-record-[0-9a-f]{32}\.json")
# The pointer naming the selected generation, beside the generations' directory.
SELECTED = "selected.json"


def certified_path(ledger_root, bundle_sha256):
    return Path(ledger_root) / "certified" / bundle_sha256


def store_certificate(archive_path, record, bundle_sha256, ledger_root):
    """Store a passed battery's certificate from its evidence archive as a new generation,
    then select it: "stored"; "selection_uncertain" when the pointer names the new
    generation but a power loss may undo that; or the name of the check or write that
    failed, in which case nothing new is selected and any previous selection stands."""
    try:
        (lock_data, lock), (certificate_data, certificate), record_member = read_members(
            archive_path)
        lock_digest = digest(lock)
    except (OSError, tarfile.TarError, ValueError, RecursionError):
        return "evidence_unreadable"
    record_name, record_data = record_member
    if record_data != certificate_data:
        return "record_mismatch"
    if certificate.get("status") != "passed" or certificate.get("platform") != "linux":
        return "not_passed_on_linux"
    if certificate.get("environment_hash") != lock_digest:
        return "environment_hash_mismatch"
    if lock.get("bundle_sha256") != bundle_sha256:
        return "bundle_mismatch"
    if certificate.get("native_implementation_hash") != record.harness.native_fingerprint:
        return "native_hash_mismatch"
    directory = certified_path(ledger_root, bundle_sha256)
    generations = directory / "generations"
    try:
        ensure_directory(generations)
        # Fresh and owner-only; its entry is durable before any file goes in.
        generation = Path(tempfile.mkdtemp(prefix=f"{record.run_id}.", dir=generations))
        sync_directory(generations)
        durable_bytes(generation / Path(record_name).name, record_data, private=True)
        durable_bytes(generation / Path(LOCK).name, lock_data, private=True)
        durable_bytes(generation / Path(CERTIFICATE).name, certificate_data, private=True)
    except OSError:
        # ReplacedNotSynced included: the pointer is untouched, so the selection stands.
        return "certificate_unwritable"
    # A block of its own, so that only the pointer's unsynced replace reads as uncertain.
    try:
        durable_json(directory / SELECTED, {"generation": generation.name}, private=True)
    except ReplacedNotSynced:
        return "selection_uncertain"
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

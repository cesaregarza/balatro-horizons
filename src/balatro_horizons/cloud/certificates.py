"""The certificate store: a passed battery's certificate, kept on the controller host under
the bundle it certifies.

Once a passed battery's evidence is copied, the controller reads exactly four members
of the archive by name: the lock, the certificate, the certificate's record and the pairs
audit. Each read is capped, and the archive is never unpacked. They are stored only when
all the checks hold, in this order: the record's bytes are the certificate's, as publish
writes both from one object; the certificate passed on Linux; its environment hash is the lock's
digest; the lock binds the bundle the controller pushed; its native hash is the
fingerprint recorded at launch; and its profile-only pairs are the committed ones, backed
by the audit.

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

A play launch is that reader. It reads the certificate selected for the bundle it pushes,
with its lock and its record, and refuses before anything is recorded unless every check
the store made still holds, in the store's order, and the certificate would pass the run
gate on the Droplet for this harness and the episode's deck and stake.
"""

import hashlib
import json
import os
import re
import stat
import tarfile
import tempfile
from pathlib import Path

from balatro_horizons.evidence.profile_pairs import (
    PAIRS_ARTIFACT,
    PAIRS_SCOPE,
    profile_only_pair,
    validate_pair_audit,
)
from balatro_horizons.evidence.stages import BASE_PAIRS, PROFILE_ONLY_PAIRS
from balatro_horizons.storage.journal import digest

from .durable import (
    ReplacedNotSynced,
    durable_bytes,
    durable_json,
    ensure_directory,
    sync_directory,
)
from .ledger import CertificateUsed

MEMBER_BYTES = 1 << 20
LOCK = "private/environment.lock.json"
CERTIFICATE = "private/capability-certificate.json"
RECORD = re.compile(r"private/capability-record-[0-9a-f]{32}\.json")
# The pointer naming the selected generation, beside the generations' directory.
SELECTED = "selected.json"
GENERATION = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class CertificateRefused(ValueError):
    """The selected certificate cannot run this launch's episode; the message is the code."""


def certified_path(ledger_root, bundle_sha256):
    return Path(ledger_root) / "certified" / bundle_sha256


def generation_file(ledger_root, bundle_sha256, generation, member):
    """A stored generation's copy of `member`, one of the archive members it keeps."""
    return (certified_path(ledger_root, bundle_sha256) / "generations" / generation
            / Path(member).name)


def store_certificate(archive_path, record, bundle_sha256, ledger_root):
    """Store a passed battery's certificate from its evidence archive as a new generation,
    then select it: "stored"; "selection_uncertain" when the pointer names the new
    generation but a power loss may undo that; or the name of the check or write that
    failed, in which case nothing new is selected and any previous selection stands."""
    try:
        (lock_data, lock), (certificate_data, certificate), record_member, audit = read_members(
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
    refusal = profile_only_refusal(certificate, lock_digest, audit,
                                   record.harness.native_fingerprint)
    if refusal:
        return refusal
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


def profile_only_refusal(certificate, lock_digest, audit, native_fingerprint):
    """The outcome that refuses a certificate whose profile-only pairs are not what the
    battery measured, or None. `configurations` holds Red's pairs alone, so no run can play
    a pair certified for its start and profile only; the listed pairs must be the committed
    ones, and their profiles those of an audit that is the certificate's own report, taken
    against this lock and native implementation. Its profiles are those pairs' and Red's,
    and no others."""
    listed = certificate.get("profile_only_pairs")
    recorded = certificate.get("profile_hashes")
    measured = {f"{deck}/{stake}" for deck, stake in (*BASE_PAIRS, *PROFILE_ONLY_PAIRS)}
    if certificate.get("configurations") != [list(pair) for pair in BASE_PAIRS] or not (
            isinstance(recorded, dict) and set(recorded) == measured) or not (
            isinstance(listed, dict)
            and listed.get("pairs") == [list(pair) for pair in PROFILE_ONLY_PAIRS]
            and listed.get("restoration_certified") is False
            and listed.get("scope") == PAIRS_SCOPE and listed.get("artifact") == PAIRS_ARTIFACT):
        return "pairs_mismatch"
    if digest(audit) != listed.get("report_hash"):
        return "pair_audit_mismatch"
    try:
        profiles = validate_pair_audit(audit, lock_digest, native_fingerprint)
    except ValueError:
        return "pair_audit_mismatch"
    if any(recorded.get(k) != v for k, v in profiles.items()):
        return "pair_audit_mismatch"
    return None


def read_members(path):
    """The lock and the certificate, each as its bytes and its value, the certificate's
    record as its name and bytes, and the pairs audit's value. A member that is missing,
    repeated, not a regular file, over the cap or not a JSON object raises ValueError."""
    with tarfile.open(path, "r:gz") as archive:
        found = {}
        for member in archive:
            if member.name in (LOCK, CERTIFICATE, PAIRS_ARTIFACT) or RECORD.fullmatch(member.name):
                if member.name in found:
                    raise ValueError("repeated member")
                found[member.name] = member
        certificate = read_member(archive, found.get(CERTIFICATE))
        name = record_name(certificate[1])
        kept = read_member(archive, found.get(name))
        return (read_member(archive, found.get(LOCK)), certificate, (name, kept[0]),
                read_member(archive, found.get(PAIRS_ARTIFACT))[1])


def record_name(certificate):
    """The certificate's record, named for its ID as publish names it."""
    name = f"private/capability-record-{certificate.get('certificate_id')}.json"
    if not RECORD.fullmatch(name):
        raise ValueError("no certificate ID")
    return name


def read_member(archive, member):
    if member is None or not member.isfile() or member.size > MEMBER_BYTES:
        raise ValueError("member unreadable")
    data = archive.extractfile(member).read(MEMBER_BYTES + 1)
    if len(data) > MEMBER_BYTES:
        raise ValueError("member unreadable")
    return data, json_object(data)


def json_object(data):
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("not a JSON object")
    return value


def selected_certificate(ledger_root, bundle_sha256, harness, configuration, profile_only=False):
    """The certificate selected for the bundle, read as the pointer, then only the
    generation it names: checked again as the store checked it, then as the run gate will
    check it against `harness` and the episode's (deck, stake) `configuration`;
    `profile_only` also admits a pair certified for its start and profile only. Returns
    what the run records; refuses with the first check that fails."""
    directory = ("certified", bundle_sha256)
    try:
        pointer = json_object(read_capped(ledger_root, (*directory, SELECTED)))
    except FileNotFoundError:
        raise CertificateRefused("CERTIFICATE_NOT_SELECTED") from None
    except (OSError, ValueError, RecursionError):
        raise CertificateRefused("CERTIFICATE_UNREADABLE") from None
    generation = pointer.get("generation")
    try:
        if not isinstance(generation, str) or not GENERATION.fullmatch(generation):
            raise ValueError("no generation named")
        found = (*directory, "generations", generation)
        data = read_capped(ledger_root, (*found, Path(CERTIFICATE).name))
        certificate = json_object(data)
        record = read_capped(ledger_root, (*found, Path(record_name(certificate)).name))
        lock = json_object(read_capped(ledger_root, (*found, Path(LOCK).name)))
        lock_digest = digest(lock)
    except (OSError, ValueError, RecursionError):
        raise CertificateRefused("CERTIFICATE_UNREADABLE") from None
    if record != data:
        raise CertificateRefused("CERTIFICATE_RECORD_MISMATCH")
    check_selected(certificate, lock, lock_digest, bundle_sha256, harness, configuration,
                   profile_only)
    return CertificateUsed(generation=generation, bytes=len(data),
                           sha256=hashlib.sha256(data).hexdigest())


def check_selected(certificate, lock, lock_digest, bundle_sha256, harness, configuration,
                   profile_only=False):
    """The store's checks after the record's, in its order, then the harness's and the
    episode's, which the run gate makes too; each refused by its own code."""
    if certificate.get("status") != "passed" or certificate.get("platform") != "linux":
        raise CertificateRefused("CERTIFICATE_NOT_PASSED_ON_LINUX")
    if (certificate.get("environment_hash") != lock_digest
            or lock.get("bundle_sha256") != bundle_sha256):
        raise CertificateRefused("CERTIFICATE_LOCK_MISMATCH")
    if certificate.get("native_implementation_hash") != harness.native_fingerprint:
        raise CertificateRefused("CERTIFICATE_HARNESS_MISMATCH")
    configurations = certificate.get("configurations")
    profiles = certificate.get("profile_hashes")
    profile = profiles.get("/".join(configuration)) if isinstance(profiles, dict) else None
    listed = isinstance(configurations, list) and list(configuration) in configurations
    if (not (listed or (profile_only and profile_only_pair(certificate, configuration)))
            or not isinstance(profile, str) or not SHA256.fullmatch(profile)):
        raise CertificateRefused("CERTIFICATE_CONFIGURATION_MISSING")


def read_capped(root, names):
    """A regular file's bytes, reached from `root` one name at a time without following a
    link. Over the cap, or anything but a regular file, raises ValueError."""
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in names[:-1]:
            following = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        # A pipe in the file's place cannot block the open.
        found = os.open(names[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=descriptor)
    finally:
        os.close(descriptor)
    with os.fdopen(found, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("not a regular file")
        data = stream.read(MEMBER_BYTES + 1)
    if len(data) > MEMBER_BYTES:
        raise ValueError("over the cap")
    return data

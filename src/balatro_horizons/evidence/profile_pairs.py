"""Judge the profile-only pairs audit; pure, so any stage can call it without the game."""

import re
from collections import Counter

from balatro_horizons.evidence.configurations import CHECKS
from balatro_horizons.evidence.stages import PROFILE_ONLY_PAIRS

KIND = "profile_only_pairs_audit_v1"
PAIRS_ARTIFACT = "reports/verification/runtime-audit-pairs.json"
# What the listed pairs are certified for: their start and profile, never restoration.
PAIRS_SCOPE = "initial_configuration_and_profile"
_KEYS = {"schema_version", "kind", "fresh_processes", "environment_hash",
         "native_implementation_hash", "pairs", "cases", "profile_stable"}
_ROW_KEYS = {"process", "deck", "stake", "observed_deck", "observed_stake", "phase", "checks",
             "profile_hash"}
_HASH = re.compile(r"[0-9a-f]{64}")


def profile_only_pair(certificate, pair) -> bool:
    """Whether `pair` is a committed profile-only pair that the certificate lists as certified
    for its start and profile only, with a recorded profile."""
    listed = certificate.get("profile_only_pairs")
    profiles = certificate.get("profile_hashes")
    profile = profiles.get("/".join(pair)) if isinstance(profiles, dict) else None
    return (tuple(pair) in PROFILE_ONLY_PAIRS and isinstance(profile, str) and _HASH.fullmatch(profile) is not None
            and isinstance(listed, dict) and listed.get("restoration_certified") is False
            and listed.get("scope") == PAIRS_SCOPE and isinstance(listed.get("pairs"), list)
            and list(pair) in listed["pairs"])


def _fail(code):
    raise ValueError(code)


def validate_pair_audit(audit, lock_hash, native_hash) -> dict:
    """Return ``{"DECK/STAKE": profile_hash}`` for each listed pair, or refuse.

    The listed pairs are measured for their starting configuration and profile only, so the
    audit is accepted only when it is closed and names exactly the committed list (a resume
    across a changed list must not reuse it), each of the battery's two fresh processes
    measured every listed pair once with the requested deck and stake at the blind selection, all processes agree on each
    profile, and it was taken against the current lock and native implementation. Refusals:
    PROFILE_PAIRS_MISMATCH (shape, list, checks or hash format), PROFILE_DRIFT (coverage,
    observation or profile instability) and STALE_PROFILE_EVIDENCE (lock or native hash).
    """
    if not isinstance(audit, dict) or set(audit) != _KEYS or audit["kind"] != KIND \
            or audit["schema_version"] != 1 or audit["pairs"] != list(map(list, PROFILE_ONLY_PAIRS)) \
            or not isinstance(audit["cases"], list) or not isinstance(audit["profile_stable"], dict) \
            or set(audit["profile_stable"]) != {f"{deck}/{stake}" for deck, stake in PROFILE_ONLY_PAIRS} \
            or type(audit["fresh_processes"]) is not int:
        _fail("PROFILE_PAIRS_MISMATCH")
    rows = audit["cases"]
    if any(not isinstance(row, dict) or set(row) != _ROW_KEYS or row["checks"] != CHECKS
           or type(row["process"]) is not int
           or not all(isinstance(row[key], str) for key in ("deck", "stake", "profile_hash"))
           or not _HASH.fullmatch(row["profile_hash"])
           for row in rows):
        _fail("PROFILE_PAIRS_MISMATCH")
    if audit["environment_hash"] != lock_hash or audit["native_implementation_hash"] != native_hash:
        _fail("STALE_PROFILE_EVIDENCE")
    processes = audit["fresh_processes"]
    if processes != 2 or len(rows) != processes * len(PROFILE_ONLY_PAIRS) \
            or Counter((row["process"], row["deck"], row["stake"]) for row in rows) != Counter(
                (n, deck, stake) for n in range(1, processes + 1) for deck, stake in PROFILE_ONLY_PAIRS) \
            or any((row["observed_deck"], row["observed_stake"]) != (row["deck"], row["stake"])
                   or row["phase"] != "BLIND_SELECT" for row in rows):
        _fail("PROFILE_DRIFT")
    profiles = {}
    for deck, stake in PROFILE_ONLY_PAIRS:
        key = f"{deck}/{stake}"
        hashes = {row["profile_hash"] for row in rows if (row["deck"], row["stake"]) == (deck, stake)}
        if len(hashes) != 1 or audit["profile_stable"].get(key) is not True:
            _fail("PROFILE_DRIFT")
        profiles[key] = hashes.pop()
    return profiles

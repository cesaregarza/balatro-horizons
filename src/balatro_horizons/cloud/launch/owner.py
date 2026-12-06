"""The owner's passkey: enrolled once, in person, and checked on every confirmation, first by
the dashboard and then by the launcher, which alone acts on one.

A confirmation is checked in a fixed order, and the first check that fails is named: its
shape, its type, the challenge, the full origin, the RP ID, the user-present and
user-verified flags, the credential, and the signature. The named checks run first so a
refusal says why; the library's own verification then has the final word. Its default origin
check ignores the port, so it gets an exact comparison with the configured origin instead.
The signature counter is never read: a synced passkey commonly reports zero every time.
"""

import hashlib
import hmac
import json
import re
from datetime import datetime

from fido2 import cbor
from fido2.cose import CoseKey
from fido2.server import Fido2Server
from fido2.utils import websafe_decode, websafe_encode
from fido2.webauthn import (
    AttestedCredentialData,
    AuthenticatorData,
    UserVerificationRequirement,
)
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from ..durable import durable_json
from .identity import strict_json
from .records import challenge

B64URL = r"^[A-Za-z0-9_-]*$"
OWNER_BYTES = 1 << 16
UP, UV, BE, BS, AT = 0x01, 0x04, 0x08, 0x10, 0x40
CREDENTIAL_KEYS = {"id", "rawId", "type", "response", "clientExtensionResults",
                   "authenticatorAttachment"}
RESPONSE_PARTS = {"get": ("clientDataJSON", "authenticatorData", "signature"),
                  "create": ("clientDataJSON", "attestationObject")}


class Owner(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    credential_id: str = Field(min_length=1, max_length=1400, pattern=B64URL)
    # The credential's COSE public key, base64url.
    public_key: str = Field(min_length=1, max_length=4096, pattern=B64URL)
    rp_id: str
    origin: str
    aaguid: str = Field(pattern=r"^[0-9a-f]{32}$")
    # For information only: whether the passkey may sync, and whether it is synced.
    backup_eligible: bool
    backup_state: bool
    enrolled_at: AwareDatetime


def owner_path(paths):
    return paths.owner / "owner.json"


def read_owner(paths):
    """The enrolled owner, or None when there is none or the file can't be read as one."""
    try:
        with owner_path(paths).open("rb") as stream:
            return Owner.model_validate(strict_json(stream.read(OWNER_BYTES + 1)))
    except (OSError, ValueError, ValidationError):
        return None


def save_owner(paths, owner):
    durable_json(owner_path(paths), owner.model_dump(mode="json"), private=True)


def request_options(owner, terms, now):
    """What the browser passes to navigator.credentials.get: the record's challenge, the
    enrolled credential alone, user verification required, and a timeout running to the
    expiry."""
    left = max(0, int((datetime.fromisoformat(terms["expires_at"]) - now).total_seconds()))
    return {"challenge": websafe_encode(challenge(terms)), "rpId": owner.rp_id,
            "allowCredentials": [{"type": "public-key", "id": owner.credential_id}],
            "userVerification": "required", "timeout": left * 1000}


class Refused(ValueError):
    """A named check failed; the message is its name."""


def decoded(value):
    if not isinstance(value, str) or not re.fullmatch(B64URL, value) or len(value) % 4 == 1:
        raise Refused("shape")
    return websafe_decode(value)


def parsed(response, ceremony):
    """The parts every check reads, from the standard JSON form, or Refused("shape")."""
    if (not isinstance(response, dict) or not {"id", "rawId", "type", "response"} <= set(response)
            or not set(response) <= CREDENTIAL_KEYS or response["type"] != "public-key"
            or response["id"] != response["rawId"]
            or not isinstance(response.get("clientExtensionResults", {}), dict)
            or not isinstance(response["response"], dict)):
        raise Refused("shape")
    raw_id = decoded(response["rawId"])
    parts = {name: decoded(response["response"].get(name)) for name in RESPONSE_PARTS[ceremony]}
    try:
        client = json.loads(parts["clientDataJSON"].decode("utf8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("shape") from None
    if (not isinstance(client, dict)
            or not all(isinstance(client.get(key), str) for key in ("type", "challenge", "origin"))
            or not 1 <= len(raw_id) <= 1023):
        raise Refused("shape")
    return raw_id, client, parts


def checked_client(client, ceremony, expected_challenge, origin):
    if client["type"] != f"webauthn.{ceremony}":
        raise Refused("type")
    if not hmac.compare_digest(decoded_or_empty(client["challenge"]), expected_challenge):
        raise Refused("challenge")
    if client["origin"] != origin or client.get("crossOrigin", False) is not False:
        raise Refused("origin")


def decoded_or_empty(value):
    try:
        return decoded(value)
    except Refused:
        return b""


def checked_flags(auth_data, rp_id):
    if len(auth_data) < 37:
        raise Refused("shape")
    if not hmac.compare_digest(auth_data[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise Refused("rp_id")
    if not auth_data[32] & UP:
        raise Refused("user_present")
    if not auth_data[32] & UV:
        raise Refused("user_verified")


def server_for(rp_id, origin):
    return Fido2Server({"id": rp_id, "name": rp_id}, attestation="none",
                       verify_origin=lambda found: found == origin)


def required_state(expected_challenge):
    return {"challenge": websafe_encode(expected_challenge),
            "user_verification": UserVerificationRequirement.REQUIRED}


def confirmation_refusal(owner, origin, rp_id, terms, assertion):
    """The first check the assertion fails, by name, or None when the owner's passkey signed
    this record's challenge at this origin with user verification."""
    if owner is None:
        return "credential"
    expected = challenge(terms)
    try:
        raw_id, client, parts = parsed(assertion, "get")
        checked_client(client, "get", expected, origin)
        checked_flags(parts["authenticatorData"], rp_id)
        if not hmac.compare_digest(raw_id, decoded(owner.credential_id)):
            raise Refused("credential")
    except Refused as refused:
        return str(refused)
    credential = AttestedCredentialData.create(
        bytes.fromhex(owner.aaguid), raw_id, CoseKey.parse(cbor.decode(decoded(owner.public_key))))
    try:
        server_for(rp_id, origin).authenticate_complete(required_state(expected), [credential],
                                                        assertion)
    except Exception:
        # The bytes come from the browser, so whatever the library raises on them, as on
        # flags that promise data the authenticator data doesn't hold, is a refusal.
        return "signature"
    return None


def registration_refusal(origin, rp_id, expected_challenge, registration):
    """For the enrollment ceremony: the first check the new passkey's registration fails, as
    a pair of None and its name, or the verified authenticator data and None."""
    try:
        _, client, parts = parsed(registration, "create")
        checked_client(client, "create", expected_challenge, origin)
        attestation = cbor.decode(parts["attestationObject"])
        auth_data = attestation["authData"] if isinstance(attestation, dict) else None
        if not isinstance(auth_data, bytes):
            raise Refused("shape")
        checked_flags(auth_data, rp_id)
        if not auth_data[32] & AT:
            raise Refused("shape")
    except Refused as refused:
        return None, str(refused)
    except Exception:
        return None, "shape"
    try:
        verified = server_for(rp_id, origin).register_complete(required_state(expected_challenge),
                                                               registration)
    except Exception:
        return None, "attestation"
    return verified, None


def owner_from(verified: AuthenticatorData, rp_id, origin, now):
    credential = verified.credential_data
    return Owner(credential_id=websafe_encode(credential.credential_id),
                 public_key=websafe_encode(cbor.encode(dict(credential.public_key))),
                 rp_id=rp_id, origin=origin, aaguid=bytes(credential.aaguid).hex(),
                 backup_eligible=bool(verified.flags & BE), backup_state=bool(verified.flags & BS),
                 enrolled_at=now)

"""The enrollment ceremony: the owner, in person, at the owner's own terminal, with the
dashboard stopped for a few minutes.

It binds the dashboard's loopback port first, so the phone reaches it at the dashboard's
usual address, and stops if the port is taken. It prints a one-time code in the terminal
only, and serves one page from this checkout. The phone opens that address, enters the code
and creates a passkey with user verification. The command checks the code, the exact origin,
the RP ID and the UV flag, stops after one registration it verified, shows the new passkey's
ID and asks `[y/N]` in the terminal. Only `y`, in either case, saves it; any other answer,
`yes` or an empty line included, saves nothing. Running it again replaces the
passkey, which is also how one is revoked. A synced passkey carries no attestation, so
nothing here can tell a phone's key from a software one: what stands behind the passkey is
the owner being there, with the code and the phone.
"""

import hmac
import json
import secrets
import socket
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fido2.utils import websafe_encode
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .owner import owner_from, registration_refusal, save_owner
from .records import LaunchPaths

HERE = Path(__file__).parent
ATTEMPTS = 5
BODY_BYTES = 1 << 16
TIMEOUT_MS = 300_000
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
           "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' "
                                      "'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"}


def emit(payload, code=0):
    print(json.dumps(payload, sort_keys=True), flush=True)
    return code


def bound(port):
    """The dashboard's loopback port, bound before anything else is shown."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("localhost", port))
    except OSError:
        sock.close()
        raise
    return sock


class Ceremony:
    """One enrollment: a one-time code, compared in constant time and tried a few times at
    most, one challenge at a time, and the first registration that passes every check."""

    def __init__(self, deployment, clock):
        self.deployment = deployment
        self.clock = clock
        self.code = f"{secrets.randbelow(10**8):08d}"
        self.attempts = 0
        self.challenge = None
        self.owner = None
        self.server = None
        self.app = self.build()

    def stop(self):
        if self.server is not None:
            self.server.should_exit = True

    def accepted(self, code):
        if self.attempts >= ATTEMPTS:
            return False
        if isinstance(code, str) and hmac.compare_digest(code.encode(), self.code.encode()):
            return True
        self.attempts += 1
        if self.attempts >= ATTEMPTS:
            self.stop()
        return False

    def build(self):
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=[self.deployment.rp_id])

        @app.middleware("http")
        async def guard(request: Request, call_next):
            origin = request.headers.get("origin")
            if request.method != "GET" and origin != self.deployment.origin:
                return JSONResponse({"error": "ORIGIN_FORBIDDEN"}, 403, headers=HEADERS)
            response = await call_next(request)
            response.headers.update(HEADERS)
            return response

        @app.get("/")
        def page():
            return FileResponse(HERE / "enroll.html", media_type="text/html")

        @app.get("/enroll.js")
        def script():
            return FileResponse(HERE / "enroll.js", media_type="text/javascript")

        @app.post("/enroll/options")
        async def options(request: Request):
            body = await small_json(request)
            if not self.accepted(body.get("code")):
                return JSONResponse({"error": "ENROLL_CODE_INVALID"}, 403)
            self.challenge = secrets.token_bytes(32)
            return self.creation_options()

        @app.post("/enroll/register")
        async def register(request: Request):
            body = await small_json(request)
            if not self.accepted(body.get("code")) or self.challenge is None:
                return JSONResponse({"error": "ENROLL_CODE_INVALID"}, 403)
            verified, check = registration_refusal(self.deployment.origin, self.deployment.rp_id,
                                                   self.challenge, body.get("credential"))
            if check:
                return JSONResponse({"error": "OWNER_REGISTRATION_INVALID", "check": check}, 400)
            self.owner = owner_from(verified, self.deployment.rp_id, self.deployment.origin,
                                    self.clock())
            self.stop()
            return {"credential_id": self.owner.credential_id}

        return app

    def creation_options(self):
        return {"challenge": websafe_encode(self.challenge),
                "rp": {"id": self.deployment.rp_id, "name": "Dashboard launches"},
                "user": {"id": websafe_encode(secrets.token_bytes(16)), "name": "owner",
                         "displayName": "Owner"},
                "pubKeyCredParams": [{"type": "public-key", "alg": -7},
                                     {"type": "public-key", "alg": -257}],
                "authenticatorSelection": {"residentKey": "preferred",
                                           "userVerification": "required"},
                "attestation": "none", "timeout": TIMEOUT_MS}


async def small_json(request):
    """The body as a JSON object, or nothing when it isn't one. Anyone who reaches the page can
    send a body before any code is checked, so reading stops once it runs past the cap."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > BODY_BYTES:
            return {}
    try:
        body = json.loads(data)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def enroll(deployment, *, clock):
    try:
        sock = bound(deployment.dashboard_port)
    except OSError:
        return emit({"error": "OWNER_ENROLL_PORT_BUSY"}, 1)
    ceremony = Ceremony(deployment, clock)
    print(f"On your phone, open {deployment.origin} and enter the code {ceremony.code}",
          flush=True)
    server = uvicorn.Server(uvicorn.Config(ceremony.app, log_level="warning"))
    ceremony.server = server
    try:
        server.run(sockets=[sock])
    finally:
        sock.close()
    if ceremony.owner is None:
        return emit({"error": "OWNER_NOT_ENROLLED"}, 1)
    print(f"New passkey: {ceremony.owner.credential_id}", flush=True)
    answer = input("Save this passkey as the owner's, replacing any other? [y/N] ")
    if answer.strip().lower() != "y":
        return emit({"saved": False}, 1)
    save_owner(LaunchPaths(deployment.ledger_root), ceremony.owner)
    return emit({"saved": True, "credential_id": ceremony.owner.credential_id})

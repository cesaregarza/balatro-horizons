"""The model proxy: a model run's only way to its provider, holding the key on the controller.

It lives in the launch's controller process and dies with it; a restarted controller never
restarts it. It serves one request at a time on a unix socket only the controller's user can
open, in an owner-only directory under the ledger. The worker reaches it through the run's
SSH tunnel, with the run's token where the key would be.

A paid request passes, in order: the token, compared in constant time; the run still
admitting; the path and method; the size cap; the shape checks; an attempt ID never seen
before; then a reservation of its worst case, recorded in the spend file before anything
goes upstream. Claude calls reserve the configured input and output limits. OpenAI calls
reserve the context ceiling for verified reasoning replay or use the controller's count.
The proxy sends the attempt once and passes on the stream as it arrives. It reads to
the end even if the worker has gone and settles the attempt from the final usage.

A count call from the worker passes the same token, admission, path, size and shape checks
and a rate limit, and goes upstream once with no reservation: counts are free.

No request body, header, key or token is logged. A live benchmark keeps completed
replies for each chosen move in a private, unnamed file until the position ends.
"""

import hashlib
import hmac
import json
import math
import os
import re
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx

from balatro_horizons.config import (
    INPUT_TOKEN_SAFETY_MARGIN,
    PROVIDER_MESSAGE_BYTES,
    PROVIDER_TIMEOUT_SECONDS,
)
from balatro_horizons.harness.transport import anthropic, openai, runtime_type
from balatro_horizons.harness.transport.base import ATTEMPT_HEADER, PREFLIGHT_PATH, PROGRESS_PATH
from balatro_horizons.harness.transport.errors import ProviderFailure
from balatro_horizons.harness.transport.sse import events, strict_json
from balatro_horizons.results.screen import leaks

from . import claude_checks
from .model_checks import (
    UNSUPPORTED,
    Refused,
    check_count,
    check_paid,
    digest,
    reasoning_items,
    unsupported,
)
from .model_spend import SpendRefused, ceiling_charges, count_charges, micro_usd

# The teardown's fence waits this long for an attempt in flight.
FENCE_SECONDS = 10
# Count calls forwarded for the worker in any window.
COUNT_CALLS, COUNT_WINDOW_SECONDS = 30, 60
COUNT_BYTES = 64 * 1024
# The check behind a failed count, by the route that asked for it. A worker's count call
# passes back whatever status and answer came, so only the reservation's own count can
# refuse on them.
COUNT_CHECKS = {
    "worker": {"transport": "count_transport.worker", "oversize": "count_oversize.worker"},
    "reservation": {"transport": "count_transport.reservation",
                    "oversize": "count_oversize.reservation",
                    "status": "count_status.reservation", "answer": "count_answer.reservation"},
}
# A worker that sends nothing for this long is dropped.
WORKER_SECONDS = 30
ACCEPT_SECONDS = 0.2
ATTEMPT_ID = re.compile(r"[0-9a-f]{32}")
LENGTH = re.compile(r"[0-9]{1,12}")
# The response headers the harness reads; no other header is passed on.
RELAYED_HEADERS = ("content-type", "retry-after")
# The status each answer carries; any other code is 403.
STATUS = {
    "MODEL_TOKEN_REFUSED": 401, "MODEL_PATH_REFUSED": 404, "MODEL_METHOD_REFUSED": 405,
    "MODEL_REQUEST_TOO_LARGE": 413, UNSUPPORTED: 400, "MODEL_ATTEMPT_MISSING": 400,
    "MODEL_ATTEMPT_DUPLICATE": 409, "MODEL_COUNT_RATE": 429, "MODEL_COUNT_UNAVAILABLE": 503,
    "MODEL_UPSTREAM_UNREACHABLE": 503, "MODEL_UPSTREAM_LOST": 502,
}


def upstream_client():
    """One call per attempt: no retry, no redirect and no proxy from the environment."""
    return httpx.Client(transport=httpx.HTTPTransport(retries=0),
                        timeout=httpx.Timeout(PROVIDER_TIMEOUT_SECONDS), trust_env=False,
                        follow_redirects=False)


def encode(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


class ModelProxy:
    def __init__(self, book, model, limits, key, token, socket_path, *, upstream=None,
                 monotonic=time.monotonic, private_seed=None, progress=None):
        self.book, self.model, self.limits = book, model, limits
        self.progress = progress
        self.last_count = None
        self.key = key
        # Compare in the same JSON encoding even for punctuation in supplied panels.
        self._private_seed = encode(private_seed)[1:-1].decode() if private_seed else None
        self.runtime = runtime_type(model.provider)
        self.claude = model.provider == "anthropic"
        self.paid_path = httpx.URL(self.runtime.endpoint).path
        self.count_path = httpx.URL(self.runtime.count_endpoint).path
        self.auth_header = "x-api-key" if self.claude else "Authorization"
        self.auth = self.runtime.headers(token)[self.auth_header].encode("latin-1")
        self.socket_path = Path(socket_path)
        self.upstream = upstream or upstream_client()
        self.monotonic = monotonic
        self.counts = deque()
        self._listener = None
        self._idle = threading.Event()
        self._idle.set()

    def start(self):
        """Listen on the socket, owner-only in an owner-only directory, and serve in the
        background."""
        self.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.socket_path.parent, 0o700)
        self.socket_path.unlink(missing_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous = os.umask(0o177)
        try:
            listener.bind(str(self.socket_path))
        finally:
            os.umask(previous)
        listener.listen(4)
        listener.settimeout(ACCEPT_SECONDS)
        self._listener = listener
        threading.Thread(target=self._serve, name="model-proxy", daemon=True).start()

    def close(self):
        """The teardown's spending fence. Admission closes and every attempt not yet sent is
        released, in one step under the book's lock, so a request that comes to its handoff
        after that is refused as closed and never sent. An attempt in flight gets at most
        FENCE_SECONDS, then the final snapshot counts whatever is still open as exposure,
        and nothing writes the spend file again. The wait holds no lock, and a started call
        is never cancelled: a call that won its handoff may still reach the provider after
        the final snapshot, when its process paused between the handoff and the send, or
        its connection was slow to open. Its reservation stays exposure. A spend write that
        fails doesn't stop the fence: the book still takes its final snapshot, after which
        it writes nothing, the listener and the socket still close, and the write's error
        is raised after them."""
        try:
            self.book.close()
            self._idle.wait(FENCE_SECONDS)
        finally:
            try:
                self.book.finalize()
            finally:
                if self._listener is not None:
                    self._listener.close()
                self.socket_path.unlink(missing_ok=True)

    def _serve(self):
        """Serve until the listener closes. Through the fence's wait, a new request is still
        answered, as closed."""
        while True:
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self._idle.clear()
            try:
                with connection:
                    Handler(connection, "", self)
            except Exception:
                # A broken connection drops its request; nothing is logged.
                pass
            finally:
                self._idle.set()

    def serve(self, handler):
        """Answer one request: with a refusal's code, or with what came back upstream."""
        try:
            self.route(handler)
        except (Refused, SpendRefused) as refused:
            self.book.refuse(refused.code, getattr(refused, "check", None),
                             getattr(refused, "status", None))
            self.answer(handler, refused.code, getattr(refused, "retry_after", None))

    def route(self, handler):
        credentials = handler.headers.get_all(self.auth_header, [])
        if len(credentials) != 1 or not hmac.compare_digest(
                credentials[0].encode("latin-1"), self.auth):
            raise Refused("MODEL_TOKEN_REFUSED", check="token")
        self.book.gate()
        if handler.path != self.paid_path:
            self.last_count = None
        if handler.path == PROGRESS_PATH and self._private_seed and handler.command == "POST":
            return self.checkpoint(handler)
        if self.progress and self.progress.replaying:
            raise unsupported("path")
        measure = handler.path == PREFLIGHT_PATH and self.progress and self.progress.live
        if not measure and handler.path not in (self.paid_path, self.count_path):
            raise Refused("MODEL_PATH_REFUSED", check="path")
        if handler.command != "POST":
            raise Refused("MODEL_METHOD_REFUSED", check="method")
        body = self.read_body(handler)
        # Check the decoded payload before even a free token count or reservation. The
        # worker gets the ordinary refusal, so neither the suspect text nor a match is echoed;
        # only the private spend file names the check.
        if self._private_seed and leaks({"request": encode(body)}, [self._private_seed]):
            raise unsupported("private_seed")
        paid = handler.path == self.paid_path or bool(measure)
        if self.claude:
            claude_checks.check_request(body, self.model, self.limits, self.book, paid=paid)
        elif paid:
            check_paid(body, self.model, self.limits)
        else:
            check_count(body, self.model)
        if measure:
            return self.count(handler, self.runtime.count_payload(body),
                              binding=hashlib.sha256(encode(body)).digest())
        if paid:
            try:
                return self.paid(handler, body)
            finally:
                self.last_count = None
        return self.count(handler, body)

    def checkpoint(self, handler):
        """Local-only, authenticated by this game's token. Never forwarded upstream."""
        message = self.read_body(handler)
        if leaks({"request": encode(message)}, [self._private_seed]):
            raise unsupported("private_seed")
        try:
            result = self.progress.exchange(message, self.book) if self.progress else {}
        except (KeyError, TypeError, OSError, ValueError):
            raise unsupported("path") from None
        data = encode(result)
        handler.send_response_only(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(data)

    def read_body(self, handler):
        """The body, within the config's request bytes, as strict JSON: no repeated key and
        no number that isn't finite."""
        length = handler.headers.get("Content-Length", "")
        if handler.headers.get("Transfer-Encoding") or not LENGTH.fullmatch(length):
            raise unsupported("body_framing")
        if int(length) > self.limits.max_request_bytes:
            raise Refused("MODEL_REQUEST_TOO_LARGE", check="content_length")
        try:
            body = strict_json(handler.rfile.read(int(length)))
        except (ValueError, RecursionError):
            raise unsupported("body_json") from None
        if not isinstance(body, dict):
            raise unsupported("body_not_object")
        return body

    def count(self, handler, body, *, binding=None):
        """A worker's count call: its own shape, the rate limit, then upstream once, and the
        answer passed back as it came."""
        now = self.monotonic()
        while self.counts and now - self.counts[0] >= COUNT_WINDOW_SECONDS:
            self.counts.popleft()
        if len(self.counts) >= COUNT_CALLS:
            wait = math.ceil(COUNT_WINDOW_SECONDS - (now - self.counts[0]))
            raise Refused("MODEL_COUNT_RATE", retry_after=max(wait, 1), check="count_rate")
        self.counts.append(now)
        response = self.upstream_count(body, COUNT_CHECKS["worker"])
        if binding and response.status_code == 200:
            # Only a count this proxy got directly from the provider, usable once.
            try:
                self.last_count = binding, count_tokens(response)
            except ValueError:
                pass
        relay = Relay(response, handler)
        relay.head()
        relay.drain()
        relay.finish()

    def paid(self, handler, body):
        """A paid request: its shape, its attempt, its reservation, then upstream once."""
        attempt = handler.headers.get(ATTEMPT_HEADER, "")
        if not ATTEMPT_ID.fullmatch(attempt):
            raise Refused("MODEL_ATTEMPT_MISSING", check="attempt_header")
        self.book.gate(attempt)
        self.book.admit(attempt, self.reservation(body))
        self.dispatch(handler, attempt, body)

    def reservation(self, body):
        """Bound the request in micro-dollars using controller limits and counts."""
        if self.claude:
            # Match the worker's margin and hold the full input allowance, including
            # any five-minute cache writes. Counts never set the price of a replay.
            tokens = self.own_count(body)
            if tokens + INPUT_TOKEN_SAFETY_MARGIN > self.limits.max_input_tokens_per_call:
                raise Refused("MODEL_INPUT_OVER_LIMIT", check="input_limit_margin")
            return micro_usd(ceiling_charges(self.model, self.limits))
        items = reasoning_items(body)
        if items:
            charges = ceiling_charges(self.model, self.limits)
            if charges is None:
                raise Refused("MODEL_REASONING_REPLAY_UNBOUNDED", check="replay_ceiling")
            if not all(self.book.recorded(digest(item)) for item in items):
                raise Refused("MODEL_REASONING_REPLAY_UNVERIFIED", check="replay_digest")
            return micro_usd(charges)
        tokens = self.own_count(body)
        if tokens > self.limits.max_input_tokens_per_call:
            raise Refused("MODEL_INPUT_OVER_LIMIT", check="input_limit")
        charges = count_charges(self.model, self.limits, tokens)
        if charges is None:
            raise Refused("MODEL_INPUT_UNBOUNDED", check="count_price")
        return micro_usd(charges)

    def own_count(self, body):
        """The provider's count of this request's count payload. A refusal for a status
        keeps the status as a number; nothing else of the answer is kept."""
        checks = COUNT_CHECKS["reservation"]
        payload = self.runtime.count_payload(body)
        if self.last_count and self.last_count[0] == hashlib.sha256(encode(body)).digest():
            return self.last_count[1]
        response = self.upstream_count(payload, checks)
        if response.status_code != 200:
            raise Refused("MODEL_COUNT_UNAVAILABLE", check=checks["status"],
                          status=response.status_code)
        try:
            return count_tokens(response)
        except ValueError:
            raise Refused("MODEL_COUNT_UNAVAILABLE", check=checks["answer"]) from None

    def upstream_count(self, payload, checks):
        """One count call upstream, read whole, counted before it is sent. `checks` names
        the route's check for each cause."""
        self.book.count_call()
        # Nothing that can wait sits between the handoff and the send.
        try:
            response = self.upstream.post(self.runtime.count_endpoint, headers=self.headers(),
                                          content=encode(payload))
        except httpx.HTTPError:
            raise Refused("MODEL_COUNT_UNAVAILABLE", check=checks["transport"]) from None
        if len(response.content) > COUNT_BYTES:
            raise Refused("MODEL_COUNT_UNAVAILABLE", check=checks["oversize"])
        return response

    def dispatch(self, handler, attempt, body):
        """Send the attempt upstream once, pass back what comes as it arrives, and settle
        it: released only if the connection failed before any byte went out, measured only
        from a well-formed final usage, exposure otherwise."""
        self.book.dispatched(attempt)
        # Nothing that can wait sits between the handoff and the send.
        relayed = False
        try:
            with self.upstream.stream("POST", self.runtime.endpoint, headers=self.headers(),
                                      content=encode(body)) as response:
                relay = Relay(response, handler, self.stopped)
                relayed = relay.head()
                measured, digests, reply = self.read(response, relay)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            self.book.release(attempt)
            raise Refused("MODEL_UPSTREAM_UNREACHABLE", check="upstream_connect") from None
        except Exception:
            self.book.expose(attempt)
            if relayed:
                relay.finish()
                return
            raise Refused("MODEL_UPSTREAM_LOST", check="upstream_lost") from None
        if measured is None:
            self.book.expose(attempt, digests)
        else:
            self.book.measure(attempt, measured, digests)
        if self.progress and reply is not None:
            # A complete reply is independent of whether its usage could be priced.
            self.progress.received(attempt, body, reply)
        relay.finish()

    def read(self, response, relay):
        """The measured cost and digests for verifying later replay. The cost is
        None, leaving the attempt as exposure, for an error status, a body that isn't a
        stream, or a usage that can't be priced."""
        if response.status_code >= 400 or not event_stream(response):
            relay.drain()
            return None, [], None
        result = self.runtime.assemble(events(relay, self.stopped))
        try:
            relay.drain()
        except Exception:
            # The final event has arrived; what trails it settles nothing.
            pass
        if self.claude:
            charges = anthropic.usage_charges(self.model, result)
            digests = [digest(result["content"])] if result["content"] else []
        else:
            charges = openai.usage_charges(self.model, result)
            digests = ([digest(item) for item in result["output"] if item.get("type") == "reasoning"]
                       if result.get("status") == "completed" else [])
        return (None if charges is None else micro_usd(charges)), digests, result

    def stopped(self):
        """Past the final snapshot, reading on settles nothing."""
        if self.book.spend.final:
            raise ProviderFailure("MODEL_RUN_CLOSED")

    def headers(self):
        # No worker-supplied credentials, workspace, version or beta options go upstream.
        return self.runtime.headers(self.key) | {"Content-Type": "application/json"}

    def answer(self, handler, code, retry_after=None):
        data = json.dumps({"code": code}).encode()
        handler.send_response_only(STATUS.get(code, 403))
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Connection", "close")
        if retry_after is not None:
            handler.send_header("Retry-After", str(retry_after))
        handler.end_headers()
        handler.wfile.write(data)


def count_tokens(response):
    found = response.json()
    tokens = found.get("input_tokens") if isinstance(found, dict) else None
    if type(tokens) is not int or tokens < 0:
        raise ValueError("MODEL_COUNT_UNAVAILABLE")
    return tokens


def event_stream(response):
    kind = response.headers.get("content-type", "")
    return kind.split(";")[0].strip().lower() == "text/event-stream"


class Relay:
    """An upstream response passed back to the worker as the proxy reads it: its status and
    the headers the harness reads, then each chunk, in chunked framing. The last chunk goes
    out only when the upstream response ended on its own, so a relay the proxy cut, on its
    byte cap, a failed upstream read or a stop, reaches the worker as a lost response and
    never as a stream that ended cleanly. It goes out after the attempt is settled, so the
    worker's next request finds the settlement in place. A worker that goes away gets
    nothing more, and the proxy reads on."""

    def __init__(self, response, handler, stopped=lambda: None):
        self.response, self.handler, self.stopped = response, handler, stopped
        self.gone = False
        self.ended = False
        self.size = 0
        self.chunks = self._chunks()

    def head(self):
        def write():
            self.handler.send_response_only(self.response.status_code)
            for name in RELAYED_HEADERS:
                if name in self.response.headers:
                    self.handler.send_header(name, self.response.headers[name])
            self.handler.send_header("Transfer-Encoding", "chunked")
            self.handler.send_header("Connection", "close")
            self.handler.end_headers()

        self._send(write)
        return True

    def iter_bytes(self):
        return self.chunks

    def drain(self):
        for _ in self.chunks:
            pass

    def _chunks(self):
        for chunk in self.response.iter_bytes():
            self.stopped()
            self.size += len(chunk)
            if self.size > PROVIDER_MESSAGE_BYTES:
                raise ProviderFailure("PROVIDER_STREAM_LIMIT")
            if chunk:
                # An empty chunk would read as the last one.
                self._send(lambda data=chunk: self.handler.wfile.write(
                    b"%x\r\n%s\r\n" % (len(data), data)))
            yield chunk
        self.ended = True

    def finish(self):
        """The last chunk, for a response that ended on its own."""
        if self.ended:
            self._send(lambda: self.handler.wfile.write(b"0\r\n\r\n"))

    def _send(self, write):
        if self.gone:
            return
        try:
            write()
        except OSError:
            self.gone = True


class Handler(BaseHTTPRequestHandler):
    """One HTTP/1.1 request per connection, handed to the proxy. Its answer is framed, by
    length or in chunks, and closes the connection. Nothing is logged."""

    protocol_version = "HTTP/1.1"
    timeout = WORKER_SECONDS

    def handle_one_request(self):
        self.close_connection = True
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline or len(self.raw_requestline) > 65536:
            return
        if self.parse_request():
            self.server.serve(self)
        # One request per connection: parsing an HTTP/1.1 request would leave it open.
        self.close_connection = True

    def log_message(self, format, *args):
        """A log line could carry a path or a header, so there is none."""

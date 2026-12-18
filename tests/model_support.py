"""Offline fixtures for model runs: a fake provider behind the model proxy, the provider's
stream shapes, the harness's own request bodies and a client on the proxy's socket that
stands in for the worker. Every key and token here is made up, and nothing connects
anywhere but a unix socket under the test's directory."""

import json
import os
import socket
import socketserver
import threading
import time
import uuid
from datetime import timedelta
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import httpx
from cloud_support import game_arguments
from provider_transport import model_choice
from test_boundary import project
from worker_support import PINS

from balatro_horizons.cli import main
from balatro_horizons.cloud.model_proxy import ModelProxy
from balatro_horizons.cloud.model_run import socket_path
from balatro_horizons.cloud.model_spend import SpendBook, read_spend, spend_path
from balatro_horizons.cloud.worker import episode, harness_setup, worker
from balatro_horizons.config import ROOT, Limits, ModelConfig, load_config
from balatro_horizons.game.fake import FakeGame
from balatro_horizons.harness.context.build import context
from balatro_horizons.harness.transport import DirectProvider

# Recognizable, so a scan finds any copy of either.
FAKE_KEY = "sk-FAKE-KEY-never-real-5f3c9a7e1d2b4c6e8a0b"
FAKE_TOKEN = "70a1c3e5" * 8
LUNA = "configs/gpt6-luna-smoke.yaml"
# The real transport's handler, taken before any test's guard replaces it.
REAL_HANDLER = httpx.HTTPTransport.handle_request
RUN_ID = "r1"


def allow_unix_sockets(monkeypatch):
    """Only a transport on a unix socket reaches the real handler, so the proxy's socket
    works; any other real transport fails as the suite's guard fails it."""

    def handle(transport, request):
        if transport._pool._uds is None:
            raise AssertionError("Offline tests must use a mock HTTP transport")
        return REAL_HANDLER(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)


def luna_config(tmp_path):
    """The luna smoke config as `bh run` loads it, with no machine file."""
    return load_config(ROOT / LUNA, machine=tmp_path / "absent-machine.yaml")


def paid(limits, episode=1.0, batch=5.0):
    """The limits `bh run --allow-paid` runs with these caps."""
    return limits.model_copy(update={"paid_calls_enabled": True, "max_episode_cost_usd": episode,
                                     "max_batch_cost_usd": batch})


# A made-up model whose every rate is ten dollars a million tokens, so ten thousand output
# tokens cost a tenth of a dollar, the ten-unit case's unit. It has no window, so nothing bounds a
# request that sends reasoning back.
TEN = ModelConfig(provider="openai", model="gpt-6-luna", input_usd_per_million=10,
                  output_usd_per_million=10, cached_input_usd_per_million=10,
                  cache_write_input_usd_per_million=10, pricing_date="2026-12-04",
                  settings={"reasoning_effort": "medium"})
TEN_LIMITS = paid(Limits(max_input_tokens_per_call=60_000, max_output_tokens_per_call=10_000))
UNIT = 100_000


def harness_body(model, limits):
    """A decision's first request, as the harness's runtime builds it."""
    return DirectProvider(model, limits).request(context(project(FakeGame().observe_private())),
                                                 [])


REASONING = {"type": "reasoning", "id": "rs_stand_in", "summary": [],
             "encrypted_content": "opaque-stand-in"}
CALL = {"type": "function_call", "id": "fc_stand_in", "call_id": "call_stand_in",
        "name": "calculate", "arguments": '{"expression": "2+2"}', "status": "completed"}


def follow_up(body, reasoning=REASONING):
    """The request after a helper call: the call's turn sent back, its reasoning first, then
    the call's result."""
    result = {"type": "function_call_output", "call_id": CALL["call_id"],
              "output": [{"type": "input_text", "text": '{"result": "4"}'}]}
    return body | {"input": [*body["input"], reasoning, CALL, result]}


USAGE = {"input_tokens": 1000, "output_tokens": 200,
         "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
         "output_tokens_details": {"reasoning_tokens": 150}}


def completed(output=(REASONING, CALL), usage=USAGE, status="completed"):
    response = {"id": "resp_" + uuid.uuid4().hex, "status": status, "output": list(output)}
    return response if usage is None else response | {"usage": usage}


def events_of(response, *, cut=False):
    """The provider's events for `response`: created, each output item done, then the
    terminal one, unless the stream is `cut` before it."""
    found = [{"type": "response.created",
              "response": {"id": response["id"], "status": "in_progress", "output": []}}]
    found += [{"type": "response.output_item.done", "output_index": index, "item": item}
              for index, item in enumerate(response["output"])]
    if not cut:
        found.append({"type": "response." + response["status"], "response": response})
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in found)


def sse(response, *, cut=False, headers=()):
    return httpx.Response(200, headers={"content-type": "text/event-stream", **dict(headers)},
                          content=events_of(response, cut=cut))


class Stall(httpx.SyncByteStream):
    """A stream that sends `head`, then waits for `go` before it sends `tail`."""

    def __init__(self, head, tail):
        self.head, self.tail = head.encode(), tail.encode()
        self.started = threading.Event()
        self.go = threading.Event()

    def __iter__(self):
        yield self.head
        self.started.set()
        self.go.wait(20)
        yield self.tail


def stalled(response):
    """A completed response's stream that stalls before its terminal event."""
    whole = events_of(response)
    cut = events_of(response, cut=True)
    stall = Stall(cut, whole[len(cut):])
    return stall, httpx.Response(200, headers={"content-type": "text/event-stream"},
                                 stream=stall)


class Provider:
    """The fake provider behind the proxy. A count answers the next of `counts`, else 100
    tokens; a paid call takes the next of `replies`, else `reply`, which by default
    completes. A scripted answer may be a response, a function of the request, or an
    exception to raise. Each request is kept, with the spend file as it stood when the
    request arrived."""

    def __init__(self):
        self.requests = []
        self.counts = []
        self.replies = []
        self.reply = lambda request: sse(completed())
        self.spend_file = None
        self.on_disk = []

    def __call__(self, request):
        self.requests.append(request)
        self.on_disk.append(None if self.spend_file is None else read_spend(self.spend_file))
        if request.url.path.endswith(("/input_tokens", "/count_tokens")):
            answer = self.counts.pop(0) if self.counts else 100
            if isinstance(answer, int):
                return httpx.Response(200, json={"object": "response.input_tokens",
                                                 "input_tokens": answer})
        else:
            answer = self.replies.pop(0) if self.replies else self.reply
        if isinstance(answer, Exception):
            raise answer
        return answer(request) if callable(answer) else answer

    def paid(self):
        return [request for request in self.requests if request.url.path in ("/v1/responses", "/v1/messages")]

    def counted(self):
        return [request for request in self.requests
                if request.url.path.endswith(("/input_tokens", "/count_tokens"))]


class World:
    """One run's proxy over its spend file in `root`, a fake provider behind it, and the
    worker's side of its socket."""

    def __init__(self, root, model, limits, cap_micro_usd, *, provider=None,
                 monotonic=time.monotonic):
        self.root = root
        self.model, self.limits, self.cap = model, limits, cap_micro_usd
        self.path = spend_path(root, RUN_ID)
        self.provider = provider or Provider()
        self.provider.spend_file = self.path
        self.started = 0
        self.proxy = self.start(monotonic)

    def start(self, monotonic=time.monotonic):
        """A proxy over the run's spend file, as a launch's process starts one."""
        self.started += 1
        book = SpendBook(self.path, RUN_ID, self.model.model, self.cap)
        proxy = ModelProxy(book, self.model, self.limits, FAKE_KEY, FAKE_TOKEN,
                           self.root / "model" / RUN_ID / f"proxy-{self.started}.sock",
                           upstream=httpx.Client(transport=httpx.MockTransport(self.provider)),
                           monotonic=monotonic)
        proxy.start()
        return proxy

    def spend(self):
        return read_spend(self.path)

    def post(self, body, **options):
        return post_to(self.proxy.socket_path, body, **options)

    def raw(self, data):
        """Bytes written to the socket as they are, and everything that comes back."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(30)
            connection.connect(str(self.proxy.socket_path))
            connection.sendall(data)
            connection.shutdown(socket.SHUT_WR)
            chunks = []
            while chunk := connection.recv(65536):
                chunks.append(chunk)
        return b"".join(chunks)


def post_to(socket_path, body, *, path="/v1/responses", token=FAKE_TOKEN, attempt=None,
            headers=()):
    """A request from the worker's side of a proxy's socket, read whole. A paid request
    carries a fresh attempt ID unless `attempt` names one, or is False for none."""
    sent = {}
    if token is not None:
        if path.startswith("/v1/messages"):
            sent["x-api-key"] = token
        else:
            sent["Authorization"] = "Bearer " + token
    if path in ("/v1/responses", "/v1/messages") and attempt is not False:
        sent["X-Bh-Attempt"] = attempt or uuid.uuid4().hex
    with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket_path)),
                      timeout=30) as client:
        return client.post("http://model-proxy" + path, content=json.dumps(body).encode(),
                           headers=sent | dict(headers))


def code_of(response):
    """A response's status and body: parsed when it is JSON, else its text, so an answer
    that went upstream instead of being refused fails the comparison, not the parse."""
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.status_code, response.json()
    return response.status_code, response.text


def model_reply(usage=USAGE):
    """A fake model for a whole episode: a helper call on a decision's first request, then
    the move the heuristic would make, each response with `usage`."""

    def reply(request):
        body = json.loads(request.content)
        if not any(item.get("type") == "function_call_output" for item in body["input"]):
            return sse(completed(usage=usage))
        message = next(item for item in body["input"] if item.get("role") == "user")
        move = move_call(model_choice(json.loads(message["content"])))
        return sse(completed(output=[REASONING | {"id": "rs_" + uuid.uuid4().hex}, move],
                             usage=usage))

    return reply


def move_call(operation):
    envelope = operation["envelope"]
    action = dict(envelope["action"])
    name = action.pop("type")
    arguments = {**action, "observation_id": envelope["observation_id"],
                 "decision_note": None, "note_update": None}
    return {"type": "function_call", "id": "fc_" + uuid.uuid4().hex,
            "call_id": "call_" + uuid.uuid4().hex, "name": name,
            "arguments": json.dumps(arguments), "status": "completed"}


class StandIn(BaseHTTPRequestHandler):
    """A stand-in for the proxy that counts every request at 100 tokens and refuses every
    paid one with the server's `refusal`."""

    protocol_version = "HTTP/1.0"

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.endswith("/input_tokens"):
            status, body = 200, {"object": "response.input_tokens", "input_tokens": 100}
        else:
            status, body = self.server.refusal
        data = json.dumps(body).encode()
        self.send_response_only(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


def stand_in_proxy(socket_path, status, code):
    """Serve the stand-in on `socket_path` in the background, refusing with `code`."""
    server = socketserver.UnixStreamServer(str(socket_path), StandIn)
    server.refusal = (status, {"code": code})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def wait_for(condition, seconds=5):
    """Whether `condition` holds within `seconds`."""
    ends = time.monotonic() + seconds
    while time.monotonic() < ends:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


# The catalog of decks and stakes inside a harness.
CATALOG = "src/balatro_horizons/run_options.json"


class Droplet:
    """The worker's side of a model run, in this process: its layout under `root` with the
    token the install pushed, the tunnel's far end as a link to the proxy's socket, and its
    episode `bh run` offline, with the harness's configs read from this checkout."""

    def __init__(self, root, play, monkeypatch):
        (start,) = [call for call in play.transport.calls if call[0] == "start"]
        self.layout = worker.Layout(worker=root / "worker", home=root / "player",
                                    display_socket=root / "X99", owner=os.getuid())
        self.layout.bind("r1")
        game = self.layout.game_dir
        game.mkdir(parents=True, mode=0o700)
        (push,) = [call for call in play.transport.calls if call[0] == "push_token"]
        token_file = game / episode.TOKEN_NAME
        token_file.write_bytes(push[2])
        token_file.chmod(0o600)
        os.link(socket_path(play.root, "r1"), game / episode.SOCKET_NAME)
        # A seeded run's seed, as its install pushed it.
        for call in [call for call in play.transport.calls if call[0] == "push_seed"][-1:]:
            seed_file = game / episode.SEED_NAME
            seed_file.write_bytes(call[2])
            seed_file.chmod(0o600)
        # The worker keeps the controller's time, which its job's deadline is set by, and
        # it runs on from there as the episode plays.
        began = time.monotonic()
        self.runner = worker.Worker(self, self.layout, lambda: play.clock() + timedelta(
            seconds=time.monotonic() - began))
        self.runner.job = worker.parse_job(game_arguments(start[1][-1]))
        self.runner.pins = PINS
        # The cap the lock stage, which this worker skips, sets on an 8 GB host.
        self.runner.game_memory = {"total": 8_000_000 * 1024, "cap": worker.GAME_MEMORY_FLOOR}
        # This in-process worker has no systemd, so its journal reads as unreadable.
        self.runner.diagnostics = SimpleNamespace(unit_read=lambda command: None)
        self.stages = episode.KindStages(self.runner, worker,
                                         harness_setup.HarnessSetup(self.runner, worker))
        # The catalog the unpacked harness holds, which a job's pair is checked in.
        catalog = self.stages.setup.harness / CATALOG
        catalog.parent.mkdir(parents=True, exist_ok=True)
        catalog.write_bytes((ROOT / CATALOG).read_bytes())
        self.monkeypatch = monkeypatch
        self.watched = []

    def watch(self, argv, *, env, cwd, beat):
        self.watched.append((list(argv), dict(env), cwd))
        arguments = list(argv[1:])
        config = arguments.index("--config") + 1
        arguments[config] = str(ROOT / os.path.relpath(arguments[config], cwd))
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "BH_MODEL_PROXY_SOCKET"):
            if name in env:
                self.monkeypatch.setenv(name, env[name])
            else:
                self.monkeypatch.delenv(name, raising=False)
        beat()
        return main([*arguments, "--offline"])

    def run(self):
        """The model link's check, the episode and the pack; the episode stage's failure,
        if it failed, and the archive."""
        self.stages.model_link()
        failure = None
        try:
            self.stages.episode()
        except worker.StageFailed as failed:
            failure = str(failed)
        assert self.stages.pack() is None
        return failure, (self.layout.game_dir / harness_setup.EVIDENCE_NAME).read_bytes()

    def run_episode_only(self):
        """The model link's check and the episode, for an episode that may leave no store
        to pack; its failure, and no archive."""
        self.stages.model_link()
        try:
            self.stages.episode()
        except worker.StageFailed as failed:
            return str(failed), None
        return None, None

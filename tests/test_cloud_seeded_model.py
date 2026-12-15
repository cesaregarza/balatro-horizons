"""A seeded model run end to end, offline: the controller's launch and install, its proxy in
front of a fake provider, and the worker's episode stage running `bh run` in this process
on the pushed seed, through the proxy's socket.

Every request the proxy forwards upstream is captured, of every kind: token counts, paid
calls and the follow-ups that send reasoning back. The made-up seed reaches none of them.
The proxy marks the boundary in the spend file before the first, the engine's seed is
checked before any, and a mark the proxy can't write forwards nothing.
"""

import json

import httpx
import pytest
from cloud_support import worker_status
from model_support import FAKE_KEY, LUNA, Droplet, Provider, allow_unix_sockets
from seeded_support import SEEDS, engine_part, private_record, seed_file, seeded_cloud

from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.model_run import EpisodeChoice, ModelLinks
from balatro_horizons.cloud.model_spend import SpendBook, read_spend, spend_path
from balatro_horizons.game.fake import FakeGame

KEYED = {"OPENAI_API_KEY": FAKE_KEY}


@pytest.fixture(autouse=True)
def unix_sockets(monkeypatch):
    allow_unix_sockets(monkeypatch)


@pytest.fixture
def upstream():
    return Provider()


@pytest.fixture
def seeded(tmp_path, upstream):
    """Makes a seeded cloud with room for one model run, and the model links of its
    process, inside the test, so a tree without seeded play fails its assertion."""
    made = []

    def make():
        cloud, root = seeded_cloud(tmp_path, 1, infrastructure_budget_usd=5.0)
        links = ModelLinks(cloud.root, cloud.transport,
                           AccessSettings.model_validate(cloud.access_file()), environ=KEYED,
                           upstream=httpx.Client(transport=httpx.MockTransport(upstream)))
        made.append(links)
        return cloud, root, links

    yield make
    for links in made:
        links.close_all()


# The Soul, as the engine names it, offered among the consumables.
SOUL = {"label": "The Soul", "key": "c_soul"}


def engine_reports(monkeypatch, seed=None, soul=False):
    """The fake game's engine reports the seed it started, as the native engine does: its
    own, or `seed`, with no Soul in any area the check reads, or with `soul` The Soul among
    the consumables on every observation."""
    observe = FakeGame.observe_private

    def observing(game):
        part = engine_part(game.phase, seed or game.private_seed)
        if soul:
            part["consumables"] = {"cards": [SOUL]}
        return observe(game) | {"raw_engine": part}

    monkeypatch.setattr(FakeGame, "observe_private", observing)


def started(cloud, root, links, tmp_path, upstream, *, agent="luna6", config=LUNA):
    """Launch r1 as a seeded model run and tick until its worker reports the episode
    started; the controller."""
    choice = EpisodeChoice(agent, config, True, 1.0, 5.0,
                           seed_file=seed_file(tmp_path, SEEDS[:1]))
    controller = cloud.controller(models=links, channel=None)
    assert controller.launch("r1", choice=choice)["outcome"] == "launched"
    for _ in range(5):
        controller.tick()
        if cloud.ledger.get("r1").state != "provisioning":
            break
    assert cloud.ledger.get("r1").state == "running"
    upstream.spend_file = spend_path(cloud.root, "r1")
    return controller


def final_status(droplet, failure, archive):
    """The worker's final status as it would write it: failed with the stage's reason, or
    finished, with its mark once the boundary file exists."""
    found = worker_status("failed" if failure else "finished", "episode", failure, beats=2,
                          evidence=archive)
    if (droplet.layout.worker / "boundary").exists():
        found["boundary"] = "crossed"
    return found


def ends(cloud, controller, droplet, failure, archive):
    cloud.transport.evidence = archive
    cloud.transport.statuses = [final_status(droplet, failure, archive)]
    controller.tick()
    controller.supervise()
    return cloud.ledger.get("r1")


def test_no_request_forwarded_upstream_names_the_seed_and_the_boundary_comes_first(
        seeded, tmp_path, monkeypatch, capsys, upstream):
    cloud, root, links = seeded()
    engine_reports(monkeypatch)
    controller = started(cloud, root, links, tmp_path, upstream)
    droplet = Droplet(tmp_path / "droplet", cloud, monkeypatch)
    failure, archive = droplet.run()
    capsys.readouterr()
    kinds = {"count": upstream.counted(), "paid": upstream.paid(),
             "replay": [request for request in upstream.paid()
                        if b'"type":"reasoning"' in request.content.replace(b" ", b"")]}
    # Every kind went upstream at least once.
    assert all(kinds.values()), {name: len(found) for name, found in kinds.items()}
    for request in upstream.requests:
        sent = request.content + json.dumps(dict(request.headers)).encode() + str(
            request.url).encode()
        assert SEEDS[0].encode() not in sent
    # The spend file already held the proxy's mark when the first request arrived.
    assert upstream.on_disk[0] is not None and upstream.on_disk[0].boundary
    record = ends(cloud, controller, droplet, failure, archive)
    assert record.state == "torn_down" and cloud.game("r1").classification == "seeded"
    assert private_record(root, "r1").attempt == "played"
    assert read_spend(spend_path(cloud.root, "r1")).boundary
    # Nothing of the seed in the shared ledger, the start, or any SSH argument list.
    shown = repr([call[1] for call in cloud.transport.calls]) + repr(cloud.provider.calls)
    assert SEEDS[0] not in shown
    assert SEEDS[0] not in (cloud.root / "runs" / "r1.json").read_text()
    assert SEEDS[0] not in (cloud.root / "games" / "r1.json").read_text()


def test_proxy_refuses_a_seed_in_either_payload_before_even_counting(seeded, tmp_path, upstream):
    from model_support import harness_body, post_to

    from balatro_horizons.harness.transport.openai import OpenAIResponsesRuntime

    cloud, root, links = seeded()
    controller = started(cloud, root, links, tmp_path, upstream)
    proxy = links.links["r1"].proxy
    body = harness_body(proxy.model, proxy.limits)
    body["input"].append({"role": "user", "content": "unexpected " + SEEDS[0].lower()})
    for path, payload in [("/v1/responses", body),
                          ("/v1/responses/input_tokens", OpenAIResponsesRuntime.count_payload(body))]:
        reply = post_to(proxy.socket_path, payload, token=links.token("r1"), path=path)
        assert reply.status_code == 400 and reply.json() == {"code": "MODEL_REQUEST_UNSUPPORTED"}
    assert not upstream.requests
    assert SEEDS[0].lower() not in upstream.spend_file.read_text().lower()
    # Masked toward the worker, named in the controller's private spend file.
    assert read_spend(upstream.spend_file).refusal_checks == {"private_seed": 2}
    controller.cancel("r1", now=True)


def test_an_engine_that_starts_another_seed_ends_the_run_before_any_model_request(
        seeded, tmp_path, monkeypatch, capsys, upstream):
    cloud, root, links = seeded()
    engine_reports(monkeypatch, seed="ZZOTHER0")
    controller = started(cloud, root, links, tmp_path, upstream)
    droplet = Droplet(tmp_path / "droplet", cloud, monkeypatch)
    failure, archive = droplet.run()
    capsys.readouterr()
    assert failure == "seed_not_applied" and upstream.requests == []
    assert not (droplet.layout.worker / "boundary").exists()
    ends(cloud, controller, droplet, failure, archive)
    assert cloud.game("r1").result == "seed_not_applied"
    run = private_record(root, "r1")
    assert (run.attempt, run.attempt_evidence) == ("unplayed", "both_marks_absent")


@pytest.mark.parametrize("every_write", [False, True],
                         ids=["the-mark-alone-fails", "every-later-write-fails"])
def test_a_proxy_mark_that_cant_be_written_forwards_nothing_and_names_the_run(
        seeded, tmp_path, monkeypatch, capsys, upstream, every_write):
    cloud, root, links = seeded()
    engine_reports(monkeypatch)
    controller = started(cloud, root, links, tmp_path, upstream)
    book = links.links["r1"].proxy.book
    write = SpendBook._write

    def failing(self):
        if self.spend.boundary or (every_write and self.boundary_unwritable):
            raise OSError(28, "No space left on device")
        return write(self)

    monkeypatch.setattr(SpendBook, "_write", failing)
    droplet = Droplet(tmp_path / "droplet", cloud, monkeypatch)
    failure, archive = droplet.run()
    capsys.readouterr()
    assert upstream.requests == [] and book.boundary_unwritable
    ends(cloud, controller, droplet, failure, archive)
    game = cloud.game("r1")
    # Ahead of the provider error the worker reports.
    assert game.result == "boundary_unwritable"
    assert game.model_spend.refusals.get("MODEL_BOUNDARY_UNWRITABLE", 0) >= 1
    run = private_record(root, "r1")
    if every_write:
        # The proxy never made its file final: settlement left the attempt pending, and the
        # seal of a tick after the link stopped, in this process, judged it by the sealed file.
        assert (run.attempt, run.attempt_evidence) == ("unplayed", "both_marks_absent")
        assert read_spend(spend_path(cloud.root, "r1")).final
    else:
        assert (run.attempt, run.attempt_evidence) == ("unplayed", "both_marks_absent")
        assert not read_spend(spend_path(cloud.root, "r1")).boundary


def test_a_first_upstream_call_that_times_out_leaves_the_run_played(
        seeded, tmp_path, monkeypatch, capsys, upstream):
    cloud, root, links = seeded()
    engine_reports(monkeypatch)
    controller = started(cloud, root, links, tmp_path, upstream)
    upstream.counts = [httpx.ReadTimeout("timed out")]
    upstream.replies = [httpx.ReadTimeout("timed out")] * 50
    droplet = Droplet(tmp_path / "droplet", cloud, monkeypatch)
    failure, archive = droplet.run()
    capsys.readouterr()
    assert upstream.requests
    record = ends(cloud, controller, droplet, failure, archive)
    assert record.state == "torn_down"
    run = private_record(root, "r1")
    # Its delivery is uncertain, so the proxy's mark alone makes it played.
    assert run.attempt == "played"
    assert read_spend(spend_path(cloud.root, "r1")).boundary


def test_a_seeded_cloud_run_plays_on_past_a_soul_offer(
        seeded, tmp_path, monkeypatch, capsys, upstream):
    # A seed is an input, not a study's opt-in: the worker doesn't pass the Soul check.
    cloud, root, links = seeded()
    engine_reports(monkeypatch, soul=True)
    controller = started(cloud, root, links, tmp_path, upstream)
    droplet = Droplet(tmp_path / "droplet", cloud, monkeypatch)
    failure, archive = droplet.run()
    capsys.readouterr()
    # The model was asked to decide with The Soul on offer, and the game went on to the
    # ending the same run reaches without one.
    assert upstream.paid()
    ends(cloud, controller, droplet, failure, archive)
    assert cloud.game("r1").seeded_summary.outcome == "AGENT_PROTOCOL_FAILURE"
    assert private_record(root, "r1").attempt == "played"


def test_bh_run_with_the_check_stops_the_same_seed_and_offer_before_any_decision(
        tmp_path, monkeypatch, capsys):
    from balatro_horizons.cli import main
    from balatro_horizons.config import ROOT
    from balatro_horizons.storage.journal import Store

    engine_reports(monkeypatch, soul=True)
    store, boundary = tmp_path / "store", tmp_path / "boundary"
    assert main(["--data-dir", str(store), "run", "--offline", "--agent", "heuristic",
                 "--config", str(ROOT / "configs/smoke.yaml"),
                 "--seed-file", str(seed_file(tmp_path, SEEDS[:1])), "--slot", "0",
                 "--boundary-file", str(boundary), "--soul-check", "no-soul-v1"]) == 0
    capsys.readouterr()
    (listed,) = Store(store).list_episodes()
    summary = listed["summary"]
    assert (summary["outcome"], summary["reason"]) == ("SOUL_STOP", "SOUL_OFFERED")
    # No action was taken, so the boundary was never crossed.
    assert summary["committed_actions"] == 0 and not boundary.exists()

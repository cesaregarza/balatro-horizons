"""A model run launched with a deck and stake, end to end and offline: the controller's
launch and install, its proxy in front of a fake provider, and the worker's episode stage
running `bh run` in this process.

The pair the launch chose is the pair the episode plays and freezes into its protocol, which
comes home in the archive and stays in the imported store: under the ledger root for an
ordinary run, under the private root for a seeded one. A pair lost before play, inside
`bh run` or from its arguments before dispatch, ends the run as configuration_not_applied
before the proxy forwards anything, token counts included.
"""

import json

import httpx
import pytest
from cloud_support import worker_status
from model_support import FAKE_KEY, LUNA, Droplet, Provider, allow_unix_sockets
from seeded_support import SEEDS, engine_part, private_record, seed_file, seeded_cloud

from balatro_horizons.cli import batch
from balatro_horizons.cloud.access import AccessSettings
from balatro_horizons.cloud.model_run import EpisodeChoice, ModelLinks
from balatro_horizons.cloud.worker import episode
from balatro_horizons.game.fake import FakeGame

KEYED = {"OPENAI_API_KEY": FAKE_KEY}
PLASMA_GOLD = {"deck": "PLASMA", "stake": "GOLD"}


@pytest.fixture(autouse=True)
def unix_sockets(monkeypatch):
    allow_unix_sockets(monkeypatch)


@pytest.fixture(autouse=True)
def engine_reports(monkeypatch):
    """The fake game's engine reports the seed it started, as the native engine does, with
    no Soul in any area the check reads."""
    observe = FakeGame.observe_private
    monkeypatch.setattr(FakeGame, "observe_private", lambda game: observe(game) | {
        "raw_engine": engine_part(game.phase, game.private_seed)})


@pytest.fixture
def upstream():
    return Provider()


@pytest.fixture
def launch(tmp_path, upstream, monkeypatch):
    """Launch r1 as a model run, seeded or not, with `flags`, and tick until its worker
    reports the episode started; the cloud, the private root, the controller and the
    worker's side."""
    made = []

    def launching(seeded, **flags):
        cloud, root = seeded_cloud(tmp_path, 1, seeded=seeded, infrastructure_budget_usd=5.0)
        links = ModelLinks(cloud.root, cloud.transport,
                           AccessSettings.model_validate(cloud.access_file()), environ=KEYED,
                           upstream=httpx.Client(transport=httpx.MockTransport(upstream)))
        made.append(links)
        seeds = {"seed_file": seed_file(tmp_path, SEEDS[:1])} if seeded else {}
        try:
            choice = EpisodeChoice("luna6", LUNA, True, 1.0, 5.0, **seeds, **flags)
        except TypeError as error:
            raise AssertionError(f"no deck or stake on the choice: {error}") from None
        controller = cloud.controller(models=links, channel=None)
        assert controller.launch("r1", choice=choice)["outcome"] == "launched"
        for _ in range(5):
            controller.tick()
            if cloud.ledger.get("r1").state != "provisioning":
                break
        assert cloud.ledger.get("r1").state == "running"
        return cloud, root, controller, Droplet(tmp_path / "droplet", cloud, monkeypatch)

    yield launching
    for links in made:
        links.close_all()


def ends(cloud, controller, droplet, failure, archive):
    status = worker_status("failed" if failure else "finished", "episode", failure, beats=2,
                           evidence=archive)
    if (droplet.layout.worker / "boundary").exists():
        status["boundary"] = "crossed"
    cloud.transport.evidence = archive
    cloud.transport.statuses = [status]
    controller.tick()
    controller.supervise()
    return cloud.ledger.get("r1")


def frozen_pair(store):
    """The pair the imported store's one episode froze into its protocol."""
    (path,) = (store / "private_runs").glob("*/agent-protocol.json")
    return json.loads(path.read_text())["run_configuration"]


@pytest.mark.parametrize("seeded", [False, True], ids=["ordinary", "seeded"])
def test_the_imported_store_holds_the_pair_the_launch_chose(launch, capsys, seeded):
    cloud, root, controller, droplet = launch(seeded, **PLASMA_GOLD)
    failure, archive = droplet.run()
    capsys.readouterr()
    assert failure is None
    (argv, _, _) = droplet.watched[0]
    assert argv[argv.index("--deck"):argv.index("--deck") + 4] == [
        "--deck", "PLASMA", "--stake", "GOLD"]
    record = ends(cloud, controller, droplet, failure, archive)
    assert (record.state, cloud.game("r1").store_import) == ("torn_down", "imported")
    store = (root if seeded else cloud.root) / "stores" / "r1"
    assert frozen_pair(store) == PLASMA_GOLD
    if seeded:
        assert not (cloud.root / "stores").exists()
        assert "PLASMA" not in (cloud.root / "runs" / "r1.json").read_text()


def test_a_launch_without_a_pair_plays_the_config_s(launch, capsys):
    cloud, root, controller, droplet = launch(False)
    failure, archive = droplet.run()
    capsys.readouterr()
    assert failure is None
    (argv, _, _) = droplet.watched[0]
    assert not {"--deck", "--stake"} & set(argv)
    ends(cloud, controller, droplet, failure, archive)
    assert frozen_pair(cloud.root / "stores" / "r1") == {"deck": "RED", "stake": "WHITE"}


def ignored_inside_bh_run(monkeypatch):
    """The flags reach `bh run`, which ignores them, so the
    engine correctly starts the smoke config's Red/White pair."""
    monkeypatch.setattr(batch, "apply_pair", lambda config, deck, stake: None, raising=False)


def dropped_before_dispatch(monkeypatch):
    """The accepted job keeps Plasma/Gold, and both flags are
    stripped from the child's arguments immediately before dispatch."""
    build = getattr(episode.KindStages, "arguments", None)
    if build is None:
        raise AssertionError("the episode stage builds no arguments of its own")

    def stripping(self):
        arguments, env = build(self)
        for flag in ("--deck", "--stake"):
            index = arguments.index(flag)
            del arguments[index:index + 2]
        return arguments, env

    monkeypatch.setattr(episode.KindStages, "arguments", stripping)


@pytest.mark.parametrize("seeded", [False, True], ids=["ordinary", "seeded"])
@pytest.mark.parametrize("lost", [ignored_inside_bh_run, dropped_before_dispatch],
                         ids=["ignored-inside-bh-run", "dropped-before-dispatch"])
def test_a_pair_lost_before_play_sends_nothing_upstream_and_names_the_run(
        launch, capsys, monkeypatch, upstream, seeded, lost):
    cloud, root, controller, droplet = launch(seeded, **PLASMA_GOLD)
    actions = []
    apply = FakeGame.apply_public_action
    monkeypatch.setattr(FakeGame, "apply_public_action",
                        lambda game, *arguments, **options: actions.append(arguments)
                        or apply(game, *arguments, **options))
    lost(monkeypatch)
    failure, archive = droplet.run_episode_only()
    capsys.readouterr()
    assert failure == "configuration_not_applied"
    # No action, and no request of any kind: no token count, no paid call.
    assert actions == [] and upstream.requests == []
    assert (droplet.layout.worker / "boundary").exists() is False
    record = ends(cloud, controller, droplet, failure, archive)
    assert cloud.game("r1").result == "configuration_not_applied"
    assert record.teardown_reason == "configuration_not_applied"
    if seeded:
        assert private_record(root, "r1").attempt == "unplayed"

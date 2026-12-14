"""A seeded run's privacy: where its seed, archive and store may go, and what the shared
ledger and its readers may see of it.

The private root is confirmed before anything is written into it, and the root's marker is
written first. A seeded run's archive, partial copies and store go only under that root, and
nothing of them reaches the data directory. Every reader of stores refuses a private one,
with no cloud settings to load: `Store`, and the honesty report's direct reads. The shared
ledger keeps a seeded run's classification and a typed summary, never its seed, its seed's
reference, its archive's descriptor or its episode."""

import json
import os
import shutil
from concurrent.futures import wait

import pytest
from cloud_support import (
    EPISODE_ARCHIVE,
    EPISODE_ID,
    Cloud,
    described,
    episode_members,
    worker_status,
)
from seeded_support import (
    SEEDS,
    Watched,
    assert_nothing_touched,
    private_record,
    seed_file,
    seeded_cloud,
    settings_of,
)

from balatro_horizons.cloud import stores
from balatro_horizons.cloud.ledger import Ledger
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.evaluation import honesty_report
from balatro_horizons.storage.journal import Store

ROOT_MARKER = ".bh-private-root"
STORE_MARKER = ".bh-private-store"


def seeded_running(tmp_path, seeds=SEEDS[:1], **overrides):
    """One seeded run, launched and moved to running; the cloud, its root and controller."""
    cloud, root = seeded_cloud(tmp_path, 1, **overrides)
    # The worker's status is read over the SSH channel, as the play tests read it.
    controller = cloud.controller(channel=None)
    choice = EpisodeChoice(seed_file=seed_file(tmp_path, seeds))
    assert controller.launch("r1", choice=choice)["outcome"] == "launched"
    settled_tick(controller)
    record = cloud.ledger.get("r1")
    assert record.state == "provisioning" and record.worker_started_at is not None
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)
    cloud.transport.calls.clear()
    return cloud, root, controller


def finish(cloud, controller, archive=EPISODE_ARCHIVE):
    cloud.transport.evidence = archive
    cloud.transport.statuses = [worker_status("finished", "episode", beats=9,
                                              evidence=archive)]
    cloud.clock.advance(10)
    settled_tick(controller)


def settled_tick(controller):
    """One tick, with every step it started ended and collected before the run is read: a
    tick waits for its steps only up to a poll of real time, which a slow machine can
    outlast."""
    controller.tick()
    wait(list(controller.steps.values()))
    controller.collect()


def text_under(directory):
    """Every file's bytes under `directory`, as one text to search."""
    found = []
    for folder, _, files in os.walk(directory):
        for name in files:
            found.append(name)
            found.append(open(os.path.join(folder, name), "rb").read().decode("latin-1"))
    return "\n".join(found)


def refused(read):
    """Whether `read` is refused as a private store's read."""
    try:
        read()
    except PermissionError as error:
        return str(error) == "PRIVATE_STORE_REFUSED"
    return False


def readers(path):
    """Each reader of a store that loads no cloud settings, on `path`."""
    return {
        "store": lambda: Store(path),
        "honesty-ids": lambda: honesty_report.run_ids(path),
        "honesty-run": lambda: honesty_report.load_run(path, EPISODE_ID),
    }


def test_a_seeded_run_is_copied_and_imported_only_under_the_private_root(tmp_path):
    cloud, root, controller = seeded_running(tmp_path)
    finish(cloud, controller)
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    game = cloud.game("r1")
    assert (game.results_copy, game.store_import) == ("copied", "imported")
    assert (root / "results" / "r1.tar.gz").read_bytes() == EPISODE_ARCHIVE
    assert (root / "stores" / "r1" / STORE_MARKER).is_file()
    assert not (cloud.root / "results").exists() and not (cloud.root / "stores").exists()
    shared = text_under(tmp_path / "data")
    assert SEEDS[0] not in shared and EPISODE_ID not in shared
    assert private_record(root, "r1").seed_ref not in shared


def test_the_run_is_read_only_once_each_tick_s_steps_ended_however_short_the_poll(tmp_path):
    # A poll no step can finish within stands in for a slow machine.
    cloud, root, controller = seeded_running(tmp_path, poll_seconds=1e-6)
    assert cloud.ledger.get("r1").worker_started_at is not None
    finish(cloud, controller)
    assert not controller.steps
    controller.supervise()
    assert cloud.game("r1").store_import == "imported"


def unsafe_roots(tmp_path):
    """A root for each way it can be unsafe, as the settings would name it."""
    data = tmp_path / "data"
    repository = tmp_path / "checkout"
    (repository / ".git").mkdir(parents=True)

    def made(path, mode=0o700):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(mode)
        return path

    def marker_unwritable():
        root = made(tmp_path / "private")
        # Not a file, so it can be neither confirmed nor written.
        (root / ROOT_MARKER).mkdir()
        return root

    def a_file():
        path = tmp_path / "private"
        path.write_text("")
        path.chmod(0o700)
        return path

    def a_link():
        target = made(tmp_path / "elsewhere" / "private")
        made(data)
        link = data / "private"
        link.symlink_to(target)
        # The link sits in the data directory, but resolves outside it: the root is the target.
        return link

    return {
        "unset": lambda: None,
        "relative": lambda: "private",
        "missing": lambda: tmp_path / "private",
        "a-file": a_file,
        "inside-the-data-directory": lambda: made(data / "private"),
        "around-the-data-directory": lambda: made(tmp_path, 0o700),
        "inside-a-repository": lambda: made(repository / "private"),
        "group-readable": lambda: made(tmp_path / "private", 0o750),
        "marker-unwritable": marker_unwritable,
        "a-link-to-a-safe-root": a_link,
    }


ROOT_CASES = ["unset", "relative", "missing", "a-file", "inside-the-data-directory",
              "around-the-data-directory", "inside-a-repository", "group-readable",
              "marker-unwritable"]


@pytest.mark.parametrize("case", ROOT_CASES)
def test_an_unsafe_private_root_refuses_the_batch_before_any_record_read_or_write(
        tmp_path, case):
    root = unsafe_roots(tmp_path)[case]()
    settings = settings_of(infrastructure_budget_usd=1.0, max_concurrent_workers=2,
                           **({} if root is None else {"seeded_root": str(root)}))
    cloud = Cloud(tmp_path / "data" / "cloud", settings=settings)
    watched, calls = Watched(cloud.ledger), len(cloud.provider.calls)
    results = cloud.controller().launch_batch(
        ["r1", "r2"], "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:2])))
    assert results == [{"outcome": "refused", "run_id": run_id,
                        "reasons": ["SEEDED_ROOT_UNSAFE"]} for run_id in ("r1", "r2")]
    assert_nothing_touched(cloud, watched, calls)
    assert not (cloud.root / "runs").exists() or not list((cloud.root / "runs").iterdir())
    if root is not None and os.path.isabs(root) and os.path.isdir(root):
        # Nothing was written into it: no marker, no seed.
        marker = os.path.join(root, ROOT_MARKER)
        assert case == "marker-unwritable" or not os.path.exists(marker)
        assert not os.path.exists(os.path.join(root, "refs"))


def test_a_link_to_a_safe_root_is_checked_and_marked_at_its_target(tmp_path):
    link = unsafe_roots(tmp_path)["a-link-to-a-safe-root"]()
    settings = settings_of(infrastructure_budget_usd=1.0, seeded_root=str(link))
    cloud = Cloud(tmp_path / "data" / "cloud", settings=settings)
    results = cloud.controller().launch_batch(
        ["r1"], "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:1])))
    assert [result["outcome"] for result in results] == ["launched"]
    target = tmp_path / "elsewhere" / "private"
    assert (target / ROOT_MARKER).is_file() and (target / "refs").is_dir()
    # The shared ledger's directory gains a link, and no file of the run's seed.
    assert SEEDS[0] not in text_under(cloud.root)


def test_the_root_marker_is_durable_before_anything_else_goes_in_the_root(
        tmp_path, monkeypatch):
    cloud, root = seeded_cloud(tmp_path, 1)
    from balatro_horizons.cloud import durable, seeded

    order = []
    write, sync = durable.durable_bytes, durable.sync_directory

    def writing(path, data, **options):
        order.append(("write", str(path.relative_to(root)) if path.is_relative_to(root)
                      else "shared"))
        return write(path, data, **options)

    def syncing(path):
        order.append(("sync", str(path.relative_to(root)) if path.is_relative_to(root)
                      else "shared"))
        return sync(path)

    monkeypatch.setattr(durable, "durable_bytes", writing)
    monkeypatch.setattr(durable, "sync_directory", syncing)
    monkeypatch.setattr(seeded, "durable_json", lambda path, value, **options: writing(
        path, (json.dumps(value) + "\n").encode(), **options))
    cloud.controller().launch_batch(
        ["r1"], "play", EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:1])))
    private = [entry for entry in order if entry[1] != "shared"]
    # The marker, then the root's own directory synced, before the seed's reference.
    assert private[:2] == [("write", ROOT_MARKER), ("sync", ".")]
    first_ref = next(index for index, entry in enumerate(private)
                     if entry[1].startswith("refs"))
    assert first_ref >= 2


def private_reads_refused(path):
    return {name: refused(read) for name, read in readers(path).items()}


ALL_REFUSED = {"store": True, "honesty-ids": True, "honesty-run": True}


def stopping_at(monkeypatch, module, name):
    """`module.name` runs, then the controller stops, as a kill would stop it."""
    original = getattr(module, name)

    def stopped(*arguments, **options):
        original(*arguments, **options)
        raise RuntimeError("stopped")

    monkeypatch.setattr(module, name, stopped)


def test_a_copy_cut_off_partway_leaves_its_partial_file_only_under_the_root(tmp_path):
    cloud, root, controller = seeded_running(tmp_path)
    seen = {}

    def cut_off(run_id, step):
        # Read while the copy is in flight, as a kill at this point would leave it.
        if step == "evidence":
            shared = text_under(tmp_path / "data")
            seen.update(
                left=[path.name for path in (root / "results").iterdir()],
                shared_results=(cloud.root / "results").exists(),
                shared_seed=SEEDS[0] in shared,
                shared_ref=private_record(root, "r1").seed_ref in shared,
                reads=private_reads_refused(root / "results"))

    cloud.transport.on_call = cut_off
    finish(cloud, controller)
    # The partial file was made under the root before the stream began.
    assert len(seen["left"]) == 1 and seen["left"][0].startswith("r1.tar.gz.")
    assert (seen["shared_results"], seen["shared_seed"], seen["shared_ref"]) == (
        False, False, False)
    assert seen["reads"] == ALL_REFUSED


@pytest.mark.parametrize("stage", ["members-written", "store-in-place"])
def test_an_import_cut_off_partway_leaves_a_store_every_reader_refuses(
        tmp_path, monkeypatch, stage):
    cloud, root, controller = seeded_running(tmp_path)
    finish(cloud, controller)
    if stage == "members-written":
        stopping_at(monkeypatch, stores, "write_members")
    else:
        stopping_at(monkeypatch, stores, "sync_tree")
    with pytest.raises(RuntimeError):
        controller.supervise()
    (left,) = [path for path in (root / "stores").iterdir()]
    assert left.name.startswith(".r1.")
    assert not (cloud.root / "stores").exists()
    assert private_reads_refused(left) == ALL_REFUSED
    assert private_reads_refused(root / "stores") == ALL_REFUSED


def imported(tmp_path):
    cloud, root, controller = seeded_running(tmp_path)
    finish(cloud, controller)
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    return cloud, root, root / "stores" / "r1"


@pytest.mark.parametrize("missing", [STORE_MARKER, stores.MARKER, "both"])
def test_a_store_missing_its_marker_or_its_import_metadata_is_still_refused_under_the_root(
        tmp_path, missing):
    cloud, root, store = imported(tmp_path)
    for name in (STORE_MARKER, stores.MARKER) if missing == "both" else (missing,):
        (store / name).unlink()
    assert private_reads_refused(store) == ALL_REFUSED


def a_store(directory):
    """A store with one episode in it, written by the store's own code."""
    for name, data in episode_members().items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return directory


@pytest.mark.parametrize("marked", ["root", "store", "root-through-a-link"])
def test_every_reader_refuses_a_marked_store_with_no_cloud_settings(tmp_path, marked):
    root = tmp_path / "private"
    store = a_store(root / "stores" / "r1")
    (root if marked != "store" else store).joinpath(
        ROOT_MARKER if marked != "store" else STORE_MARKER).write_text("{}")
    if marked == "root-through-a-link":
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "r1").symlink_to(store)
        store = tmp_path / "data" / "r1"
    assert private_reads_refused(store) == ALL_REFUSED


def test_every_reader_still_reads_an_unmarked_store(tmp_path):
    store = a_store(tmp_path / "data")
    assert private_reads_refused(store) == {name: False for name in ALL_REFUSED}


def outcome(read):
    """"refused" when `read` is refused as a private store's read; else what happened, so a
    surface that reads on, or fails some other way, fails the assertion with its reason."""
    try:
        read()
    except PermissionError as error:
        if str(error) == "PRIVATE_STORE_REFUSED":
            return "refused"
        return f"PermissionError: {error}"
    except Exception as error:  # noqa: BLE001 - any other failure is a read that wasn't refused
        return f"{type(error).__name__}: {error}"
    return "read"


def cli_outcome(capsys, *argv):
    """The same for `bh`, whose own envelope turns the refusal into exit 1 and stderr."""
    from balatro_horizons.cli import main

    def read():
        code = main([str(argument) for argument in argv])
        error = capsys.readouterr().err
        if code == 1 and "PRIVATE_STORE_REFUSED" in error:
            raise PermissionError("PRIVATE_STORE_REFUSED")
        raise RuntimeError(f"exit {code}: {error.strip()[-200:]}")

    return outcome(read)


def surfaces(store, monkeypatch, capsys):
    """Each named reader surface, through its own entry point, on `store`. The store sits in
    a folder named `data`, where publish and certify look under the root they are given."""
    import uvicorn

    from balatro_horizons.api.app import create_app
    from balatro_horizons.evidence.publish import publish
    from balatro_horizons.evidence.release import certify_release

    # `bh review` builds its app before serving it; nothing is served.
    monkeypatch.setattr(uvicorn, "run", lambda *arguments, **options: None)
    output = store.parent / "out"
    return {
        "review": lambda: cli_outcome(capsys, "review", "--view-only", "--data-dir", store),
        "review-summary": lambda: cli_outcome(
            capsys, "--data-dir", store, "summarize", "--episode-id", EPISODE_ID,
            "--output", output / "summary.json"),
        "dashboard-api": lambda: outcome(lambda: create_app(store, view_only=True)),
        "export": lambda: cli_outcome(capsys, "--data-dir", store, "export", "--batch-id",
                                      "b1", "--output", output, "--public"),
        "publish": lambda: outcome(lambda: publish(store.parent)),
        "evidence-certify": lambda: outcome(lambda: certify_release(store.parent)),
    }


@pytest.mark.parametrize("own_marker", [True, False], ids=["store-marked", "root-marked-only"])
@pytest.mark.parametrize("surface", ["review", "review-summary", "dashboard-api", "export",
                                     "publish", "evidence-certify"])
def test_each_reader_surface_refuses_a_store_under_the_private_root(
        tmp_path, monkeypatch, capsys, surface, own_marker):
    root = tmp_path / "private"
    store = a_store(root / "stores" / "data")
    (root / ROOT_MARKER).write_text("{}")
    if own_marker:
        (store / STORE_MARKER).write_text("{}")
    before = sorted(path.relative_to(root) for path in root.rglob("*"))
    assert surfaces(store, monkeypatch, capsys)[surface]() == "refused"
    # Refused before anything was written under the root, an index or output included.
    assert sorted(path.relative_to(root) for path in root.rglob("*")) == before


def test_a_store_moved_into_the_data_directory_keeps_its_marker_and_is_refused(tmp_path):
    cloud, root, store = imported(tmp_path)
    moved = tmp_path / "data" / "copied-by-hand"
    shutil.move(store, moved)
    assert (moved / STORE_MARKER).is_file()
    assert private_reads_refused(moved) == ALL_REFUSED
    # So is the data directory around it, and any data directory a reader is pointed at.
    assert refused(lambda: Store(moved / "public_runs" / EPISODE_ID))


def native_episode(store):
    """An episode the run listings all show: a native run played by a configured model."""
    eid = store.create({"evidence_kind": "NATIVE", "agent": "m",
                        "config": {"models": {"m": {"model": "x"}}}})
    store.append(eid, "observation", {"observation_id": 1})
    return eid


@pytest.mark.parametrize("placed", ["copied-by-hand", "public_runs/copied-by-hand"])
def test_the_run_listings_show_only_the_ordinary_episode_beside_a_marked_store(
        tmp_path, placed):
    """A regression guard: no listing walks into a store nested in the data directory, so a
    marked store copied there is neither listed nor a failure."""
    from fastapi.testclient import TestClient

    from balatro_horizons.api.app import create_app

    data = tmp_path / "data"
    ordinary = native_episode(Store(data))
    marked = tmp_path / "private" / "stores" / "r1"
    hidden = native_episode(Store(marked))
    (marked / STORE_MARKER).write_text("{}")
    shutil.copytree(marked, data / placed)
    assert [row["episode_id"] for row in Store(data).list_episodes()] == [ordinary]
    assert honesty_report.run_ids(data) == [ordinary]
    with TestClient(create_app(data, view_only=True)) as client:
        headers = {"X-BH-Operator": client.get("/api/bootstrap").json()["operator_token"]}
        listed = client.get("/api/episodes", headers=headers)
    assert listed.status_code == 200
    assert [row["episode_id"] for row in listed.json()] == [ordinary] != [hidden]


def test_an_ordinary_store_reads_as_before(tmp_path):
    settings = settings_of(infrastructure_budget_usd=1.0)
    cloud = Cloud(tmp_path / "data" / "cloud", settings=settings)
    controller = cloud.controller(channel=None)
    assert controller.launch("r1")["outcome"] == "launched"
    controller.tick()
    record = cloud.ledger.get("r1")
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)
    finish(cloud, controller)
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    assert cloud.game("r1").classification == "ordinary"
    (listed,) = Store(cloud.root / "stores" / "r1").list_episodes()
    assert listed["episode_id"] == EPISODE_ID


@pytest.mark.parametrize("lost", ["classification", "private-record", "private-root"])
def test_a_seeded_run_whose_private_side_cant_be_read_copies_and_imports_nothing(
        tmp_path, lost):
    cloud, root, controller = seeded_running(tmp_path)
    if lost == "classification":
        game = cloud.game("r1")
        game.classification = None
        cloud.ledger.save_game(game)
    elif lost == "private-record":
        (root / "runs" / "r1.json").unlink()
    else:
        root.chmod(0o755)
    finish(cloud, controller)
    controller.supervise()
    record, game = cloud.ledger.get("r1"), cloud.game("r1")
    if lost == "classification":
        assert game.results_copy == "classification_unavailable"
    else:
        # Its seed can't be read to check the status, so the status counts as showing it,
        # and the run ends before any copy is tried.
        assert (game.result, game.results_copy) == ("worker_status_malformed", None)
    assert record.state == "torn_down" and game.store_import is None
    assert not (cloud.root / "results").exists() and not (cloud.root / "stores").exists()
    root.chmod(0o700)
    assert not (root / "results").exists() or not list((root / "results").iterdir())


def test_the_status_row_of_a_seeded_run_is_typed_and_names_nothing_private(tmp_path):
    from balatro_horizons.cloud.status import status_report

    cloud, root, _ = imported(tmp_path)
    report = status_report(Ledger(cloud.root), cloud.settings, cloud.clock())
    (row,) = report["runs"]
    assert set(row) == {"run_id", "batch_id", "classification", "state", "created_at",
                        "deadline", "teardown_reason", "result", "results_copy",
                        "store_import", "summary", "cost_usd", "reserved_usd", "settled_usd"}
    assert (row["classification"], row["summary"]) == (
        "seeded", {"outcome": "WIN", "ante": None, "rounds": None, "actions": None})
    shown = json.dumps(report)
    archive = described(EPISODE_ARCHIVE)["sha256"]
    for private in (SEEDS[0], private_record(root, "r1").seed_ref, EPISODE_ID, archive,
                    str(root)):
        assert private not in shown
    # Nor does the shared record keep any of them.
    for name in ("runs", "games"):
        kept = (cloud.root / name / "r1.json").read_text()
        for private in (SEEDS[0], private_record(root, "r1").seed_ref, EPISODE_ID, archive):
            assert private not in kept


SHOWN = {
    "in-its-reason": lambda status: status | {"reason": f"bh run said {SEEDS[0]}"},
    "escaped-in-its-json": lambda status: status | {"reason": "x" + SEEDS[0]},
    "an-observed-seed": lambda status: status | {
        "observed": status["observed"] | {"seed": "anything"}},
    "a-log-tail": lambda status: status | {"evidence": {"stage_log": "a capped tail"}},
}


@pytest.mark.parametrize("case", sorted(SHOWN))
def test_a_status_that_could_show_the_seed_is_malformed_and_kept_nowhere(tmp_path, case):
    cloud, root, controller = seeded_running(tmp_path)
    status = SHOWN[case](worker_status("failed", "episode", "bh run exit 1", beats=2))
    data = json.dumps(status).encode()
    if case == "escaped-in-its-json":
        # Only once parsed does it read as the seed.
        data = data.replace(SEEDS[0][0].encode(), b"\\u005a")
        assert SEEDS[0].encode() not in data
    cloud.transport.statuses = [data]
    cloud.clock.advance(10)
    controller.tick()
    cloud.assert_torn_down("r1", "worker_status_malformed")
    status = cloud.game("r1").worker_status
    assert status is None or SEEDS[0] not in status.model_dump_json()
    assert SEEDS[0] not in text_under(tmp_path / "data")


def test_no_log_line_result_or_provider_call_names_a_seed(tmp_path, caplog):
    caplog.set_level("DEBUG")
    cloud, root, controller = seeded_running(tmp_path, SEEDS[:1])
    finish(cloud, controller)
    controller.supervise()
    refused = cloud.controller().launch_batch(
        ["r2"], "play", EpisodeChoice(seed_file=seed_file(tmp_path, [SEEDS[2], SEEDS[2]])))
    assert [result["reasons"] for result in refused] == [["SEED_FILE_REPEATS_A_SEED"]]
    seen = "\n".join([caplog.text, json.dumps(refused), repr(cloud.provider.calls),
                      repr([call[1] for call in cloud.transport.calls])])
    for seed in (SEEDS[0], SEEDS[2]):
        assert seed not in seen
    assert private_record(root, "r1").seed_ref not in seen


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "before_seeded")


def test_a_record_and_a_spend_file_written_before_seeded_play_keep_their_keys_when_saved(
        tmp_path):
    from balatro_horizons.cloud.durable import durable_json
    from balatro_horizons.cloud.model_spend import read_spend

    # Each written by the release before seeded play, from its own code.
    with open(os.path.join(FIXTURES, "run.json")) as stream:
        old_run = json.load(stream)
    with open(os.path.join(FIXTURES, "spend.json")) as stream:
        old_spend = json.load(stream)
    ledger = Ledger(tmp_path / "cloud")
    (ledger.root / "runs").mkdir(parents=True, exist_ok=True)
    shutil.copy(os.path.join(FIXTURES, "run.json"), ledger.root / "runs" / "r1.json")
    record = ledger.get("r1")
    assert getattr(record, "classification", None) is None
    assert getattr(record, "configuration", None) is None
    ledger.save(record)
    assert json.loads((ledger.root / "runs" / "r1.json").read_text()) == old_run
    spend = read_spend(os.path.join(FIXTURES, "spend.json"))
    durable_json(tmp_path / "spend.json", spend.model_dump(mode="json"), private=True)
    assert json.loads((tmp_path / "spend.json").read_text()) == old_spend


@pytest.mark.parametrize("name", ["run", "create-refused", "worker-failed", "cancelled"])
def test_the_earlier_releases_terminal_records_read_and_report_under_this_one(tmp_path, name):
    from balatro_horizons.cloud.status import status_report

    # Each written by the release before seeded play, from its own code.
    ledger = Ledger(tmp_path / "cloud")
    (ledger.root / "runs").mkdir(parents=True)
    shutil.copy(os.path.join(FIXTURES, f"{name}.json"), ledger.root / "runs" / "r1.json")
    (record,) = ledger.runs()
    assert record.state == "torn_down" and getattr(record, "classification", None) is None
    report = status_report(ledger, settings_of(), record.history[-1].at)
    (row,) = report["runs"]
    assert (row["run_id"], row["state"]) == ("r1", "torn_down") and "classification" not in row
    assert getattr(record, "configuration", None) is None and "configuration" not in row


@pytest.mark.parametrize("seeded", [False, True], ids=["ordinary", "seeded"])
def test_a_create_the_provider_refuses_still_leaves_a_record_in_the_new_format(
        tmp_path, seeded):
    from balatro_horizons.cloud.provider import ProviderError

    # The rollback cutoff is the first record in the new format, not the first worker.
    cloud, root = seeded_cloud(tmp_path, 1)

    def refusing(spec, **options):
        raise ProviderError("HTTP_422")

    cloud.provider.create_droplet = refusing
    choice = EpisodeChoice(seed_file=seed_file(tmp_path, SEEDS[:1])) if seeded else EpisodeChoice()
    (result,) = cloud.controller().launch_batch(["r1"], "play", choice)
    assert result["outcome"] == "create_failed"
    kept = json.loads((cloud.root / "games" / "r1.json").read_text())
    assert kept["classification"] == ("seeded" if seeded else "ordinary")

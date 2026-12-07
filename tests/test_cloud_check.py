"""A fixed-seed opening check on the controller, offline: its launch refusals and gates, the
seed's private reference and its one push on stdin, the receipt brought home and checked
again, and a sentinel seed that must appear nowhere the controller writes, runs or prints.
The seed in these tests is made up."""

import hashlib
import json
import os
import shlex
import stat
from concurrent.futures import wait
from types import SimpleNamespace

import pytest
from cloud_support import (
    HEAD_FILES,
    Cloud,
    certificate_files,
    cloud_settings,
    packed,
    seed_certificate,
    worker_status,
)
from pydantic import ValidationError

from balatro_horizons.cli import cloud as cloud_cli
from balatro_horizons.cli import main
from balatro_horizons.cli.parser import build_parser
from balatro_horizons.cloud.controller import finished_reason
from balatro_horizons.cloud.install import WORKER_FILES
from balatro_horizons.cloud.ledger import WorkerStatus
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.cloud.status import status_report
from balatro_horizons.config import ROOT

SENTINEL = "ZZSENTNL"
CONFIG = "configs/check/blue-gold.yaml"
WHITE = "configs/check/white.yaml"
PAIR = {"configurations": [["BLUE", "GOLD"]], "profile_hashes": {"BLUE/GOLD": "a" * 64}}
ARCHIVE = packed(HEAD_FILES | {
    CONFIG: (ROOT / CONFIG).read_bytes(),
    WHITE: b"environment:\n  deck: BLUE\n  stake: WHITE\n",
})
CLEAN = {"seed": "deleted", "scratch": "deleted", "ledger": "absent", "lovely_log": "deleted",
         "saves": "failed"}
SHOP = {"jokers": ["Joker"], "vouchers": [], "packs": ["Buffoon Pack"]}


def receipt(**changes):
    return {
        "schema": 1, "kind": "opening_check", "outcome": "reached_shop", "deck": "BLUE",
        "stake": "GOLD", "game_version": "1.0.1", "environment_hash": "b" * 64,
        "seed_matches": True, "first_hand": ["As", "Kd"], "actions_before_shop": ["play_hand"],
        "ante1_blinds": [{"kind": "SMALL", "label": "Small Blind", "skip_tag": None}],
        "touched_shop_randomness": False, "first_shop": SHOP} | changes


def served(**changes):
    return json.dumps(receipt(**changes)).encode()


def seed_file(tmp_path, seeds=(SENTINEL, "ZZOTHER2"), mode=0o600, name="seeds.json"):
    path = tmp_path / "operator" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"seeds": list(seeds)}))
    path.chmod(mode)
    return path


def choice(path, **changes):
    return EpisodeChoice(config=CONFIG, seed_file=path, **changes)


@pytest.fixture
def cloud(tmp_path):
    cloud = Cloud(tmp_path / "data" / "cloud")
    seed_certificate(cloud.root, certificate_files(PAIR))
    cloud.seeded = True
    cloud.git.archive = ARCHIVE
    return cloud


def settle(controller):
    wait(list(controller.steps.values()))
    controller.collect()


def installed(cloud, path, run_id="r1"):
    """Launch a check, install its worker, and move the run to running."""
    controller = cloud.controller(channel=None)
    assert controller.launch(run_id, "check", choice(path))["outcome"] == "launched"
    controller.tick()
    settle(controller)
    record = cloud.ledger.get(run_id)
    record.grace_from = cloud.clock()
    record.move("running", record.grace_from)
    cloud.ledger.save(record)
    return controller


def finishes(cloud, controller, run_id="r1", data=None, state="finished", reason=None):
    """The worker's last status, with a receipt of `data` beside it when there is one."""
    status = worker_status(state, "check", reason) | {
        "observed": {"kernel": "6.8.0-test", "check_cleanup": CLEAN}}
    if data is not None:
        status["receipt"] = {"bytes": len(data)}
    cloud.transport.receipt, cloud.transport.statuses = data, [status]
    controller.tick()
    settle(controller)
    return cloud.ledger.get(run_id)


def calls_for(cloud, step):
    return [call for call in cloud.transport.calls if call[0] == step]


def refusal(cloud, kind, selected):
    result = cloud.controller().launch("r1", kind, selected)
    assert result["outcome"] == "refused" and len(result["reasons"]) == 1
    assert cloud.ledger.get("r1") is None and cloud.creates() == []
    assert not (cloud.root.parent / "seed-checks").exists()
    return result["reasons"][0]


def bad_file(**changes):
    return lambda tmp: choice(seed_file(tmp, **changes))


REFUSALS = {
    "no-seed-file": ("check", lambda tmp: EpisodeChoice(config=CONFIG), "CHECK_NEEDS_SEED_FILE"),
    "play-with-file": ("play", bad_file(), "SEED_FILE_ONLY_FOR_CHECK"),
    "certify-with-file": ("certify", bad_file(), "SEED_FILE_ONLY_FOR_CHECK"),
    "model-agent": ("check", lambda tmp: choice(seed_file(tmp), agent="luna6"),
                    "CHECK_TAKES_THE_HEURISTIC"),
    "allow-paid": ("check", lambda tmp: choice(seed_file(tmp), allow_paid=True),
                   "CHECK_TAKES_THE_HEURISTIC"),
    "group-readable": ("check", bad_file(mode=0o644), "SEED_FILE_NOT_PRIVATE"),
    "group-and-other": ("check", bad_file(mode=0o640), "SEED_FILE_NOT_PRIVATE"),
    "absent": ("check", lambda tmp: choice(tmp / "absent.json"), "SEED_FILE_NOT_PRIVATE"),
    "not-a-string": ("check", bad_file(seeds=[7]), "SEED_SLOT_MISSING"),
    "no-slot": ("check", bad_file(seeds=[]), "SEED_SLOT_MISSING"),
    "deck-unset": ("check", lambda tmp: EpisodeChoice(
        config="configs/smoke.yaml", seed_file=seed_file(tmp)), "SEED_CHECK_DECK_OR_STAKE_UNSET"),
    "not-gold": ("check", lambda tmp: EpisodeChoice(config=WHITE, seed_file=seed_file(tmp)),
                 "SEED_CHECK_STAKE_NOT_GOLD"),
}


@pytest.mark.parametrize(("kind", "make", "code"), REFUSALS.values(), ids=REFUSALS)
def test_a_launch_the_check_cannot_take_is_refused_with_nothing_recorded(
        cloud, tmp_path, kind, make, code):
    assert refusal(cloud, kind, make(tmp_path)) == code


def test_a_check_batch_of_more_than_one_run_is_refused(cloud, tmp_path):
    results = cloud.controller().launch_batch(["r1", "r2"], "check", choice(seed_file(tmp_path)))
    assert [result["reasons"] for result in results] == [["CHECK_TAKES_ONE_RUN"]] * 2
    assert cloud.ledger.runs() == [] and cloud.creates() == []


def test_a_check_whose_pair_has_no_certificate_is_refused_before_anything_is_recorded(
        cloud, tmp_path):
    cloud.root.joinpath("certified").rename(cloud.root.parent / "elsewhere")
    seed_certificate(cloud.root)
    assert refusal(cloud, "check", choice(seed_file(tmp_path))) == (
        "CERTIFICATE_CONFIGURATION_MISSING")


def test_the_command_takes_a_seed_file_and_slot_and_needs_the_provider_flag(
        tmp_path, monkeypatch, capsys):
    path, config = seed_file(tmp_path), tmp_path / "cloud.yaml"
    config.write_text(json.dumps(cloud_settings().model_dump()))
    flags = ["cloud", "launch", "r1", "--kind", "check", "--config", CONFIG, "--seed-file",
             str(path), "--slot", "1", "--data-dir", str(tmp_path / "data"),
             "--cloud-config", str(config)]
    assert build_parser().parse_args(flags).slot == 1

    def forbidden():
        raise AssertionError("no client may be built without the flag")

    monkeypatch.setattr(cloud_cli, "client_from_environment", forbidden)
    assert main(flags) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "PROVIDER_CALLS_NOT_ALLOWED"}
    assert not (tmp_path / "data" / "seed-checks").exists()


def test_a_launch_keeps_a_random_reference_in_a_private_root_beside_the_ledger(cloud, tmp_path):
    path = seed_file(tmp_path)
    controller = cloud.controller()
    assert controller.launch("r1", "check", choice(path))["outcome"] == "launched"
    controller.cancel("r1", now=True)
    assert controller.launch("r2", "check", choice(path))["outcome"] == "launched"
    first, second = (cloud.ledger.get(run).seed_ref for run in ("r1", "r2"))
    assert len({first, second}) == 2
    derived = [hashlib.sha256(data).hexdigest() for data in (
        SENTINEL.encode(), path.read_bytes(), json.dumps({"seeds": [SENTINEL]}).encode())]
    assert not [digest for digest in derived for ref in (first, second) if ref in digest]
    root = cloud.root.parent / "seed-checks"
    assert not root.is_relative_to(cloud.root) and stat.S_IMODE(root.stat().st_mode) == 0o700
    kept = root / "refs" / f"{first}.json"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert json.loads(kept.read_text()) == {"file": str(path.absolute()), "slot": 0}
    assert json.loads((cloud.root / "runs" / "r1.json").read_text())["seed_ref"] == first


def test_the_install_pushes_the_one_seed_on_stdin_after_the_certificate(cloud, tmp_path):
    installed(cloud, seed_file(tmp_path))
    steps = cloud.transport.steps()
    assert steps == ["probe", *["push_worker"] * (len(WORKER_FILES) + 2), "push_bundle",
                     "push_harness", "push_certificate", "push_seed", "start"]
    (push,) = calls_for(cloud, "push_seed")
    assert push[2] == json.dumps({"seeds": [SENTINEL]}).encode()
    assert shlex.split(push[1][-1])[-1] == "/var/lib/bh-worker/seed.json"
    assert [call[0] for call in cloud.transport.calls if SENTINEL in json.dumps(call[1])] == []
    start = shlex.split(calls_for(cloud, "start")[0][1][-1])
    assert start[start.index("--kind") + 1] == "check"
    assert start[start.index("--config") + 1] == CONFIG and "--certificate-sha256" in start
    assert not [part for part in start if part.startswith("--agent")]


def test_a_receipt_is_copied_checked_again_and_kept_privately_with_its_outcome(cloud, tmp_path):
    controller = installed(cloud, seed_file(tmp_path))
    record = finishes(cloud, controller, data=served())
    cloud.assert_torn_down("r1", "succeeded")
    assert record.receipt == "reached_shop"
    (copy,) = calls_for(cloud, "receipt")
    assert shlex.split(copy[1][-1])[:4] == ["head", "-c", str(64 * 1024 + 1),
                                            "/var/lib/bh-worker/receipt.json"]
    kept = cloud.root.parent / "seed-checks" / "receipts" / "r1.json"
    assert json.loads(kept.read_text()) == receipt() and stat.S_IMODE(kept.stat().st_mode) == 0o600
    # The record holds the outcome code alone, and nothing is imported or archived.
    assert "first_hand" not in record.model_dump_json()
    assert (record.results_copy, record.store_import, record.import_pending) == (
        None, None, False)
    assert calls_for(cloud, "evidence") == [] and not (cloud.root / "stores").exists()


@pytest.mark.parametrize("data", [
    served(first_hand=[SENTINEL]),
    served(actions_before_shop=[f"play:{SENTINEL}"]),
    json.dumps(receipt() | {"extra": 1}).encode(),
    b"{not json",
    served(stake="gold"),
], ids=["seed-in-hand", "seed-in-action", "extra-key", "not-json", "bad-value"])
def test_a_receipt_that_fails_the_controllers_check_is_refused_and_stores_nothing(
        cloud, tmp_path, data):
    controller = installed(cloud, seed_file(tmp_path))
    record = finishes(cloud, controller, data=data)
    cloud.assert_torn_down("r1", "receipt_not_stored")
    assert record.receipt == "receipt_refused"
    assert not (cloud.root.parent / "seed-checks" / "receipts").exists()


def test_a_finished_check_with_no_receipt_is_missing_and_fails(cloud, tmp_path):
    controller = installed(cloud, seed_file(tmp_path))
    record = finishes(cloud, controller)
    cloud.assert_torn_down("r1", "receipt_not_stored")
    assert record.receipt == "receipt_missing" and calls_for(cloud, "receipt") == []


def test_a_failed_check_keeps_its_cleanup_and_stores_no_receipt(cloud, tmp_path):
    controller = installed(cloud, seed_file(tmp_path))
    record = finishes(cloud, controller, state="failed", reason="bh check-opening exit 1")
    cloud.assert_torn_down("r1", "worker_failed:check")
    assert (record.receipt, record.worker_status.observed["check_cleanup"].saves) == (
        "receipt_missing", "failed")


@pytest.mark.parametrize(("receipt_code", "reason"), [
    ("reached_shop", "succeeded"), ("opening_ended_before_shop", "succeeded"),
    ("receipt_refused", "receipt_not_stored"), ("receipt_missing", "receipt_not_stored"),
    (None, "receipt_not_stored"),
])
def test_a_check_succeeds_only_with_a_receipt_outcome_stored(receipt_code, reason):
    assert finished_reason(SimpleNamespace(kind="check", receipt=receipt_code)) == reason


def test_a_check_status_closes_its_stage_receipt_and_cleanup():
    base = {"stage": "check", "state": "finished"}
    status = WorkerStatus.model_validate(base | {
        "receipt": {"bytes": 900}, "observed": {"check_cleanup": CLEAN}})
    assert status.receipt.bytes == 900 and status.observed["check_cleanup"].seed == "deleted"
    for bad in ({"receipt": {"bytes": 64 * 1024 + 1}},
                {"observed": {"check_cleanup": CLEAN | {"seed": "incomplete"}}},
                {"observed": {"check_cleanup": "done"}}, {"observed": {"kernel": CLEAN}},
                {"observed": {"seed": SENTINEL}}):
        with pytest.raises(ValidationError):
            WorkerStatus.model_validate(base | bad)


def test_the_seed_appears_only_in_its_file_and_on_the_pushes_stdin(
        cloud, tmp_path, capsys):
    path = seed_file(tmp_path)
    pushed = json.dumps({"seeds": [SENTINEL]}).encode()
    controller = installed(cloud, path)
    finishes(cloud, controller, data=served())
    finishes(cloud, installed(cloud, path, "r2"), "r2", state="failed", reason="exit 1")
    finishes(cloud, installed(cloud, path, "r3"), "r3", data=served())
    assert [cloud.ledger.get(run).teardown_reason for run in ("r1", "r2", "r3")] == [
        "succeeded", "worker_failed:check", "succeeded"]
    for result in cloud.ledger.runs():
        cloud_cli.print_line({"run_id": result.run_id, "state": result.state})
    cloud_cli.emit(status_report(cloud.ledger, cloud.settings, cloud.clock()))
    printed = capsys.readouterr()
    assert path.read_bytes().count(SENTINEL.encode()) == 1
    hidden = [SENTINEL.encode(), *(hashlib.sha256(secret).hexdigest().encode() for secret in (
        SENTINEL.encode(), path.read_bytes(), pushed))]
    for directory, folders, files in os.walk(cloud.root.parent):
        for name in folders + files:
            full = os.path.join(directory, name)
            contents = open(full, "rb").read() if name in files else b""
            assert not [secret for secret in hidden if secret in full.encode() + contents], full
    for step, argv, stdin, _ in cloud.transport.calls:
        assert not [secret for secret in hidden if secret.decode() in json.dumps(argv)]
        carried = stdin if isinstance(stdin, bytes) else b""
        assert (SENTINEL.encode() in carried) == (step == "push_seed"), step
        assert not [secret for secret in hidden[1:] if secret in carried]
    assert [call[2] for call in calls_for(cloud, "push_seed")] == [pushed] * 3
    assert not [secret for secret in hidden if secret.decode() in printed.out + printed.err]

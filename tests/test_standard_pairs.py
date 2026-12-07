"""One admission rule: a deck and stake on the standard list, under a certificate whose single
launch-state profile hash the fresh process must match before any menu or start request."""

import inspect
import io
import json
import tarfile
from copy import deepcopy
from types import SimpleNamespace

import pytest
from cloud_support import (
    BUNDLE_SHA256,
    HEAD_FILES,
    NATIVE_FINGERPRINT,
    Cloud,
    certificate_files,
    packed,
    seed_certificate,
    snapshot,
)

from balatro_horizons.cloud import certificates
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.config import Environment
from balatro_horizons.evidence import certification, publish
from balatro_horizons.evidence.collect import runtime
from balatro_horizons.game import session as native
from balatro_horizons.game.contract import NativeFailure
from balatro_horizons.storage.journal import atomic_json, digest

PROFILE = {"wins": 0, "unlocked": True}
PROFILE_HASH = digest(PROFILE)
PLASMA_GOLD = Environment(deck="PLASMA", stake="GOLD")
OLD_SCHEMA = {"profile_hash": None, "configurations": [["RED", "WHITE"], ["RED", "GOLD"]],
              "profile_hashes": {"RED/WHITE": PROFILE_HASH, "RED/GOLD": PROFILE_HASH}}


def code_of(call):
    """The refusal code `call` raises, or None when it returns."""
    try:
        call()
    except NativeFailure as error:
        return error.code
    except (certificates.CertificateRefused, ValueError) as error:
        return str(error)
    return None


# The worker's gate: the run gate on the Droplet, and the game it admits.

@pytest.fixture
def gate(tmp_path, monkeypatch):
    """A new-schema certificate where the run gate reads it, bound to the lock below."""
    monkeypatch.setattr(certification, "ROOT", tmp_path)
    monkeypatch.setattr(certification, "accepted_source_matches", lambda cert: True)
    path = tmp_path / "private/capability-certificate.json"
    certificate = {"status": "passed", "platform": "windows", "environment_hash": digest(LOCK),
                   "profile_hash": PROFILE_HASH}

    def write(**changes):
        atomic_json(path, {k: v for k, v in (certificate | changes).items() if v is not None})

    write()
    return write


LOCK = {"pinned": True}


def test_a_standard_pair_the_configurations_list_never_named_is_admitted(gate):
    assert code_of(lambda: certification.require_environment_certificate(LOCK, PLASMA_GOLD)) is None


@pytest.mark.parametrize("environment", [Environment(deck="NOT_A_DECK", stake="GOLD"),
                                         Environment(deck="PLASMA", stake="NOT_A_STAKE")])
def test_a_pair_off_the_standard_list_is_refused_at_the_worker(gate, environment):
    assert code_of(lambda: certification.require_environment_certificate(LOCK, environment)) == (
        "NATIVE_CAPABILITY_CERTIFICATE_MISMATCH")


@pytest.mark.parametrize("changes", [OLD_SCHEMA, {"profile_hash": None},
                                     {"profile_hash": "not a hash"}], ids=["old", "none", "bad"])
def test_a_certificate_without_one_well_formed_profile_hash_is_refused_at_the_worker(gate, changes):
    gate(**changes)
    assert code_of(lambda: certification.require_environment_certificate(
        LOCK, Environment())) == "NATIVE_CAPABILITY_CERTIFICATE_MISMATCH"


class Bridge:
    """A fresh process whose launch state carries `profile`, recording each request."""

    def __init__(self, profile, started=("PLASMA", "GOLD")):
        self.calls, self.stopped, self.instance_id, self.calibration = [], False, None, False
        self.profile, self.started = profile, started

    def verify_files(self):
        return LOCK

    def launch(self):
        self.instance_id = "owned"
        return {"bh": {"profile": deepcopy(self.profile), "ready": True, "busy": False}}

    def rpc(self, method, params=None, request_id=None):
        self.calls.append(method)
        deck, stake = self.started
        return {"deck": deck, "stake": stake, "state": "BLIND_SELECT",
                "bh": {"profile": {"moved": "after start"}, "ready": True, "busy": False}}

    def verify_identity(self, state):
        pass

    def stop(self):
        self.stopped = True

    def _close_rpc(self):
        pass


@pytest.fixture
def launched(monkeypatch):
    def open_game(certificate, bridge, environment=PLASMA_GOLD):
        monkeypatch.setattr(native, "make_bridge", lambda environment: bridge)
        monkeypatch.setattr(certification, "require_environment_certificate",
                            lambda lock, environment: certificate)
        return code_of(lambda: native.NativeGame(environment, "SEED"))
    return open_game


@pytest.mark.parametrize("certificate", [
    {"profile_hash": digest({"other": True})}, {"profile_hash": None}, {"profile_hash": 7},
    {"profile_hashes": {"PLASMA/GOLD": PROFILE_HASH}}], ids=["mismatch", "none", "bad", "old"])
def test_a_profile_mismatch_closes_the_process_before_any_menu_or_start_request(
        launched, certificate):
    bridge = Bridge(PROFILE)
    assert launched(certificate, bridge) == "FROZEN_PROFILE_MISMATCH"
    assert "menu" not in bridge.calls and "start" not in bridge.calls
    assert bridge.stopped


def test_a_launch_state_without_a_profile_fails_closed_before_any_start(launched):
    bridge = Bridge(None)
    assert launched({"profile_hash": PROFILE_HASH}, bridge) == "FROZEN_PROFILE_MISMATCH"
    assert bridge.calls == [] and bridge.stopped


def test_no_launch_profile_against_no_profile_hash_still_fails_closed(launched):
    bridge = Bridge(None)
    assert launched({"status": "passed"}, bridge) == "FROZEN_PROFILE_MISMATCH"
    assert bridge.calls == [] and bridge.stopped


def test_the_launch_profile_admits_the_start_whatever_the_profile_after_it(launched):
    bridge = Bridge(PROFILE)
    assert launched({"profile_hash": PROFILE_HASH}, bridge) is None
    assert bridge.calls[:2] == ["menu", "start"] and not bridge.stopped


def test_a_start_of_another_deck_or_stake_is_refused_after_the_start(launched):
    bridge = Bridge(PROFILE, started=("RED", "GOLD"))
    assert launched({"profile_hash": PROFILE_HASH}, bridge) == "NATIVE_CONFIGURATION_MISMATCH"
    assert bridge.stopped


def test_plasma_gold_end_to_end_through_the_worker(gate, monkeypatch):
    """The real run gate reads the stored certificate, then the game starts the pair."""
    bridge = Bridge(PROFILE)
    monkeypatch.setattr(native, "make_bridge", lambda environment: bridge)
    assert code_of(lambda: native.NativeGame(PLASMA_GOLD, "SEED").close()) is None
    assert bridge.calls[:2] == ["menu", "start"]


# The battery: the launch-state profile of each fresh startup process.

def test_a_startup_session_keeps_its_launch_state_profile_hash(monkeypatch):
    bridge = Bridge(PROFILE)
    monkeypatch.setattr(native, "make_bridge", lambda environment: bridge)
    with native.NativeSession(Environment()) as session:
        assert getattr(session, "launch_profile_hash", None) == PROFILE_HASH


def test_the_profile_audits_record_each_fresh_process_launch_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    configs = [SimpleNamespace(environment=Environment(stake=stake)) for stake in ("WHITE", "GOLD")]
    sample = {"profile_hash": "p" * 64, "rule_entries": 1, "rules_hash": "r",
              "environment_hash": "e", "identity": "BalatroHorizons"}
    process = {"WHITE": sample, "GOLD": sample}
    assert "launch_hashes" in inspect.signature(runtime.write_profile_audits).parameters
    results = runtime.write_profile_audits(configs, [process, process], ["a" * 64, "b" * 64])
    assert results["WHITE"].get("launch_profile_hashes") == ["a" * 64, "b" * 64]
    written = json.loads((tmp_path / "reports/verification/runtime-audit.json").read_text())
    assert written.get("launch_profile_hashes") == ["a" * 64, "b" * 64]


def audits(root, white, gold=None, processes=2):
    for stake, hashes in (("WHITE", white), ("GOLD", white if gold is None else gold)):
        atomic_json(root / f"reports/verification/runtime-audit-{stake}.json",
                    {"fresh_processes": processes, "launch_profile_hashes": hashes})


@pytest.mark.parametrize(("white", "gold", "expected"), [
    ([PROFILE_HASH] * 2, None, PROFILE_HASH),
    ([PROFILE_HASH, "a" * 64], None, "PROFILE_DRIFT"),
    ([PROFILE_HASH] * 2, ["a" * 64] * 2, "PROFILE_DRIFT"),
    ([PROFILE_HASH], None, "PROFILE_DRIFT"),
    ([PROFILE_HASH, None], None, "PROFILE_DRIFT"),
    (None, None, "PROFILE_DRIFT"),
    (["x" * 64] * 2, None, "PROFILE_DRIFT"),
], ids=["equal", "divergent", "across-stakes", "one-process", "missing-one", "missing", "bad"])
def test_publish_takes_one_profile_hash_only_from_present_equal_launch_hashes(
        tmp_path, white, gold, expected):
    audits(tmp_path, white, gold, processes=2)
    launch_profile = getattr(publish, "launch_profile", None)
    assert launch_profile is not None
    try:
        found = launch_profile(tmp_path)
    except ValueError as error:
        found = str(error)
    assert found == expected


def test_the_published_certificate_carries_one_profile_hash_and_no_pair_lists():
    certificate = publish._certificate("l" * 64, "s", "n", PROFILE_HASH, {"SHOP"}, "linux")
    assert certificate.get("profile_hash") == PROFILE_HASH
    assert not {"configurations", "profile_hashes", "profile_only_pairs"} & set(certificate)


# The controller: the store, and the selected certificate a launch reads.

AUDIT = "reports/verification/runtime-audit.json"


def evidence(certificate=(), hashes=(PROFILE_HASH, PROFILE_HASH)):
    files = {name: data for name, data in
             certificate_files({"profile_hash": PROFILE_HASH} | dict(certificate)).items()}
    members = {"private/" + name: data for name, data in files.items()}
    audit = {"fresh_processes": 2} if hashes is None else {
        "fresh_processes": len(hashes), "launch_profile_hashes": list(hashes)}
    members[AUDIT] = json.dumps(audit).encode()
    return members


def archive(tmp_path, members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    path = tmp_path / "evidence.tar.gz"
    path.write_bytes(buffer.getvalue())
    return path


RECORD = SimpleNamespace(run_id="r0", harness=SimpleNamespace(native_fingerprint=NATIVE_FINGERPRINT))


def store(tmp_path, members):
    ledger = tmp_path / "ledger"
    seed_certificate(ledger)
    before = snapshot(ledger / "certified")
    outcome = certificates.store_certificate(archive(tmp_path, members), RECORD, BUNDLE_SHA256,
                                             ledger)
    return outcome, before, snapshot(ledger / "certified")


def test_the_store_keeps_a_certificate_whose_launch_hashes_back_its_profile_hash(tmp_path):
    outcome, before, after = store(tmp_path, evidence())
    assert outcome == "stored" and after != before


@pytest.mark.parametrize(("members"), [
    evidence(hashes=None), evidence(hashes=(PROFILE_HASH, "a" * 64)),
    evidence(hashes=(PROFILE_HASH,)), evidence(hashes=("a" * 64, "a" * 64)),
    evidence(OLD_SCHEMA), evidence({"profile_hash": "not a hash"}, hashes=("not a hash",) * 2),
], ids=["missing", "divergent", "one-process", "other-profile", "old-schema", "malformed"])
def test_the_store_refuses_missing_or_divergent_evidence_and_keeps_the_selection(
        tmp_path, members):
    outcome, before, after = store(tmp_path, members)
    assert outcome == "profile_evidence_mismatch"
    assert after == before


HARNESS = SimpleNamespace(native_fingerprint=NATIVE_FINGERPRINT)


def selected(tmp_path, changes, configuration):
    seed_certificate(tmp_path, certificate_files({"profile_hash": PROFILE_HASH} | changes))
    return code_of(lambda: certificates.selected_certificate(
        tmp_path, BUNDLE_SHA256, HARNESS, configuration))


def test_the_controller_admits_a_standard_pair_the_configurations_list_never_named(tmp_path):
    assert selected(tmp_path, {}, ("PLASMA", "GOLD")) is None


@pytest.mark.parametrize("configuration", [("NOT_A_DECK", "GOLD"), ("PLASMA", "NOT_A_STAKE")])
def test_the_controller_refuses_a_pair_off_the_standard_list(tmp_path, configuration):
    assert selected(tmp_path, {}, configuration) == "CERTIFICATE_CONFIGURATION_MISSING"


@pytest.mark.parametrize("changes", [OLD_SCHEMA, {"profile_hash": None},
                                     {"profile_hash": "not a hash"}], ids=["old", "none", "bad"])
def test_the_controller_refuses_a_certificate_without_one_profile_hash(tmp_path, changes):
    assert selected(tmp_path, changes, ("RED", "WHITE")) == "CERTIFICATE_PROFILE_MISSING"


def test_plasma_gold_end_to_end_through_the_controller(tmp_path):
    config = "configs/check/plasma-gold.yaml"
    cloud = Cloud(tmp_path / "cloud")
    seed_certificate(cloud.root, certificate_files({"profile_hash": PROFILE_HASH}))
    cloud.seeded = True
    cloud.git.archive = packed(HEAD_FILES | {
        config: b"environment:\n  deck: PLASMA\n  stake: GOLD\n"})
    result = cloud.controller().launch("r1", "play", EpisodeChoice(config=config))
    assert result["outcome"] == "launched"

"""The check kind alone may start a pair certified for its start and profile only."""

import json
from unittest.mock import Mock

import pytest
from cloud_support import (
    HEAD_FILES,
    Cloud,
    certificate_files,
    cloud_settings,
    packed,
    seed_certificate,
)
from test_cloud_check import ARCHIVE, CONFIG, choice, refusal, seed_file
from test_linux_platform import GATE_LOCK, LINUX, linux_certificate  # noqa: F401

from balatro_horizons import run_configuration
from balatro_horizons.cloud.model_run import EpisodeChoice
from balatro_horizons.config import ROOT, load_config
from balatro_horizons.evidence import certification
from balatro_horizons.evidence.profile_pairs import PAIRS_SCOPE
from balatro_horizons.game.session import NativeFailure
from balatro_horizons.harness import opening_check

LISTED = {"pairs": [["BLUE", "GOLD"]], "scope": PAIRS_SCOPE, "restoration_certified": False}
PROFILES = {"RED/GOLD": "a" * 64, "BLUE/GOLD": "b" * 64}
MISSING = "CERTIFICATE_CONFIGURATION_MISSING"
BLUE_GOLD = LINUX.model_copy(update={"deck": "BLUE", "stake": "GOLD"})
UNLISTED = {
    "unlisted": {"profile_only_pairs": LISTED | {"pairs": [["BLUE", "WHITE"]]}},
    "restoration-certified": {"profile_only_pairs": LISTED | {"restoration_certified": True}},
    "other-scope": {"profile_only_pairs": LISTED | {"scope": "restoration"}},
    "no-profile": {"profile_hashes": {"RED/GOLD": "a" * 64}},
}


@pytest.fixture
def cloud(tmp_path):
    cloud = Cloud(tmp_path / "data" / "cloud", settings=cloud_settings(max_concurrent_workers=2))
    cloud.seeded, cloud.git.archive = True, ARCHIVE
    return cloud


def seed(cloud, **changes):
    seed_certificate(cloud.root, certificate_files({
        "configurations": [["RED", "GOLD"]], "profile_hashes": PROFILES,
        "profile_only_pairs": LISTED, **changes}))


def test_only_the_check_kind_is_admitted_a_listed_pair(cloud, tmp_path):
    seed(cloud)
    play = EpisodeChoice(config=CONFIG)
    assert cloud.controller().launch("r2", "play", play)["reasons"] == [MISSING]
    results = cloud.controller().launch_batch(["r3", "r4"], "play", play)
    assert [result["reasons"] for result in results] == [[MISSING]] * 2
    assert cloud.ledger.runs() == [] and cloud.creates() == []
    assert cloud.controller().launch("r5", "check", choice(seed_file(tmp_path)))[
        "outcome"] == "launched"


@pytest.mark.parametrize("changes", UNLISTED.values(), ids=UNLISTED)
def test_a_pair_the_certificate_does_not_vouch_for_is_refused_for_check(cloud, tmp_path, changes):
    seed(cloud, **changes)
    assert refusal(cloud, "check", choice(seed_file(tmp_path))) == MISSING


def write(path, **changes):
    certificate = json.loads(path.read_text())
    path.write_text(json.dumps({"configurations": [["RED", "GOLD"]], "profile_hashes": PROFILES,
                                "profile_only_pairs": LISTED, **certificate, **changes}))


def test_the_worker_gate_admits_a_listed_pair_only_inside_the_opt_in(linux_certificate):  # noqa: F811
    path, _ = linux_certificate
    write(path)
    red = BLUE_GOLD.model_copy(update={"deck": "RED"})
    with pytest.raises(NativeFailure, match="^NATIVE_CAPABILITY_CERTIFICATE_MISMATCH$"):
        certification.require_environment_certificate(GATE_LOCK, BLUE_GOLD)
    with certification.profile_only_admission():
        assert certification.require_environment_certificate(GATE_LOCK, BLUE_GOLD)
        assert certification.require_environment_certificate(GATE_LOCK, red)
        for changes in UNLISTED.values():
            write(path, **changes)
            with pytest.raises(NativeFailure):
                certification.require_environment_certificate(GATE_LOCK, BLUE_GOLD)


# A certificate whose block lists a pair outside the committed list, with a profile for it.
BLACK = {"profile_only_pairs": LISTED | {"pairs": [["BLACK", "GOLD"]]},
         "profile_hashes": PROFILES | {"BLACK/GOLD": "c" * 64}}


def test_a_listed_pair_outside_the_committed_list_is_refused_even_with_the_opt_in(
        cloud, tmp_path, linux_certificate):  # noqa: F811
    seed(cloud, **BLACK)
    cloud.git.archive = packed(HEAD_FILES | {"configs/check/black.yaml":
                                             b"environment:\n  deck: BLACK\n  stake: GOLD\n"})
    selected = EpisodeChoice(config="configs/check/black.yaml", seed_file=seed_file(tmp_path))
    assert refusal(cloud, "check", selected) == MISSING
    write(linux_certificate[0], **BLACK)
    with certification.profile_only_admission(), pytest.raises(NativeFailure):
        certification.require_environment_certificate(
            GATE_LOCK, BLUE_GOLD.model_copy(update={"deck": "BLACK"}))


def test_the_dashboard_start_refuses_a_listed_pair(linux_certificate, monkeypatch):  # noqa: F811
    write(linux_certificate[0])
    monkeypatch.setattr("balatro_horizons.evidence.lock.read_lock", lambda *a: GATE_LOCK)
    with pytest.raises(ValueError, match="^NATIVE_CAPABILITY_CERTIFICATE_MISMATCH$"):
        run_configuration.require_native_selection(BLUE_GOLD)


@pytest.mark.parametrize("failing", ["create", "drive", None])
def test_the_opening_check_opts_in_for_create_game_only(monkeypatch, failing):
    seen = []

    def step(name, result):
        def run(*args, **kwargs):
            seen.append(certification._PROFILE_ONLY.get())
            if failing == name:
                raise RuntimeError(name)
            return result
        return run

    monkeypatch.setattr("balatro_horizons.service.RunService.create_game",
                        step("create", Mock()))
    monkeypatch.setattr(opening_check, "_drive", step("drive", {}))
    try:
        opening_check.check_opening(load_config(ROOT / CONFIG), "ZZSENTNL", offline=True)
    except RuntimeError:
        pass
    assert seen[0] is True and not any(seen[1:]) and certification._PROFILE_ONLY.get() is False

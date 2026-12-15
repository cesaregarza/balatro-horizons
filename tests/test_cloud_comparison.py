"""Synthetic, read-only comparison fixtures. No provider or game process."""

import json
from types import SimpleNamespace

import pytest
from seeded_support import SEEDS
from test_cloud_scores import per_game_launch

from balatro_horizons.cloud import comparison, seeded
from balatro_horizons.cloud.ledger import EpisodeSummary, Harness, LaunchPair
from balatro_horizons.cloud.scores import ScoreArchive, combined
from balatro_horizons.cloud.stores import stores_path


def test_comparison_matches_the_study_alias_and_a_manual_restart(tmp_path, monkeypatch):
    ledger, view, games = per_game_launch(tmp_path / "data")
    ledger.root.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "bindings"
    root.mkdir(mode=0o700)
    seeded.confirm_marker(root)
    settings = SimpleNamespace(seeded_root=root)
    study, episode = "b" * 32, "c" * 32
    archive = ScoreArchive(studies=[study], pools=[])
    failed, replay, old = games["game-4"], games["replay-4"], games["game-1"]
    failed.results_copy = "copied"
    failed.seeded_summary.actions = 1
    failed.seeded_summary.evidence = "native"
    failed.harness = replay.harness = Harness(bytes=12, sha256="a" * 64, commit="b" * 40,
                                               native_fingerprint="c" * 64)
    old.seeded_summary.evidence = old.model_run.reasoning_effort = None
    old.model_run.agent = "player"
    pair = LaunchPair(deck="RED", stake="GOLD")
    for game in (old, failed, replay):
        seeded.bind(root, game.game_id, 0, SEEDS[0], pair)
        record = seeded.seeded_run(root, game.game_id)
        record.start_sent = True
        record.episode = EpisodeSummary(episode_id=episode)
        seeded.save_run(root, record)
    store = stores_path(root) / old.game_id
    public = {"agent": "player", "evidence_kind": "NATIVE", "evaluation_eligible": True,
              "config": {"models": {"player": {"model": "example",
                                                "settings": {"reasoning_effort": "medium"}}},
                         "deck": "RED", "stake": "GOLD"}}
    for folder, manifest in (("public_runs", public), ("private_runs", {"seed": SEEDS[0]})):
        path = store / folder / episode
        path.mkdir(parents=True)
        (path / "manifest.json").write_text(json.dumps(manifest))
    links = [SimpleNamespace(run_id=old.game_id)]
    envelope = SimpleNamespace(crosswalk=SimpleNamespace(links=links))
    monkeypatch.setattr(comparison, "read_envelope", lambda *_: envelope)
    view.history = view.history[:1]
    view.state, view.order, view.variants = "stopped", [failed.game_id], view.variants[1:]
    manual = view.model_copy(update={"order": [replay.game_id], "variants": []})
    history = [(view, False), (manual, False)]
    selection = comparison.Selection(launches=[view.key],
                                      restarts={failed.game_id: replay.game_id}, study=study)

    def card():
        choice = comparison.selected(ledger, settings, history, games, archive, selection)
        return combined(ledger, choice)[view.key]

    result = card()
    assert result["paired"] == 1 and result["finished"] == 2
    assert [(r["agent"], r["effort"], r["model_usd"]) for r in result["rows"]] == [
        ("sample", "medium", 0.2), ("sample", "high", 0.3)]
    assert old.model_run.agent == "player" and old.seeded_summary.evidence is None
    assert not (store / "index.sqlite3").exists()
    for secret in (SEEDS[0], study, episode, "player", failed.game_id, replay.game_id):
        assert secret not in json.dumps(result)

    choice = comparison.selected(ledger, settings, history, games, archive, selection)
    proof = comparison.Published.attest(choice, games, study)
    assert SEEDS[0] not in proof.model_dump_json()
    # A receipt already published must keep verifying: no record is rewritten for display.
    assert proof.digest == "06d9239bf73330e7c90d23e12307547412734d960f30b0c46835946aeee6a69e"
    receipt = ledger.root / "score-comparison.json"
    receipt.write_text(proof.model_dump_json())
    receipt.chmod(0o600)
    with monkeypatch.context() as patch:
        patch.setattr(comparison, "seeded_run", lambda *_: pytest.fail("dashboard read a seed"))
        assert combined(ledger, comparison.published(ledger, history, games, archive))[view.key] == result
    with pytest.raises(ValueError):
        comparison.published(ledger, history, games, ScoreArchive(studies=[], pools=[]))
    replay.seeded_summary.ante = 5
    with pytest.raises(ValueError):
        comparison.published(ledger, history, games, archive)
    replay.seeded_summary.ante = 8

    # No cherry-picking a second attempt, or substituting a different private binding.
    failed.seeded_summary.outcome = "GAME_LOSS"
    with pytest.raises(ValueError):
        card()
    failed.seeded_summary.outcome = "INFRASTRUCTURE_FAILURE"
    replay.model_run.reasoning_effort = "low"
    with pytest.raises(ValueError):
        card()
    replay.model_run.reasoning_effort = "high"
    (store / "private_runs" / episode / "manifest.json").write_text(json.dumps({"seed": SEEDS[1]}))
    with pytest.raises(ValueError):
        card()


def test_named_revision_fills_only_infrastructure_and_untouched_slots(tmp_path):
    ledger, view, games = per_game_launch(tmp_path / "data")
    ledger.root.mkdir(parents=True)
    root = tmp_path / "bindings"
    root.mkdir(mode=0o700)
    seeded.confirm_marker(root)
    settings = SimpleNamespace(seeded_root=root)
    archive = ScoreArchive(studies=[], pools=[])
    pair = LaunchPair(deck="RED", stake="GOLD")
    first = Harness(bytes=12, sha256="a" * 64, commit="b" * 40, native_fingerprint="c" * 64)
    second = first.model_copy(update={"commit": "d" * 40, "sha256": "e" * 64})
    games["game-4"].results_copy = "copied"
    games["game-4"].seeded_summary.actions = 4
    games["game-4"].seeded_summary.evidence = "native"
    games["ref-3"] = games["game-1"].model_copy(update={"game_id": "ref-3"})
    games["new-3"] = games["replay-4"].model_copy(update={"game_id": "new-3"})
    reference = view.model_copy(update={"order": ["game-1", "game-3", "ref-3"], "state": "complete",
                                      "history": view.history[:1], "variants": view.variants[:1]})
    revised = reference.model_copy(update={"order": ["game-2", "game-4", "gap"], "state": "stopped",
                                           "variants": view.variants[1:]})
    manual = reference.model_copy(update={"order": ["replay-4", "new-3"], "variants": []})
    history = [(p, False) for p in (reference, revised, manual)]
    for p, offset in [(reference, 0), (revised, 0), (manual, 1)]:
        for slot, name in enumerate(p.order):
            seeded.bind(root, name, slot, SEEDS[slot + offset], pair)
            if name != "gap":
                games[name].harness = second if p is manual else first
                record = seeded.seeded_run(root, name)
                record.start_sent = True
                seeded.save_run(root, record)
    selection = comparison.Selection(launches=[reference.key, revised.key],
                                      restarts={"game-4": "replay-4"})

    def publish():
        match = comparison.selected(ledger, settings, history, games, archive, selection)
        proof = comparison.Published.attest(match, games, None)
        receipt = ledger.root / "score-comparison.json"
        receipt.write_text(proof.model_dump_json())
        receipt.chmod(0o600)
        read = comparison.published(ledger, history, games, archive)
        result = combined(ledger, read)[reference.key]
        assert result == combined(ledger, match)[reference.key]
        assert all(secret not in json.dumps(result) for secret in [*SEEDS, *manual.order])
        return result

    with pytest.raises(ValueError):
        publish()
    selection.revisions[revised.key] = comparison.Revision(before=first.commit, after=second.commit)
    result = publish()
    assert (result["state"], result["finished"], result["paired"]) == ("stopped", 5, 2)
    assert result["rows"][1]["valid"] == 2
    selection.restarts["gap"] = "new-3"
    result = publish()
    assert (result["state"], result["finished"], result["paired"]) == ("complete", 6, 3)
    assert result["rows"][1]["harness_revisions"] == [
        {"revision": first.commit[:9], "games": 1}, {"revision": second.commit[:9], "games": 2}]
    assert result["positions"][2]["games"][1]["harness_revision"] == second.commit[:9]
    assert games["game-4"].seeded_summary.outcome == "INFRASTRUCTURE_FAILURE"
    assert "gap" not in games
    selection.restarts["game-2"] = "new-3"
    with pytest.raises(ValueError):
        publish()
    del selection.restarts["game-2"]
    games["new-3"].harness = second.model_copy(update={"native_fingerprint": "f" * 64})
    with pytest.raises(ValueError):
        publish()
    games["new-3"].harness = second
    gap = seeded.seeded_run(root, "gap")
    gap.start_sent = True
    seeded.save_run(root, gap)
    with pytest.raises(ValueError):
        publish()


def test_a_selection_must_be_an_owner_only_regular_file_before_it_is_read(tmp_path):
    from balatro_horizons.cloud.ledger import Ledger
    from balatro_horizons.cloud.scores import prepare_comparison

    ledger = Ledger(tmp_path / "data" / "cloud")
    ledger.root.mkdir(parents=True)
    private = tmp_path / "selection.json"
    private.write_text(comparison.Selection(launches=["missing-1"]).model_dump_json())
    private.chmod(0o600)
    shared = tmp_path / "shared.json"
    shared.write_bytes(private.read_bytes())
    shared.chmod(0o640)
    link = tmp_path / "link.json"
    link.symlink_to(private)
    root = tmp_path / "bindings"
    root.mkdir(mode=0o700)
    seeded.confirm_marker(root)
    settings = SimpleNamespace(seeded_root=root)
    for path in (shared, link, root):
        with pytest.raises(ValueError, match="SCORE_SELECTION_NOT_PRIVATE"):
            prepare_comparison(ledger, settings, path)
    # The owner-only file is read: it then fails only because it names no launch.
    with pytest.raises(KeyError):
        prepare_comparison(ledger, settings, private)

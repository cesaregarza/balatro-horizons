"""Synthetic, read-only comparison fixtures. No provider or game process."""

import json
from types import SimpleNamespace
from typing import get_args

import pytest
from seeded_support import SEEDS
from test_cloud_scores import per_game_launch

from balatro_horizons.cloud import comparison, seeded
from balatro_horizons.cloud.ledger import EpisodeSummary, Harness, LaunchPair, ModelRun
from balatro_horizons.cloud.scores import ScoreArchive, combined
from balatro_horizons.cloud.stores import stores_path


def restart_case(tmp_path, monkeypatch):
    """One stopped launch whose only game failed, a manual queue that replayed it, and an
    archived study as the second column, all bound to the same synthetic seed."""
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
    done = SimpleNamespace(state="torn_down", verified_at=view.history[0].at, settled_usd=0.1)
    return SimpleNamespace(ledger=ledger, view=view, games=games, root=root, settings=settings,
                           archive=archive, history=history, selection=selection, study=study,
                           episode=episode, store=store, failed=failed, replay=replay, old=old,
                           pair=pair, manual=manual, workers={"worker-1": done, "worker-2": done})


def test_comparison_matches_the_study_alias_and_a_manual_restart(tmp_path, monkeypatch):
    case = restart_case(tmp_path, monkeypatch)
    ledger, view, games, settings = case.ledger, case.view, case.games, case.settings
    archive, history, selection, study = case.archive, case.history, case.selection, case.study
    episode, store, failed, replay, old = case.episode, case.store, case.failed, case.replay, case.old

    def card():
        choice = comparison.selected(ledger, settings, history, games, case.workers, archive, selection)
        return combined(ledger, choice)[view.key]

    result = card()
    assert result["paired"] == 1 and result["finished"] == 2
    # The study game and the restart have no launch here, and the study game no harness.
    assert result["protocol"] == {"configuration": "same", "provider": "same",
                                  "tool_history": "not_recorded", "harness": "not_recorded",
                                  "scoring_policy": "same"}
    assert [(r["agent"], r["effort"], r["model_usd"]) for r in result["rows"]] == [
        ("sample", "medium", 0.2), ("sample", "high", 0.3)]
    assert old.model_run.agent == "player" and old.seeded_summary.evidence is None
    assert not (store / "index.sqlite3").exists()
    for secret in (SEEDS[0], study, episode, "player", failed.game_id, replay.game_id):
        assert secret not in json.dumps(result)

    choice = comparison.selected(ledger, settings, history, games, case.workers, archive, selection)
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
    # A restart must play the configuration its original played.
    replay.config = "configs/other.yaml"
    with pytest.raises(ValueError):
        card()
    replay.config = None
    (store / "private_runs" / episode / "manifest.json").write_text(json.dumps({"seed": SEEDS[1]}))
    with pytest.raises(ValueError):
        card()


def ended_with_no_result(game, *, pending=False):
    """The game ended when its worker could not be reset: nothing imported and, unless
    `pending`, nothing copied home that an import could still score."""
    game.result, game.seeded_summary, game.store_import = "worker_reset_failed", None, None
    game.results_copy = "copied" if pending else None


def chained(case, *, pending=False):
    """A second manual queue between the launch and the replay: its game ended with no
    result, and the replay replaced it."""
    middle = case.replay.model_copy(update={"game_id": "middle-4", "worker_id": "worker-2"})
    ended_with_no_result(middle, pending=pending)
    case.games[middle.game_id] = middle
    seeded.bind(case.root, middle.game_id, 0, SEEDS[0], case.pair)
    record = seeded.seeded_run(case.root, middle.game_id)
    record.start_sent = True
    seeded.save_run(case.root, record)
    earlier = case.manual.model_copy(update={"order": [middle.game_id], "workers": ["worker-2"]})
    case.history.append((earlier, False))
    case.selection.restarts = {case.failed.game_id: middle.game_id,
                               middle.game_id: case.replay.game_id}


def score(case):
    choice = comparison.selected(case.ledger, case.settings, case.history, case.games,
                                 case.workers, case.archive, case.selection)
    return combined(case.ledger, choice)[case.view.key]


def test_a_restart_replaces_an_attempt_that_ended_with_no_result(tmp_path, monkeypatch):
    case = restart_case(tmp_path, monkeypatch)
    ended_with_no_result(case.failed)
    result = score(case)
    assert result["paired"] == 1 and [r["model_usd"] for r in result["rows"]] == [0.2, 0.3]
    # A worker that isn't verified gone and settled could still bill, so nothing replaces it.
    case.workers["worker-1"] = SimpleNamespace(state="torn_down", verified_at=None, settled_usd=None)
    with pytest.raises(ValueError, match="SCORE_COMPARISON_MISMATCH"):
        score(case)


def test_restarts_follow_a_chain_through_an_attempt_with_no_result(tmp_path, monkeypatch):
    case = restart_case(tmp_path, monkeypatch)
    chained(case)
    result = score(case)
    assert result["paired"] == 1 and [r["model_usd"] for r in result["rows"]] == [0.2, 0.3]


def test_a_restart_never_replaces_an_attempt_whose_import_is_pending(tmp_path, monkeypatch):
    case = restart_case(tmp_path, monkeypatch)
    chained(case, pending=True)
    with pytest.raises(ValueError, match="SCORE_COMPARISON_MISMATCH"):
        score(case)


# The receipt digest that the published comparison's format gives this case. A receipt
# already on a dashboard must verify without being published again.
RECEIPT_DIGEST = "06d9239bf73330e7c90d23e12307547412734d960f30b0c46835946aeee6a69e"


def unlinked(case):
    """Another manual queue's attempt at the failed position ended with no result, and the
    selection maps the failure straight to the replay without naming it."""
    middle = case.replay.model_copy(update={"game_id": "middle-4", "worker_id": "worker-2"})
    ended_with_no_result(middle)
    case.games[middle.game_id] = middle
    seeded.bind(case.root, middle.game_id, 0, SEEDS[0], case.pair)
    record = seeded.seeded_run(case.root, middle.game_id)
    record.start_sent = True
    seeded.save_run(case.root, record)
    case.history.append((case.manual.model_copy(update={"order": [middle.game_id],
                                                       "workers": ["worker-2"]}), False))


@pytest.mark.parametrize("intermediate", [False, True])
def test_a_published_receipt_keeps_its_digest(tmp_path, monkeypatch, intermediate):
    case = restart_case(tmp_path, monkeypatch)
    if intermediate:
        unlinked(case)
    choice = comparison.selected(case.ledger, case.settings, case.history, case.games,
                                 case.workers, case.archive, case.selection)
    proof = comparison.Published.attest(choice, case.games, case.study)
    assert proof.digest == RECEIPT_DIGEST
    assert proof.columns[-1] == [case.replay.game_id]
    result = score(case)
    assert result["paired"] == 1 and [r["model_usd"] for r in result["rows"]] == [0.2, 0.3]


def test_a_redo_pool_is_never_a_comparison_source(tmp_path, monkeypatch):
    case = restart_case(tmp_path, monkeypatch)
    choice = comparison.selected(case.ledger, case.settings, case.history, case.games,
                                 case.workers, case.archive, case.selection)
    choice.sources[0].redo_of = case.old.game_id
    with pytest.raises(ValueError, match="SCORE_COMPARISON_REDO_SOURCE"):
        comparison.Published.attest(choice, case.games, case.study)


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
        match = comparison.selected(ledger, settings, history, games, {}, archive, selection)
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


SAME = dict.fromkeys(("configuration", "provider", "tool_history", "harness", "scoring_policy"),
                     "same")


def two_launches(tmp_path):
    """Two one-position launches of the same seed at different efforts, every term recorded
    and equal: a win at low effort, a loss at high."""
    ledger, view, games = per_game_launch(tmp_path / "data")
    ledger.root.mkdir(parents=True)
    root = tmp_path / "bindings"
    root.mkdir(mode=0o700)
    seeded.confirm_marker(root)
    harness = Harness(bytes=12, sha256="a" * 64, commit="b" * 40, native_fingerprint="c" * 64)
    for name in ("game-1", "game-2"):
        seeded.bind(root, name, 0, SEEDS[0], LaunchPair(deck="RED", stake="GOLD"))
        record = seeded.seeded_run(root, name)
        record.start_sent = True
        seeded.save_run(root, record)
        games[name].harness = harness
    low = view.model_copy(update={"order": ["game-1"], "state": "complete",
                                  "history": view.history[:1], "variants": view.variants[:1]})
    high = low.model_copy(update={"order": ["game-2"], "variants": view.variants[1:]})
    return SimpleNamespace(
        ledger=ledger, games=games, workers={}, settings=SimpleNamespace(seeded_root=root),
        history=[(low, False), (high, False)], archive=ScoreArchive(studies=[], pools=[]),
        selection=comparison.Selection(launches=["game-1", "game-2"]))


def matched(case):
    return comparison.selected(case.ledger, case.settings, case.history, case.games,
                               case.workers, case.archive, case.selection)


def dashboard_card(case, monkeypatch):
    """The combined card exactly as the dashboard serves it, from the published receipt."""
    from balatro_horizons.cloud import scores

    monkeypatch.setattr(scores, "snapshot",
                        lambda _: (case.archive, case.games, {}, case.history))
    cards = scores.benchmark_scores(case.ledger.root.parent)
    combined_cards = [card for card in cards if card.get("combined")]
    return combined_cards[0] if combined_cards else None


def write_receipt(case, proof):
    receipt = case.ledger.root / "score-comparison.json"
    receipt.write_text(proof.model_dump_json())
    receipt.chmod(0o600)


def test_columns_that_share_every_term_publish_and_the_card_says_so(tmp_path, monkeypatch):
    case = two_launches(tmp_path)
    proof = comparison.Published.attest(matched(case), case.games, None)
    write_receipt(case, proof)
    card = dashboard_card(case, monkeypatch)
    assert card["protocol"] == SAME
    del card["group"]
    assert card == combined(case.ledger, matched(case))["game-1"]


def different_policy(case):
    from balatro_horizons.cloud.run_facts import RunFacts, SoulCheck, write_facts
    from balatro_horizons.harness.soul import CHECK, POLICY

    case.games["game-2"].soul_check = POLICY
    write_facts(case.ledger.root, RunFacts(run_id="game-2", soul_check=SoulCheck(
        check=CHECK, policy=POLICY, observations=1)))


def different_tool_history(case):
    view, hidden = case.history[1]
    variant = view.variants[0].model_copy(update={"tool_history": "calls"})
    case.history[1] = (view.model_copy(update={"variants": [variant]}), hidden)


# The provider the fixture's games don't use, taken from the recorded field's choices.
OTHER_PROVIDER = next(name for name in get_args(ModelRun.model_fields["provider"].annotation)
                      if name != ModelRun.model_fields["provider"].default)

CHANGES = {
    "configuration": lambda case: setattr(case.games["game-2"], "config", "configs/other.yaml"),
    "provider": lambda case: setattr(case.games["game-2"].model_run, "provider", OTHER_PROVIDER),
    "tool_history": different_tool_history,
    "harness": lambda case: setattr(case.games["game-2"], "harness", case.games[
        "game-2"].harness.model_copy(update={"commit": "d" * 40})),
    "scoring_policy": different_policy,
}


@pytest.mark.parametrize("term", CHANGES)
def test_a_term_that_differs_is_refused_at_publish_and_labelled_on_an_old_receipt(
        tmp_path, monkeypatch, term):
    case = two_launches(tmp_path)
    CHANGES[term](case)
    match = matched(case)
    with pytest.raises(ValueError, match=f"SCORE_COMPARISON_PROTOCOL_DIFFERS.*{term}"):
        comparison.Published.attest(match, case.games, None)
    # A receipt published before the check still reads, and names the term that differs.
    old = comparison.Published(sources=["game-1", "game-2"], study=None, study_effort=None,
                               columns=[["game-1"], ["game-2"]])
    old.digest = old.fingerprint([view for view, _ in case.history], case.games)
    write_receipt(case, old)
    card = dashboard_card(case, monkeypatch)
    assert card["protocol"] == SAME | {term: "differs"}
    for secret in ("configs/other.yaml", OTHER_PROVIDER, "calls", "d" * 9, "no-soul"):
        assert secret not in json.dumps(card["protocol"])


def test_a_term_a_column_never_recorded_publishes_and_reads_not_recorded(tmp_path, monkeypatch):
    case = two_launches(tmp_path)
    case.games["game-2"].harness = None
    proof = comparison.Published.attest(matched(case), case.games, None)
    write_receipt(case, proof)
    assert dashboard_card(case, monkeypatch)["protocol"] == SAME | {"harness": "not_recorded"}


def test_a_selection_swapped_while_the_ledger_is_read_is_never_used(tmp_path, monkeypatch):
    from balatro_horizons.cloud import scores
    from balatro_horizons.cloud.ledger import Ledger

    ledger = Ledger(tmp_path / "data" / "cloud")
    ledger.root.mkdir(parents=True)
    root = tmp_path / "bindings"
    root.mkdir(mode=0o700)
    seeded.confirm_marker(root)
    path = tmp_path / "selection.json"
    path.write_text(comparison.Selection(launches=["checked-1"]).model_dump_json())
    path.chmod(0o600)
    swapped = tmp_path / "swapped.json"
    swapped.write_text(comparison.Selection(launches=["swapped-1"]).model_dump_json())
    swapped.chmod(0o640)
    snapshot = scores.snapshot

    def swapping(ledger):
        swapped.replace(path)
        return snapshot(ledger)

    monkeypatch.setattr(scores, "snapshot", swapping)
    # The bytes checked are the bytes parsed: the swapped, group-readable file is never read.
    with pytest.raises(KeyError, match="checked-1"):
        scores.prepare_comparison(ledger, SimpleNamespace(seeded_root=root), path)


@pytest.mark.parametrize("kind", ["symlink", "pipe"])
def test_a_link_or_a_pipe_is_refused_as_a_selection_or_a_receipt(tmp_path, kind):
    import os

    from balatro_horizons.cloud.ledger import Ledger
    from balatro_horizons.cloud.scores import prepare_comparison

    ledger = Ledger(tmp_path / "data" / "cloud")
    ledger.root.mkdir(parents=True)
    target = tmp_path / "private.json"
    target.write_text(comparison.Selection(launches=["any-1"]).model_dump_json())
    target.chmod(0o600)

    def made(path):
        if kind == "symlink":
            path.symlink_to(target)
        else:
            os.mkfifo(path, 0o600)
        return path

    with pytest.raises(ValueError, match="SCORE_SELECTION_NOT_PRIVATE"):
        prepare_comparison(ledger, SimpleNamespace(), made(tmp_path / "selection.json"))
    made(ledger.root / "score-comparison.json")
    with pytest.raises(ValueError, match="SCORE_COMPARISON_MISMATCH"):
        comparison.published(ledger, [], {}, None)

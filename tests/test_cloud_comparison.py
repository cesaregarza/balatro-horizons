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
    assert [(line["revision"], line["games"]) for line in result["rows"][1]["harness_revisions"]] == [
        (first.commit[:9], 1), (second.commit[:9], 2)]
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


def cross_model_panel(tmp_path, monkeypatch):
    from datetime import timedelta

    case = two_launches(tmp_path)
    root = case.settings.seeded_root
    write_receipt(case, comparison.Published.attest(matched(case), case.games, None))
    first = case.history[0][0]
    start = first.history[0]
    other = first.model_copy(update={
        "order": ["other-model"], "variants": [first.variants[0].model_copy(update={"model": "other"})],
        "history": [start.model_copy(update={"at": start.at + timedelta(days=1)})]})
    game = case.games["game-1"].model_copy(deep=True, update={"game_id": other.key})
    game.model_run.model = "other"
    case.games[other.key] = game
    case.history.append((other, False))
    seeded.bind(root, other.key, 0, SEEDS[0], LaunchPair(deck="RED", stake="GOLD"))
    assert dashboard_card(case, monkeypatch)
    return case, other


def test_group_receipt_checks_the_displayed_replacement(tmp_path, monkeypatch):
    from balatro_horizons.cloud import scores

    case, other = cross_model_panel(tmp_path, monkeypatch)
    assert scores.publish_score_groups(case.ledger, case.settings) == 1
    root = case.settings.seeded_root
    seeded.bind(root, "redo", 0, SEEDS[1], LaunchPair(deck="RED", stake="GOLD"))
    monkeypatch.setattr(scores, "displayed", lambda v, g, w: ["redo"] if v is other else v.order)
    for _ in range(2):
        # A new attempt is outside the old proof. A mismatched one stays outside
        # even after the next refresh.
        cards = scores.benchmark_scores(case.ledger.root.parent)
        assert [card["group"]["verified"] for card in cards] == [True, False]
        scores.publish_score_groups(case.ledger, case.settings)


def test_owner_can_match_a_published_panel_to_other_models_without_sharing_seeds(
        tmp_path, monkeypatch):
    from balatro_horizons.cloud import scores

    case, other = cross_model_panel(tmp_path, monkeypatch)
    root = case.settings.seeded_root

    def cards():
        return scores.benchmark_scores(case.ledger.root.parent)

    def separate():
        a, b = cards()
        assert a["group"]["label"] != b["group"]["label"]
        assert a["group"]["verified"] and not b["group"]["verified"]

    separate()
    assert scores.publish_score_groups(case.ledger, case.settings) == 1
    a, b = cards()
    assert a["group"] == b["group"] and a["group"]["verified"]
    assert [r["model"] for card in (a, b) for r in card["rows"]] == ["example", "example", "other"]
    assert a["finished"] == 2 and b["finished"] == 1
    path = case.ledger.root / "score-groups.json"
    for sensitive in (SEEDS[0], scores.panel_key(case.settings, case.ledger.root, other), other.key):
        assert sensitive not in path.read_text() and sensitive not in json.dumps(cards())
    other.stake = "BLUE"
    separate()
    other.stake = "GOLD"
    other.state = "running"
    separate()
    other.state = "complete"
    path.chmod(0o644)
    separate()
    path.chmod(0o600)
    path.write_text("damaged")
    separate()
    # Re-publication must read bindings again, even if this process cached a prior match.
    binding = seeded.seeded_run(root, other.key)
    binding.configuration = LaunchPair(deck="BLUE", stake="GOLD")
    seeded.save_run(root, binding)
    assert scores.publish_score_groups(case.ledger, case.settings) == 1
    separate()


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


def test_history_keeps_recorded_differences_and_strict_publication_stays_strict(
        tmp_path, monkeypatch):
    from balatro_horizons.cloud import scores

    case = two_launches(tmp_path)
    CHANGES["configuration"](case)
    CHANGES["harness"](case)
    selection = tmp_path / "history.json"
    selection.write_text(case.selection.model_dump_json())
    selection.chmod(0o600)
    monkeypatch.setattr(scores, "snapshot", lambda _: (case.archive, case.games, {}, case.history))
    with pytest.raises(ValueError, match="PROTOCOL_DIFFERS"):
        scores.publish_comparison(case.ledger, case.settings, selection)
    scores.publish_comparison(case.ledger, case.settings, selection, historical=True)
    saved = receipt_bytes(case)
    card = dashboard_card(case, monkeypatch)
    assert card["paired"] == 1 and card["finished"] == 2
    assert card["protocol"] == SAME | {"harness": "differs", "configuration": "differs"}
    case.history[1][0].state = "running"
    with pytest.raises(ValueError, match="MISMATCH"):
        scores.publish_comparison(case.ledger, case.settings, selection, historical=True)
    assert receipt_bytes(case) == saved
    assert dashboard_card(case, monkeypatch) is None


@pytest.mark.parametrize("term", ["provider", "tool_history", "scoring_policy"])
def test_history_rejects_other_protocol_changes(tmp_path, term):
    case = two_launches(tmp_path)
    CHANGES[term](case)
    with pytest.raises(ValueError, match=f"PROTOCOL_DIFFERS.*{term}"):
        comparison.Published.attest(matched(case), case.games, None, historical=True)


@pytest.mark.parametrize("missing", ["fingerprint", "harness", "game"])
def test_history_requires_complete_native_match(tmp_path, missing):
    case = two_launches(tmp_path)
    match = matched(case)
    if missing == "game":
        match.columns[1][0] = None
    elif missing == "harness":
        case.games["game-2"].harness = None
    else:
        case.games["game-2"].harness = case.games["game-2"].harness.model_copy(
            update={"native_fingerprint": "f" * 64})
    with pytest.raises(ValueError, match="SCORE_HISTORY_REQUIRES_COMPLETE_NATIVE_MATCH"):
        comparison.Published.attest(match, case.games, None, historical=True)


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


BEFORE, AFTER, LATER = "b" * 40, "d" * 40, "9" * 40


def revised_launch(tmp_path, *, later=True):
    """A complete low-effort launch and a stopped high-effort one over six positions. The
    stopped launch scored one game on its own commit, `BEFORE`, lost two to infrastructure
    and never started three. Manual fills take its gaps: two from `AFTER`, and with `later`
    three more from `LATER`. So the commits hold 1, 2 and 3 scored games, each game with its
    own measured spend; without `later` the last three positions stay open."""
    ledger, view, games = per_game_launch(tmp_path / "data")
    ledger.root.mkdir(parents=True)
    root = tmp_path / "bindings"
    root.mkdir(mode=0o700)
    seeded.confirm_marker(root)
    first = Harness(bytes=12, sha256="a" * 64, commit=BEFORE, native_fingerprint="c" * 64)
    games["game-4"].results_copy = "copied"
    pair = LaunchPair(deck="RED", stake="GOLD")
    made = {}

    def game(name, template, slot, commit=BEFORE, measured=None, started=True):
        record = games[template].model_copy(deep=True, update={
            "game_id": name, "harness": first.model_copy(update={"commit": commit})})
        if measured is not None:
            record.model_spend.measured_usd = measured
        made[name] = record
        seeded.bind(root, name, slot, SEEDS[slot], pair)
        if started:
            run = seeded.seeded_run(root, name)
            run.start_sent = True
            seeded.save_run(root, run)
        return name

    references = [game(f"ref-{n + 1}", "game-1", n) for n in range(6)]
    revised_order = [game("rev-1", "replay-4", 0, measured=0.1),
                     game("rev-2", "game-4", 1), game("rev-3", "game-4", 2)]
    for n in range(3, 6):
        seeded.bind(root, f"rev-{n + 1}", n, SEEDS[n], pair)
        revised_order.append(f"rev-{n + 1}")
    fills = {"rev-2": game("fill-2", "replay-4", 1, AFTER, 0.2),
             "rev-3": game("fill-3", "replay-4", 2, AFTER, 0.3)}
    made["fill-2"].model_spend.exposure_usd = 0.05
    if later:
        fills |= {f"rev-{n + 1}": game(f"fill-{n + 1}", "replay-4", n, LATER, (n + 1) / 10)
                  for n in range(3, 6)}
    reference = view.model_copy(update={"order": references, "state": "complete",
                                        "history": view.history[:1], "variants": view.variants[:1]})
    revised = reference.model_copy(update={"order": revised_order, "state": "stopped",
                                           "variants": view.variants[1:]})
    manual = reference.model_copy(update={"order": list(fills.values()), "variants": []})
    revision = comparison.Revision(before=BEFORE, after=AFTER, **({"later": [LATER]} if later else {}))
    return SimpleNamespace(
        ledger=ledger, games=made, workers={}, settings=SimpleNamespace(seeded_root=root),
        history=[(p, False) for p in (reference, revised, manual)],
        archive=ScoreArchive(studies=[], pools=[]), reference=reference, revised=revised,
        selection=comparison.Selection(launches=[reference.key, revised.key], restarts=fills,
                                       revisions={revised.key: revision}))


def receipt_bytes(case):
    return (case.ledger.root / "score-comparison.json").read_bytes()


# A one-revision receipt as the deployed writer writes it, before a revision could name
# later commits: written by that code from `revised_launch(later=False)`.
ONE_REVISION_DIGEST = "fb8b27ff8990dbce2408c62233d32b9d48799ea749ad182452f18c4ed8ff8535"
ONE_REVISION_RECEIPT = (
    '{"sources":["ref-1","rev-1"],"columns":[["ref-1","ref-2","ref-3","ref-4","ref-5","ref-6"],'
    '["rev-1","fill-2","fill-3",null,null,null]],"revisions":{"rev-1":{"before":"' + BEFORE
    + '","after":"' + AFTER + '"}},"study":null,"study_effort":null,"digest":"'
    + ONE_REVISION_DIGEST + '"}')


def test_a_one_revision_receipt_from_before_later_commits_reads_and_verifies_unchanged(
        tmp_path, monkeypatch):
    case = revised_launch(tmp_path, later=False)
    proof = comparison.Published.attest(matched(case), case.games, None)
    assert (proof.model_dump_json(), proof.digest) == (ONE_REVISION_RECEIPT, ONE_REVISION_DIGEST)
    # The receipt file the controller writes carries no new key, and the old bytes read back
    # as themselves.
    assert "later" not in json.dumps(proof.model_dump())
    read = comparison.Published.model_validate_json(ONE_REVISION_RECEIPT)
    assert read.model_dump_json() == ONE_REVISION_RECEIPT
    (case.ledger.root / "score-comparison.json").write_text(ONE_REVISION_RECEIPT)
    (case.ledger.root / "score-comparison.json").chmod(0o600)
    card = dashboard_card(case, monkeypatch)
    assert card["rows"][1]["valid"] == 3 and [line["games"] for line in
                                              card["rows"][1]["harness_revisions"]] == [1, 2]


def test_a_revision_s_later_commits_fill_the_remaining_gaps_and_count_apart(
        tmp_path, monkeypatch):
    case = revised_launch(tmp_path)
    proof = comparison.Published.attest(matched(case), case.games, None)
    write_receipt(case, proof)
    # The receipt keeps every commit whole; only the card abbreviates them.
    assert json.loads(receipt_bytes(case))["revisions"] == {
        case.revised.key: {"before": BEFORE, "after": AFTER, "later": [LATER]}}
    card = dashboard_card(case, monkeypatch)
    row = card["rows"][1]
    assert (card["state"], card["paired"], row["valid"]) == ("complete", 6, 6)
    assert row["harness_revisions"] == [
        {"revision": BEFORE[:9], "games": 1, "model_usd": 0.1, "held_usd": 0.0},
        {"revision": AFTER[:9], "games": 2, "model_usd": 0.5, "held_usd": 0.05},
        {"revision": LATER[:9], "games": 3, "model_usd": 1.5, "held_usd": 0.0}]
    # Each commit's line is the measured spend of its own scored games, and the lines add
    # up to the column's pooled totals.
    assert round(sum(line["model_usd"] for line in row["harness_revisions"]), 6) == row["model_usd"]
    assert sum(line["held_usd"] for line in row["harness_revisions"]) == row["held_usd"]
    assert [p["games"][1]["harness_revision"] for p in card["positions"]] == [
        BEFORE[:9], AFTER[:9], AFTER[:9], LATER[:9], LATER[:9], LATER[:9]]
    # The pooled headline is a measure across the named revisions, which the harness term
    # reads as the launch's own, not as one identical protocol: the revision lines say so.
    assert card["protocol"]["harness"] == "same" and len(row["harness_revisions"]) == 3


def test_a_commit_whose_scored_games_lack_a_spend_record_shows_its_spend_as_unknown(
        tmp_path, monkeypatch):
    case = revised_launch(tmp_path)
    case.games["fill-5"].model_spend = None
    write_receipt(case, comparison.Published.attest(matched(case), case.games, None))
    lines = dashboard_card(case, monkeypatch)["rows"][1]["harness_revisions"]
    # Never zero and never the whole run's bill: the commit's spend isn't known.
    assert [(line["games"], line["model_usd"]) for line in lines] == [(1, 0.1), (2, 0.5),
                                                                       (3, None)]


def undeclared(case):
    case.selection.revisions[case.revised.key].later = []


def repeated(case):
    case.selection.revisions[case.revised.key].later = [LATER, LATER]


def names_before(case):
    case.selection.revisions[case.revised.key].later = [LATER, BEFORE]


def names_after(case):
    case.selection.revisions[case.revised.key].later = [AFTER, LATER]


def fills_a_scored_position(case):
    case.selection.restarts["rev-1"] = case.selection.restarts.pop("rev-6")


def another_fingerprint(case):
    case.games["fill-4"].harness.native_fingerprint = "f" * 64


def failed_fill(case, name):
    failure = case.games["rev-2"]
    case.games[name] = failure.model_copy(deep=True, update={
        "game_id": name, "harness": case.games[name].harness})


def failed_after_fill(case):
    failed_fill(case, "fill-2")


def failed_later_fill(case):
    failed_fill(case, "fill-5")


@pytest.mark.parametrize(("change", "code"), [
    (undeclared, "SCORE_COMPARISON_MISMATCH"),
    (repeated, "SCORE_REVISION_COMMIT_REPEATED"),
    (names_before, "SCORE_REVISION_COMMIT_REPEATED"),
    (names_after, "SCORE_REVISION_COMMIT_REPEATED"),
    (fills_a_scored_position, "SCORE_COMPARISON_MISMATCH"),
    (another_fingerprint, "SCORE_COMPARISON_MISMATCH"),
    (failed_after_fill, "SCORE_COMPARISON_FILL_FAILED"),
    (failed_later_fill, "SCORE_COMPARISON_FILL_FAILED"),
])
def test_a_refused_publication_leaves_the_published_receipt_as_it_was(
        tmp_path, monkeypatch, change, code):
    from balatro_horizons.cloud import scores

    case = revised_launch(tmp_path)
    write_receipt(case, comparison.Published.attest(matched(case), case.games, None))
    published = receipt_bytes(case)
    change(case)
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps(case.selection.model_dump()))
    selection.chmod(0o600)
    monkeypatch.setattr(scores, "snapshot", lambda _: (case.archive, case.games, {}, case.history))
    with pytest.raises(ValueError, match=code):
        scores.publish_comparison(case.ledger, case.settings, selection)
    assert receipt_bytes(case) == published


def test_a_card_never_counts_a_game_on_a_commit_its_revision_does_not_declare(tmp_path):
    case = revised_launch(tmp_path)
    match = matched(case)
    case.games["fill-6"].harness.commit = "7" * 40
    with pytest.raises(ValueError, match="SCORE_COMPARISON_UNDECLARED_COMMIT"):
        combined(case.ledger, match)


def test_a_fill_that_is_itself_a_failed_attempt_is_refused_even_from_after(tmp_path):
    case = revised_launch(tmp_path, later=False)
    failed_after_fill(case)
    with pytest.raises(ValueError, match="SCORE_COMPARISON_FILL_FAILED"):
        matched(case)


def test_a_declared_commit_with_no_scored_games_shows_none_and_measured_nothing(
        tmp_path, monkeypatch):
    case = revised_launch(tmp_path, later=False)
    case.selection.revisions[case.revised.key].later = [LATER]
    write_receipt(case, comparison.Published.attest(matched(case), case.games, None))
    lines = dashboard_card(case, monkeypatch)["rows"][1]["harness_revisions"]
    assert [(line["games"], line["model_usd"]) for line in lines] == [(1, 0.1), (2, 0.5), (0, 0)]

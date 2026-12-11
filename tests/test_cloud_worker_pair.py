"""A play job's deck and stake on the worker's fake machine.

The worker takes a pair only on a play job, with both names, each a catalog name. Its
episode stage checks the pair against the harness's own catalog, builds `bh run`'s
arguments, and starts `bh run` only once they carry exactly the job's pair, or none for a
job without one. `bh run`'s own exit for a config that lost the pair ends the job under the
same name, configuration_not_applied: either way, nothing was played on the wrong pair.
"""

import re

import pytest
from test_cloud_worker_check import push_seed
from worker_support import CATALOG, Clock, FakeMachine, job_arguments, layout_in, run

from balatro_horizons.cloud.worker import episode, worker

PAIR = ("--deck", "PLASMA", "--stake", "GOLD")


@pytest.fixture
def layout(tmp_path):
    return layout_in(tmp_path)


@pytest.fixture
def machine(layout):
    return FakeMachine(layout, Clock())


def patched_episode(monkeypatch, name, value):
    """Set `name` on the episode module the worker runs. The worker loads its job's file by
    path, so it is handed this imported module, with the change, in its place."""
    monkeypatch.setattr(episode.KindStages if hasattr(episode.KindStages, name) else episode,
                        name, value, raising=False)
    load = worker.load_beside
    monkeypatch.setattr(worker, "load_beside",
                        lambda kind: episode if kind == "episode" else load(kind))


def parsed(arguments):
    try:
        return worker.parse_job(arguments)
    except worker.StageFailed as refused:
        raise AssertionError(f"the worker refuses the job: {refused}") from None


def ran(machine, layout, **options):
    """worker.run via the support's run; a worker that refuses the job fails the assertion."""
    try:
        return run(machine, layout, **options)
    except worker.StageFailed as failed:
        raise AssertionError(f"the worker refuses the job: {failed}") from None


def refused(arguments):
    try:
        worker.parse_job(arguments)
    except worker.StageFailed as failed:
        return str(failed)
    return None


def test_a_play_job_takes_both_names():
    job = parsed(job_arguments(episode=PAIR))
    assert (job.deck, job.stake) == ("PLASMA", "GOLD")


@pytest.mark.parametrize(("kind", "flags"), [
    ("play", ("--deck", "PLASMA")),
    ("play", ("--stake", "GOLD")),
    ("play", ("--deck", "plasma", "--stake", "GOLD")),
    ("play", ("--deck", "PLASMA", "--stake", "GOLD; rm")),
    ("check", PAIR),
    ("certify", PAIR),
], ids=["deck-alone", "stake-alone", "lower-case", "not-a-name", "check", "certify"])
def test_anything_else_is_bad_arguments(kind, flags):
    assert refused(job_arguments(kind=kind, episode=flags)) == "bad arguments"


def test_a_name_outside_the_catalog_fails_before_any_bh_run(machine, layout):
    code, status, _ = run(machine, layout, episode=("--deck", "PURPLE", "--stake", "GOLD"))
    assert (code, status["stage"], status["reason"]) == (1, "episode", "bad arguments")
    assert machine.watched == []


def test_an_unreadable_catalog_fails_closed_before_any_bh_run(machine, layout, monkeypatch):
    patched_episode(monkeypatch, "CATALOG", CATALOG + ".missing")
    code, status, _ = run(machine, layout, episode=PAIR)
    assert (status["stage"], status["reason"]) == ("episode", "catalog unreadable")
    assert machine.watched == []


@pytest.mark.parametrize("seeded", [False, True], ids=["ordinary", "seeded"])
def test_the_job_s_pair_is_passed_to_bh_run(machine, layout, seeded):
    if seeded:
        push_seed(layout)
        machine.episode_exit = 0
    code, status, _ = run(machine, layout, episode=(*PAIR, *(("--seeded",) if seeded else ())))
    if not seeded:
        assert code == 0
    (argv, _, _) = machine.watched[0]
    assert argv[argv.index("--deck"):argv.index("--deck") + 4] == list(PAIR)


def test_a_job_without_a_pair_passes_none_and_runs_its_defaults(machine, layout):
    code, status, _ = run(machine, layout)
    assert code == 0 and status["state"] == "finished"
    (argv, _, _) = machine.watched[0]
    assert not {"--deck", "--stake"} & set(argv)


@pytest.mark.parametrize("stripped", [("--deck", "--stake"), ("--stake",), ("--deck",)],
                         ids=["both", "stake", "deck"])
def test_a_pair_dropped_from_the_arguments_starts_no_bh_run(machine, layout, monkeypatch,
                                                           stripped):
    """The accepted job keeps Plasma/Gold, and the flags are stripped from
    the child's arguments immediately before dispatch. No child starts, so nothing acts."""
    build = getattr(episode.KindStages, "arguments", None)
    if build is None:
        raise AssertionError("the episode stage builds no arguments of its own")

    def stripping(self):
        arguments, env = build(self)
        for flag in stripped:
            index = arguments.index(flag)
            del arguments[index:index + 2]
        return arguments, env

    patched_episode(monkeypatch, "arguments", stripping)
    code, status, runner = run(machine, layout, episode=PAIR)
    assert (runner.job.deck, runner.job.stake) == ("PLASMA", "GOLD")
    assert (code, status["stage"], status["reason"]) == (
        1, "episode", "configuration_not_applied")
    assert machine.watched == []


def test_a_pair_added_to_a_job_without_one_starts_no_bh_run(machine, layout, monkeypatch):
    build = getattr(episode.KindStages, "arguments", None)
    if build is None:
        raise AssertionError("the episode stage builds no arguments of its own")
    patched_episode(monkeypatch, "arguments",
                    lambda self: (build(self)[0] + list(PAIR), build(self)[1]))
    code, status, _ = run(machine, layout)
    assert status["reason"] == "configuration_not_applied" and machine.watched == []


@pytest.mark.parametrize(("pair", "reason"), [(PAIR, "configuration_not_applied"),
                                              ((), "bh run exit 82")],
                         ids=["with-a-pair", "without"])
def test_bh_run_s_exit_82_names_the_pair_only_on_a_job_with_one(machine, layout, pair,
                                                                reason):
    machine.episode_exit = 82
    code, status, _ = run(machine, layout, episode=pair)
    assert (code, status["reason"]) == (1, reason)


def test_a_seeded_job_stopped_on_its_pair_keeps_the_closed_reason(machine, layout):
    push_seed(layout)
    machine.episode_exit = 82
    code, status, _ = run(machine, layout, episode=(*PAIR, "--seeded"))
    assert status["reason"] == "configuration_not_applied"
    assert "boundary" not in status


POLICY = "no-soul-v1"
RUN_ID = "study-run-1"
STUDY = ("--seeded", "--soul-check", POLICY, "--run-id", RUN_ID)
SOUL_FLAGS = ["--soul-check", POLICY, "--soul-run-id", RUN_ID]


def flag_value(argv, name):
    return argv[argv.index(name) + 1]


def test_a_seeded_play_job_takes_its_policy_and_run_id_together():
    job = parsed(job_arguments(episode=STUDY))
    assert (getattr(job, "soul_check", "absent"), getattr(job, "run_id", "absent")) == (POLICY, RUN_ID)


def test_a_job_without_the_policy_carries_neither_it_nor_a_run_id():
    job = parsed(job_arguments(episode=("--seeded",)))
    assert (getattr(job, "soul_check", "absent"), getattr(job, "run_id", "absent")) == (None, None)


@pytest.mark.parametrize(("kind", "flags"), [
    ("play", ("--seeded", "--soul-check", POLICY)),
    ("play", ("--seeded", "--run-id", RUN_ID)),
    ("play", ("--soul-check", POLICY, "--run-id", RUN_ID)),
    ("play", ("--seeded", "--soul-check", "no-soul-v2", "--run-id", RUN_ID)),
    ("play", ("--seeded", "--soul-check", POLICY, "--run-id", "Bad_ID")),
    ("play", ("--seeded", "--soul-check", POLICY, "--run-id", "-x")),
    ("play", ("--seeded", "--soul-check", POLICY, "--run-id", "a" * 64)),
    ("check", ("--seeded", "--soul-check", POLICY, "--run-id", RUN_ID)),
    ("certify", ("--soul-check", POLICY, "--run-id", RUN_ID)),
], ids=["policy-alone", "run-id-alone", "unseeded", "unknown-policy", "upper-case-run-id",
        "leading-dash", "run-id-too-long", "check", "certify"])
def test_a_policy_anywhere_but_a_whole_seeded_play_pair_is_bad_arguments(kind, flags):
    assert refused(job_arguments(kind=kind, episode=flags)) == "bad arguments"


def test_a_run_id_of_the_ledgers_longest_length_is_taken():
    job = parsed(job_arguments(episode=("--seeded", "--soul-check", POLICY,
                                        "--run-id", "a" * 63)))
    assert job.run_id == "a" * 63


def test_a_seeded_job_with_the_policy_passes_both_flags_to_bh_run(machine, layout):
    push_seed(layout)
    ran(machine, layout, episode=STUDY)
    (argv, _, _) = machine.watched[0]
    assert flag_value(argv, "--soul-check") == POLICY
    assert flag_value(argv, "--soul-run-id") == RUN_ID


def test_a_seeded_job_without_the_policy_passes_neither_flag(machine, layout):
    push_seed(layout)
    ran(machine, layout, episode=("--seeded",))
    (argv, _, _) = machine.watched[0]
    assert not {"--soul-check", "--soul-run-id"} & set(argv)


def stripping_soul_flags(build):
    def stripped(self):
        arguments, env = build(self)
        for flag in ("--soul-check", "--soul-run-id"):
            index = arguments.index(flag)
            del arguments[index:index + 2]
        return arguments, env
    return stripped


def another_run_id(build):
    def changed(self):
        arguments, env = build(self)
        arguments[arguments.index("--soul-run-id") + 1] = "other-run"
        return arguments, env
    return changed


def study_flags_added(build):
    def added(self):
        arguments, env = build(self)
        return arguments + SOUL_FLAGS, env
    return added


@pytest.mark.parametrize(("seeded_job", "alter"), [
    (STUDY, stripping_soul_flags),
    (STUDY, another_run_id),
    (("--seeded",), study_flags_added),
], ids=["flags-dropped", "another-run-id", "flags-added-to-an-unchecked-job"])
def test_arguments_that_stray_from_the_jobs_policy_start_no_bh_run(
        machine, layout, monkeypatch, seeded_job, alter):
    push_seed(layout)
    patched_episode(monkeypatch, "arguments", alter(episode.KindStages.arguments))
    code, status, _ = ran(machine, layout, episode=seeded_job)
    assert (code, status["stage"], status["reason"]) == (
        1, "episode", "configuration_not_applied")
    assert machine.watched == []


def test_the_workers_policies_and_run_id_shape_are_the_harnesss_and_the_ledgers():
    from balatro_horizons.cloud.ledger import RUN_ID_PATTERN
    from balatro_horizons.harness.soul import POLICY as HARNESS_POLICY

    assert getattr(worker, "SOUL_POLICIES", None) == (HARNESS_POLICY,)
    assert worker.RUN_ID.pattern == RUN_ID_PATTERN.removeprefix("^").removesuffix("$")
    for sample in ("a", "0-9", "study-run-1", "a" * 63, "a" * 64, "", "-x", "Bad_ID", "a_b"):
        assert bool(worker.RUN_ID.fullmatch(sample)) == bool(
            re.fullmatch(RUN_ID_PATTERN, sample))

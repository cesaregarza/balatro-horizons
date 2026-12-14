"""Importing a play run's episode into a store of its own, offline. The archives are built
here, most from an episode the store's own code wrote, and one from a real offline episode
the worker's pack packed. Nothing connects.
"""

import gzip
import hashlib
import io
import json
import os
import stat
import tarfile
from types import SimpleNamespace

import pytest
from cloud_support import (
    EPISODE_ID,
    Cloud,
    FakeClock,
    described,
    episode_members,
    packed,
    snapshot,
    worker_status,
)
from worker_support import job

from balatro_horizons.cli import main
from balatro_horizons.cloud import stores
from balatro_horizons.cloud.ledger import EpisodeSummary
from balatro_horizons.cloud.worker import episode, harness_setup, worker
from balatro_horizons.config import ROOT
from balatro_horizons.storage.journal import Store, digest

OTHER = "f0" * 16
EVENTS = f"public_runs/{EPISODE_ID}/events.jsonl"
SUMMARY = f"public_runs/{EPISODE_ID}/summary.json"
PUBLIC_MANIFEST = f"public_runs/{EPISODE_ID}/manifest.json"
PRIVATE_MANIFEST = f"private_runs/{EPISODE_ID}/manifest.json"
WON = EpisodeSummary(episode_id=EPISODE_ID, outcome="WIN", reason="VERIFIED_ENGINE_TERMINAL")
# One episode, as the store's own code wrote it and the worker packs it.
MEMBERS = episode_members()
ARCHIVE = packed(MEMBERS)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def imported(tmp_path, archive=ARCHIVE, run_id="r1", descriptor=None, clock=None, kept=None):
    """Import `archive`, copied under `tmp_path`, as the run's store, checked against the
    `descriptor` its record keeps, by default its own size and SHA256, and with the summary
    a run `kept` if a test gives one; what the import returns."""
    path = tmp_path / "copied.tar.gz"
    path.write_bytes(archive)
    return stores.import_store(path, tmp_path / "ledger", run_id,
                               descriptor or SimpleNamespace(**described(archive)),
                               clock or FakeClock(), kept)


def stores_in(tmp_path):
    return sorted(os.listdir(tmp_path / "ledger" / "stores"))


def store_of(tmp_path, run_id="r1"):
    return tmp_path / "ledger" / "stores" / run_id


def without_index(found):
    return {name: kept for name, kept in found.items() if not name.startswith("index.sqlite3")}


def test_an_episode_imports_into_its_runs_store_owner_only_and_lists_with_its_summary(tmp_path):
    assert imported(tmp_path) == ("imported", WON)
    store = store_of(tmp_path)
    assert stores_in(tmp_path) == ["r1"]
    files = {name for name, (kind, _) in without_index(snapshot(store)).items() if kind == "file"}
    assert files == {*MEMBERS, stores.MARKER}
    for name, data in MEMBERS.items():
        assert (store / name).read_bytes() == data and mode(store / name) == 0o600
    assert json.loads((store / stores.MARKER).read_bytes()) == {
        "run_id": "r1", "episode_id": EPISODE_ID, "archive_sha256": sha256(ARCHIVE)}
    assert mode(store / stores.MARKER) == 0o600
    assert {mode(path) for path in [store, *store.rglob("*")] if path.is_dir()} == {0o700}
    # The copied archive stays where it is.
    assert (tmp_path / "copied.tar.gz").read_bytes() == ARCHIVE
    (listed,) = Store(store).list_episodes()
    assert listed["episode_id"] == EPISODE_ID
    assert listed["summary"] == json.loads(MEMBERS[SUMMARY])


@pytest.mark.parametrize(("outcome", "reason", "kept"), [
    ("GAME_LOSS", "VERIFIED_ENGINE_TERMINAL", ("GAME_LOSS", "VERIFIED_ENGINE_TERMINAL")),
    ("BUDGET_EXHAUSTED", "STEP_BUDGET", ("BUDGET_EXHAUSTED", "STEP_BUDGET")),
    ("lost, somehow", "not a code", (None, None)),
], ids=["loss", "budget", "not-codes"])
def test_the_summary_keeps_the_terminal_events_outcome_and_reason_only_as_codes(tmp_path,
                                                                                outcome,
                                                                                reason, kept):
    archive = packed(episode_members(outcome, reason))
    assert imported(tmp_path, archive) == ("imported", EpisodeSummary(
        episode_id=EPISODE_ID, outcome=kept[0], reason=kept[1]))


def test_an_episode_that_never_ended_imports_with_no_outcome_and_nothing_recovered(tmp_path):
    members = episode_members(finished=False)
    assert imported(tmp_path, packed(members)) == ("imported",
                                                   EpisodeSummary(episode_id=EPISODE_ID))
    store = store_of(tmp_path)
    # Nothing is appended to the journal and nothing is written beside it.
    assert {name: (store / name).read_bytes() for name in members} == members
    assert sorted(os.listdir(store / "public_runs" / EPISODE_ID)) == [
        "events.jsonl", "manifest.json"]
    assert sorted(os.listdir(store / "private_runs" / EPISODE_ID)) == ["manifest.json"]


def regular(name, data=b"{}\n"):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def special(name, kind, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    return info, None


def good(*extra, leaving=()):
    """The episode's members, less those named in `leaving`, then `extra`."""
    return [*(regular(name, data) for name, data in MEMBERS.items() if name not in leaving),
            *extra]


def archive_of(members):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for info, data in members:
            archive.addfile(info, None if data is None else io.BytesIO(data))
    return stream.getvalue()


LINKED = f"public_runs/{EPISODE_ID}/linked.json"
REFUSALS = {
    # Each link names a member of the archive, whose bytes tarfile would read through it.
    "symlink": (archive_of(good(special(LINKED, tarfile.SYMTYPE, "manifest.json"))),
                "not_a_regular_file"),
    "hard-link": (archive_of(good(special(LINKED, tarfile.LNKTYPE, PUBLIC_MANIFEST))),
                  "not_a_regular_file"),
    "folder": (archive_of(good(special(f"public_runs/{EPISODE_ID}/sub", tarfile.DIRTYPE))),
               "not_a_regular_file"),
    "absolute": (archive_of(good(regular(f"/public_runs/{EPISODE_ID}/x.json"))),
                 "bad_member_name"),
    "parent": (archive_of(good(regular(f"public_runs/{EPISODE_ID}/../../escape.json"))),
               "bad_member_name"),
    "nested": (archive_of(good(regular(f"public_runs/{EPISODE_ID}/sub/x.json"))),
               "bad_member_name"),
    "store-file": (archive_of(good(regular("index.sqlite3"))), "bad_member_name"),
    "second-episode": (archive_of(good(regular(f"private_runs/{OTHER}/manifest.json"))),
                       "several_episodes"),
    "other-exposure": (archive_of(good(regular(f"review/{OTHER}-exposure.jsonl"))),
                       "several_episodes"),
    "repeated": (archive_of(good(regular(PUBLIC_MANIFEST))), "repeated_member"),
    "no-private-manifest": (archive_of(good(leaving={PRIVATE_MANIFEST})), "manifest_missing"),
    "no-public-manifest": (archive_of(good(leaving={PUBLIC_MANIFEST})), "manifest_missing"),
    "empty": (archive_of([]), "manifest_missing"),
    "not-an-archive": (b"not an archive", "archive_unreadable"),
    "truncated": (ARCHIVE[:len(ARCHIVE) // 2], "archive_unreadable"),
    "trailing-bytes": (ARCHIVE + b"trailing", "archive_unreadable"),
}


@pytest.mark.parametrize(("archive", "named"), REFUSALS.values(), ids=REFUSALS)
def test_each_archive_the_import_refuses_is_named_and_leaves_nothing(tmp_path, archive, named):
    assert imported(tmp_path, archive) == (named, None)
    assert stores_in(tmp_path) == []
    assert (tmp_path / "copied.tar.gz").read_bytes() == archive


def blocks(members):
    """`members` as tar blocks with no end, each (TarInfo, the bytes after its header)."""
    return b"".join(info.tobuf() + data + bytes(-len(data) % tarfile.BLOCKSIZE)
                    for info, data in members)


def tar_of(members):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for info, data in members:
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def declaring(size):
    info = tarfile.TarInfo(f"private_runs/{EPISODE_ID}/raw-9.json")
    info.size = size
    return info


END = bytes(2 * tarfile.BLOCKSIZE)
SIZE_MISMATCHES = {
    # The rest of the member's last block is not zeros.
    "padding": gzip.compress(blocks(good()) + declaring(3).tobuf() + b"{}\nx" + bytes(508)
                             + END),
    # A whole block past its declared size, which tarfile cannot read as a header.
    "longer": gzip.compress(blocks(good()) + declaring(512).tobuf() + b"x" * 1024 + END),
    # A second archive after the first's end, whose member tarfile never reads.
    "concatenated": gzip.compress(tar_of(good()) + tar_of([regular(declaring(3).name)])),
}


@pytest.mark.parametrize("archive", SIZE_MISMATCHES.values(), ids=SIZE_MISMATCHES)
def test_bytes_past_a_members_declared_size_or_the_archives_end_are_refused(tmp_path, archive):
    assert imported(tmp_path, archive) == ("member_size_mismatch", None)
    assert stores_in(tmp_path) == []


def test_an_archive_past_its_member_or_byte_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(stores, "STORE_MEMBERS", len(MEMBERS) - 1)
    assert imported(tmp_path) == ("too_many_members", None)
    monkeypatch.setattr(stores, "STORE_MEMBERS", len(MEMBERS))
    monkeypatch.setattr(stores, "STORE_BYTES", sum(map(len, MEMBERS.values())) - 1)
    assert imported(tmp_path) == ("too_large", None)
    assert stores_in(tmp_path) == []


def events_of(members):
    return [json.loads(line) for line in members[EVENTS].split(b"\n") if line]


def chained(events):
    """`events` as one valid chain: numbered in turn, each linked to the one before and
    hashed as the store hashes it."""
    head, lines = "0" * 64, []
    for sequence, event in enumerate(events):
        row = {key: value for key, value in event.items() if key != "hash"}
        row.update(sequence=sequence, previous_hash=head)
        head = row["hash"] = digest(row)
        lines.append(json.dumps(row) + "\n")
    return "".join(lines).encode()


def contradicting_summary(members):
    summary = json.loads(members[SUMMARY]) | {"outcome": "GAME_LOSS"}
    return members | {SUMMARY: json.dumps(summary).encode()}


def summary_without_a_terminal(members):
    return episode_members(finished=False) | {SUMMARY: members[SUMMARY]}


def null_summary_without_a_terminal(members):
    return episode_members(finished=False) | {SUMMARY: b"null"}


def terminal_without_a_summary(members):
    return {name: data for name, data in members.items() if name != SUMMARY}


def chain_from_another_episode(members):
    # Its summary.json is the one written from that chain, so only the episode differs.
    other = episode_members(episode=OTHER)
    return members | {name: other[name.replace(EPISODE_ID, OTHER)] for name in (EVENTS, SUMMARY)}


def manifest_naming_another_episode(members):
    other = episode_members(episode=OTHER)
    return members | {PUBLIC_MANIFEST: other[PUBLIC_MANIFEST.replace(EPISODE_ID, OTHER)]}


def event_after_the_terminal(members):
    events = events_of(members)
    return members | {EVENTS: chained([*events, events[0] | {"event_id": "a" * 32}])}


def two_terminals(members):
    events = events_of(members)
    chain = chained([*events, events[-1] | {"event_id": "b" * 32}])
    last = json.loads(chain.split(b"\n")[-2])
    # summary.json is the summary of the last terminal, as the store reads it.
    summary = last["payload"] | {"terminal_event_id": last["event_id"],
                                 "journal_head": last["hash"]}
    return members | {EVENTS: chain, SUMMARY: json.dumps(summary).encode()}


def torn_journal(members):
    return members | {EVENTS: members[EVENTS][:-1]}


def broken_chain(members):
    events = events_of(members)
    events[0]["payload"] = {"observation_id": 2}
    return members | {EVENTS: "".join(json.dumps(event) + "\n" for event in events).encode()}


def garbled_manifest(members):
    return members | {PUBLIC_MANIFEST: b"{not json"}


def garbled_private_manifest(members):
    return members | {PRIVATE_MANIFEST: b"{not json"}


def private_manifest_not_an_object(members):
    return members | {PRIVATE_MANIFEST: b"[1, 2]"}


@pytest.mark.parametrize("tamper", [
    contradicting_summary, summary_without_a_terminal, null_summary_without_a_terminal,
    terminal_without_a_summary, chain_from_another_episode, manifest_naming_another_episode,
    event_after_the_terminal, two_terminals, torn_journal, broken_chain, garbled_manifest,
    garbled_private_manifest, private_manifest_not_an_object,
])
def test_a_journal_that_is_not_the_episodes_own_whole_record_is_unverified(tmp_path, tamper):
    assert imported(tmp_path, packed(tamper(MEMBERS))) == ("journal_unverified", None)
    assert stores_in(tmp_path) == []


def test_the_import_stops_between_members_once_its_cap_passes(tmp_path, monkeypatch):
    clock = FakeClock()
    started = []
    write = stores.write_member

    def slow(archive, member, *arguments):
        started.append(member.name)
        write(archive, member, *arguments)
        clock.advance(61)

    monkeypatch.setattr(stores, "write_member", slow)
    monkeypatch.setattr(stores, "IMPORT_SECONDS", 60)
    assert imported(tmp_path, clock=clock) == ("import_timed_out", None)
    # No member starts once the cap has passed.
    assert len(started) == 1
    assert stores_in(tmp_path) == []


def test_a_member_still_being_written_at_the_cap_is_cut_off(tmp_path, monkeypatch):
    clock = FakeClock()
    reads = []

    class Slow(tarfile.ExFileObject):
        def read(self, size=-1):
            reads.append(size)
            clock.advance(25)
            return super().read(size)

    written = []
    write = stores.write_member

    def recording(archive, member, *arguments):
        written.append(member.name)
        write(archive, member, *arguments)

    monkeypatch.setattr(tarfile.TarFile, "fileobject", Slow)
    monkeypatch.setattr(stores, "CHUNK_BYTES", 16)
    monkeypatch.setattr(stores, "write_member", recording)
    monkeypatch.setattr(stores, "IMPORT_SECONDS", 60)
    assert imported(tmp_path, clock=clock) == ("import_timed_out", None)
    # The third chunk of the first member is read past the cap, and nothing after it.
    assert written == [EVENTS] and len(reads) == 3 and len(MEMBERS[EVENTS]) > 3 * 16
    assert stores_in(tmp_path) == []


def test_the_import_checks_its_cap_again_just_before_the_reindex(tmp_path, monkeypatch):
    clock = FakeClock()
    write = stores.write_members
    opened = []

    def slow(*arguments):
        episode_id = write(*arguments)
        clock.advance(61)
        return episode_id

    monkeypatch.setattr(stores, "write_members", slow)
    monkeypatch.setattr(stores, "Store", opened.append)
    monkeypatch.setattr(stores, "IMPORT_SECONDS", 60)
    assert imported(tmp_path, clock=clock) == ("import_timed_out", None)
    assert opened == [] and stores_in(tmp_path) == []


def test_a_store_this_run_imported_from_this_archive_is_verified_again_writing_its_index_alone(
        tmp_path):
    assert imported(tmp_path) == ("imported", WON)
    store = store_of(tmp_path)
    before = without_index(snapshot(store))
    (store / "index.sqlite3").unlink()
    assert imported(tmp_path) == ("imported", WON)
    assert without_index(snapshot(store)) == before
    (listed,) = Store(store).list_episodes()
    assert listed["summary"] == json.loads(MEMBERS[SUMMARY])


def marker_naming(**changes):
    def change(store):
        marker = json.loads((store / stores.MARKER).read_bytes())
        (store / stores.MARKER).write_text(json.dumps(marker | changes))

    return change


def no_marker(store):
    (store / stores.MARKER).unlink()


def linked_marker(store):
    (store / stores.MARKER).rename(store.parent.parent / "marker.json")
    (store / stores.MARKER).symlink_to(store.parent.parent / "marker.json")


def garbled_marker(store):
    (store / stores.MARKER).write_text("[1, 2]")


def second_episode(store):
    (store / "public_runs" / OTHER).mkdir()


def linked_folder(store):
    (store / "private_runs").rename(store.parent.parent / "private_runs")
    (store / "private_runs").symlink_to(store.parent.parent / "private_runs")


def linked_store(store):
    store.rename(store.parent.parent / "elsewhere")
    store.symlink_to(store.parent.parent / "elsewhere")


def file_in_place(store):
    store.rename(store.parent.parent / "elsewhere")
    store.write_text("in the way\n")


@pytest.mark.parametrize("change", [
    marker_naming(run_id="r2"), marker_naming(episode_id=OTHER), no_marker, linked_marker,
    garbled_marker, second_episode, linked_folder, linked_store, file_in_place,
], ids=["another-run", "another-episode", "no-marker", "linked-marker", "garbled-marker",
        "second-episode", "linked-folder", "linked-store", "file"])
def test_any_other_store_in_place_is_refused_as_existing_and_left_as_it_was(tmp_path, change):
    assert imported(tmp_path) == ("imported", WON)
    change(store_of(tmp_path))
    before = snapshot(tmp_path / "ledger")
    assert imported(tmp_path) == ("store_exists", None)
    assert snapshot(tmp_path / "ledger") == before


def failing_sync_of(folder, monkeypatch):
    """Every sync of `folder` fails; other directories sync as they do."""
    sync = stores.sync_directory

    def sync_directory(path):
        if path == folder:
            raise OSError("not synced")
        sync(path)

    monkeypatch.setattr(stores, "sync_directory", sync_directory)


@pytest.mark.parametrize("attempt", ["fresh", "restart"])
def test_a_store_in_place_whose_stores_directory_sync_fails_is_not_yet_imported(
        tmp_path, monkeypatch, attempt):
    if attempt == "restart":
        assert imported(tmp_path) == ("imported", WON)
    failing_sync_of(tmp_path / "ledger" / "stores", monkeypatch)
    assert imported(tmp_path) == ("directory_sync_failed", WON)
    assert stores_in(tmp_path) == ["r1"]


def test_a_retry_after_a_failed_sync_takes_the_summary_kept_and_never_opens_the_store(
        tmp_path, monkeypatch):
    assert imported(tmp_path) == ("imported", WON)
    before = snapshot(tmp_path / "ledger")
    opened = []
    monkeypatch.setattr(stores, "Store", opened.append)
    assert imported(tmp_path, kept=WON) == ("imported", WON)
    kept_elsewhere = EpisodeSummary(episode_id=OTHER)
    assert imported(tmp_path, kept=kept_elsewhere) == ("store_exists", None)
    assert opened == [] and snapshot(tmp_path / "ledger") == before


def test_a_store_imported_from_another_archive_is_refused_as_existing_and_left_as_it_was(
        tmp_path):
    assert imported(tmp_path) == ("imported", WON)
    before = snapshot(tmp_path / "ledger")
    # The same episode, but the copy this attempt checked was another archive.
    other = SimpleNamespace(bytes=len(ARCHIVE), sha256=sha256(b"another archive"))
    assert imported(tmp_path, descriptor=other) == ("store_exists", None)
    assert snapshot(tmp_path / "ledger") == before


def test_an_archive_swapped_on_disk_after_its_check_still_imports_the_bytes_checked(
        tmp_path, monkeypatch):
    swapped = packed(episode_members("GAME_LOSS", "VERIFIED_ENGINE_TERMINAL"))
    write = stores.write_members

    def swapping(*arguments):
        # Checked, but not yet read for its members: another archive takes its path.
        replacement = tmp_path / "replacement.tar.gz"
        replacement.write_bytes(swapped)
        os.replace(replacement, tmp_path / "copied.tar.gz")
        return write(*arguments)

    monkeypatch.setattr(stores, "write_members", swapping)
    assert imported(tmp_path) == ("imported", WON)
    assert (tmp_path / "copied.tar.gz").read_bytes() == swapped
    (listed,) = Store(store_of(tmp_path)).list_episodes()
    assert listed["summary"] == json.loads(MEMBERS[SUMMARY])


def reads_of_the_archive(monkeypatch, after_each=lambda: None):
    """Each read of the archive the import opens, as the bytes it asked for and the bytes
    it got; `after_each` runs after every read."""
    reads = []

    class Recorded(io.BufferedReader):
        def read(self, size=-1):
            data = super().read(size)
            reads.append((size, len(data)))
            after_each()
            return data

    monkeypatch.setattr(stores, "open", lambda *arguments: Recorded(io.FileIO(*arguments)),
                        raising=False)
    return reads


def test_an_archive_that_grew_is_read_one_byte_past_its_recorded_size_and_refused(
        tmp_path, monkeypatch):
    monkeypatch.setattr(stores, "CHUNK_BYTES", 128)
    reads = reads_of_the_archive(monkeypatch)
    # The recorded bytes, then enough more that reading it through would take four more reads.
    grown = ARCHIVE + b"\x01" * (4 * 128)
    assert imported(tmp_path, grown, descriptor=SimpleNamespace(**described(ARCHIVE))) == (
        "archive_mismatch", None)
    # One byte past the recorded size in all, each read asking for no more than it got.
    assert sum(got for _, got in reads) == len(ARCHIVE) + 1
    assert all(asked == got <= 128 for asked, got in reads)
    assert stores_in(tmp_path) == []
    assert (tmp_path / "copied.tar.gz").read_bytes() == grown


def test_a_cap_that_passes_during_the_check_ends_it_timed_out_with_no_read_after(
        tmp_path, monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(stores, "CHUNK_BYTES", 128)
    reads = reads_of_the_archive(monkeypatch, lambda: clock.advance(stores.IMPORT_SECONDS))
    assert imported(tmp_path, clock=clock) == ("import_timed_out", None)
    # The archive takes six reads, but the cap passed after the first and none came after it.
    assert reads == [(128, 128)] and len(ARCHIVE) > 5 * 128
    assert stores_in(tmp_path) == []
    assert (tmp_path / "copied.tar.gz").read_bytes() == ARCHIVE


def test_the_import_first_removes_what_an_earlier_attempt_of_this_run_left_alone(tmp_path):
    folder = tmp_path / "ledger" / "stores"
    left = folder / ".r1.abcdefgh"
    (left / "public_runs").mkdir(parents=True)
    (left / "public_runs" / "partial.json").write_text("half")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "kept.json").write_text("kept")
    kept = [".r2.abcdefgh", ".r1-b.abcdefgh", ".r1.abcdefgh9"]
    for name in kept:
        (folder / name).mkdir()
    # A link and a file with this run's hidden name are not directories it left.
    (folder / ".r1.linked00").symlink_to(elsewhere)
    (folder / ".r1.notadir0").write_text("kept")
    assert imported(tmp_path) == ("imported", WON)
    assert stores_in(tmp_path) == sorted([*kept, ".r1.linked00", ".r1.notadir0", "r1"])
    assert (elsewhere / "kept.json").read_text() == "kept"


def test_a_store_the_controller_cannot_write_is_named_and_nothing_is_left(tmp_path,
                                                                          monkeypatch):
    (tmp_path / "ledger").mkdir()
    (tmp_path / "ledger" / "stores").write_text("in the way\n")
    assert imported(tmp_path) == ("store_unwritable", None)
    (tmp_path / "ledger" / "stores").unlink()

    def refuse(*arguments):
        raise OSError("not renamed")

    monkeypatch.setattr(os, "rename", refuse)
    assert imported(tmp_path) == ("store_unwritable", None)
    assert stores_in(tmp_path) == []


def test_a_real_offline_episode_packed_by_the_worker_is_imported_by_the_controller(tmp_path,
                                                                                   capsys):
    layout = worker.Layout(worker=tmp_path / "worker", home=tmp_path / "player",
                           display_socket=tmp_path / "X99")
    layout.worker.mkdir()
    layout.bind("run-1")
    layout.game_dir.mkdir(parents=True)
    runner = worker.Worker(None, layout)
    runner.job = job()
    stages = episode.KindStages(runner, worker, harness_setup.HarnessSetup(runner, worker))
    assert main(["--data-dir", str(stages.store), "run",
                 "--config", str(ROOT / worker.SMOKE_CONFIG),
                 "--agent", "heuristic", "--offline"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert stages.pack() is None
    archive = (layout.game_dir / harness_setup.EVIDENCE_NAME).read_bytes()
    assert runner.status["evidence_archive"] == {"bytes": len(archive), "sha256": sha256(archive),
                                                 **worker.identity(runner.job)}
    with tarfile.open(fileobj=io.BytesIO(archive)) as opened:
        contents = {member.name: opened.extractfile(member).read() for member in opened}
    assert all(stores.MEMBER.fullmatch(name) for name in contents)
    assert not [name for name, data in contents.items() if runner.token.encode() in data]
    cloud = Cloud(tmp_path / "cloud")
    cloud.transport.evidence = archive
    cloud.transport.statuses = [worker_status(beats=1),
                                worker_status("finished", beats=2, evidence=archive)]
    controller = cloud.launched(controller=cloud.controller(channel=None))
    controller.tick()
    controller.supervise()
    cloud.assert_torn_down("r1", "succeeded")
    record = cloud.game()
    assert (record.store_import, record.episode_summary) == ("imported", EpisodeSummary(
        episode_id=result["episode_id"], outcome=result["outcome"], reason=result["reason"]))
    (listed,) = Store(cloud.root / "stores" / "r1").list_episodes()
    assert (listed["episode_id"], listed["summary"]) == (result["episode_id"], result)

"""What a play game keeps of how its game process ran, privately in its own episode, so a
game that ends because the process went away can be explained after the worker is gone.

These are optional diagnostics, never part of the result. The worker first packs the
episode's own files exactly as it would without them; that core archive is the result,
and nothing here can change it, its import or the worker's status. Only then, and only
when the deadline leaves the controller room to read the final status and copy the
archive, does a forked child stage the diagnostics in a folder of the store, outside the
episode's folders, and pack a candidate archive there: the core's members and the
diagnostics beside them, inside the import's member and byte limits with a margin, the
diagnostics' own budget and the free disk. The worker waits for the child only for a
fixed budget, then kills it and moves on. Only the worker, once the child exited cleanly
in time, puts the candidate in the core's place; otherwise the core stands. Whatever the
child staged stays in the store, which a seeded game's cleanup deletes.

The worker's cleanup deletes the game's request ledger and its Lovely log, and the worker
itself is torn down, so the diagnostics are the ledger's tail and the log's tail, each
bounded; the harness's memory samples, which it keeps outside the episode's folders; and
one record:
- how the host stood as the episode began: the game's order on this worker, its total and
  available memory and the memory cap the worker requested for the game, swap in use,
  bytes used on the shared-memory and temporary filesystems, and each process name's
  count and resident memory, the largest first;
- how the game's own unit ended, from systemd's journal records about it: when a stop job
  began, when its main process exited and how, whether the out-of-memory killer struck,
  and when the stop job finished, each time in microseconds since the epoch. A stop job
  that began before the main process exited means something stopped the unit; one that
  began after means the process ended first.
- what was kept of the ledger, the log and the samples, and whether each was cut.

They are packed only under the private folder's name, which the import keeps in the run's
store and nothing else reads: never the status file, the public journal or the agent. A
seeded game's ledger names its seed, as its private manifest already does. Nothing here
can fail or change the game: each part that cannot be read is recorded as unavailable.

The worker loads this file by its path for a play job and hands it the worker and the
worker's module. It uses only the standard library and imports nothing from the
controller's package.
"""

import hashlib
import json
import mmap
import os
import re
import shutil
import signal
import stat
import tarfile
import time

RECORD = "game-capture.json"
LEDGER_COPY = "game-request-ledger.txt"
LOG_COPY = "game-log-tail.txt"
# The harness's memory samples, kept in the store beside the episode's folders.
SAMPLES_FOLDER = "diagnostics"
SAMPLES = "game-memory.jsonl"
LEDGER_BYTES = 1024 * 1024
SAMPLE_BYTES = 2 * 1024 * 1024
# Where the capture's child stages the diagnostics, packs its candidate and reports it: a
# folder of the store, outside the episode's own folders, so a seeded game's cleanup
# deletes it with the store whether the child finished or was abandoned.
STAGING = "capture"
CANDIDATE = "candidate.tar.gz"
REPORT = "report.json"
KEPT = (RECORD, LEDGER_COPY, LOG_COPY, SAMPLES)
SHA256 = re.compile(r"[0-9a-f]{64}")
# The import's own limits, which this standard-library file cannot import from the
# controller; a test pins each to the controller's.
STORE_MEMBERS = 8192
STORE_BYTES = 4 << 30
EVIDENCE_BYTES = 1 << 30
# The most the diagnostics may add, and the room each limit keeps beyond them.
DIAGNOSTIC_BYTES = 4 << 20
MEMBER_MARGIN = 16
BYTE_MARGIN = 64 << 20
DISK_MARGIN = 256 << 20
# A tar member's header and padding, as an upper bound on what it adds compressed.
MEMBER_OVERHEAD = 1024
# The controller's own numbers, which this file cannot import; a test pins each. It copies
# an archive for at most EVIDENCE_SECONDS, reads a status for at most CALL_SECONDS, and
# pauses POLL_SECONDS between ticks by default. The capture runs only when the time left
# covers its own budget and a reserve for the worker's cleanup and final status, one poll,
# one status read and the longest copy; it is stopped at its budget, so the reserve is
# always left before the deadline.
EVIDENCE_SECONDS = 900
CALL_SECONDS = 60
POLL_SECONDS = 15
STATUS_SECONDS = 30
RESERVE_SECONDS = STATUS_SECONDS + POLL_SECONDS + CALL_SECONDS + EVIDENCE_SECONDS
CAPTURE_SECONDS = 60
REAP_SECONDS = 1
WAIT_STEP_SECONDS = 0.05
CHUNK_BYTES = 1024 * 1024
PROCESS_NAMES_KEPT = 32
PROCESS_SCAN = 4096
PID = re.compile(r"[1-9][0-9]{0,9}")
# A kernel process name, cut to its 15 characters; any other character reads as `_`.
NAME_CHARACTER = re.compile(r"[^A-Za-z0-9._:+-]")
NUMBER = re.compile(r"[0-9]{1,20}")
EPISODE = re.compile(r"[0-9a-f]{32}")
UNAVAILABLE = "unavailable"
NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
# systemd's catalog IDs for a unit's stop job beginning and finishing; the out-of-memory
# kill's is the diagnostics' own. A process's exit is the record that carries EXIT_CODE.
STOP_BEGAN = "de5b426a63be47a7b6ac3eaac82e2f6f"
STOP_FINISHED = "9d1aaa27d60140bd96365438aad20286"


class Capture:
    def __init__(self, worker, base):
        self.worker = worker
        self.base = base
        self.diagnostics = base.load_beside("diagnostics")
        self.host = None
        self.began_us = None

    def start(self):
        """How the host stands as the episode begins, before the game launches."""
        self.began_us = int(self.worker.clock().timestamp() * 1_000_000)
        self.host = self.base.guarded("capture.host", host_state, self.worker.layout,
                                      self.worker.game_memory_max, fallback=UNAVAILABLE)

    def augment(self, store, core, evidence):
        """Once the core archive `evidence` is packed from `core`, the members it holds, try
        to replace it with one that adds the diagnostics. A child process stages and packs
        them; this process waits for it only up to the capture's budget, and only it puts a
        finished archive in the core's place. A child still running then is killed and left
        behind: the core stands, and the store's cleanup removes what the child staged."""
        if self.worker.seconds_left() < RESERVE_SECONDS + CAPTURE_SECONDS + REAP_SECONDS:
            self.base.log("capture dropped: no_time")
            return
        staging = store / STAGING
        child = os.fork()
        if child == 0:
            code = 1
            try:
                code = self.child(store, staging, core, evidence)
            finally:
                os._exit(code)
        code = waited(child, CAPTURE_SECONDS)
        if code == 0:
            self.promote(staging, evidence)
            return
        self.base.log("capture abandoned" if code is None else f"capture failed: exit {code}")
        (staging / CANDIDATE).unlink(missing_ok=True)

    def child(self, store, staging, core, evidence):
        """In the child: stage the diagnostics, pack the candidate archive under its own
        name and report it, or report why the diagnostics were dropped; its exit status.
        It never touches the core archive."""
        staging.mkdir(mode=0o700)
        episode, staged = self.stage(store, staging)
        extra = [(path, f"private_runs/{episode}/{path.name}") for path in staged]
        refused = "none" if not extra else self.refusal(core, extra, evidence)
        if refused:
            report = {"outcome": "dropped", "reason": refused}
        else:
            size, digest = pack(core + extra, staging / CANDIDATE)
            report = {"outcome": "packed", "bytes": size, "sha256": digest}
        write_new(staging / REPORT, json.dumps(report).encode())
        return 0

    def promote(self, staging, evidence):
        """Put the child's finished candidate in the core's place, as its report describes
        it, and give its size and SHA256 to the status; a dropped one is only logged."""
        report = json.loads(read_small(staging / REPORT) or "{}")
        if report.get("outcome") == "dropped":
            self.base.log(f"capture dropped: {report.get('reason')}")
            return
        candidate = staging / CANDIDATE
        found = os.lstat(candidate)
        size, digest = report.get("bytes"), report.get("sha256")
        if not (report.get("outcome") == "packed" and stat.S_ISREG(found.st_mode)
                and found.st_size == size and isinstance(digest, str) and SHA256.fullmatch(digest)):
            self.base.log("capture failed: report")
            return
        os.replace(candidate, evidence)
        self.worker.status["evidence_archive"] = {
            "bytes": size, "sha256": digest, **self.base.identity(self.worker.job)}

    def stage(self, store, staging):
        """The episode's ID and the diagnostics, written to the fresh root-only `staging`
        folder; no episode, no diagnostics."""
        folder = episode_folder(store)
        if folder is None:
            return None, []
        guarded, game = self.base.guarded, self.worker.layout.game
        ledger = guarded("capture.ledger", self.copy_ledger, game, staging, fallback=UNAVAILABLE)
        log = guarded("capture.log", self.copy_log, game, staging, fallback=UNAVAILABLE)
        samples = guarded("capture.samples", copy_samples, store / SAMPLES_FOLDER / folder.name,
                          staging, fallback=UNAVAILABLE)
        endings = guarded("capture.unit", self.unit_endings, fallback=None)
        last = UNAVAILABLE if endings is None else "none"
        if endings:
            last = endings[-1]
        record = {"host_start": self.host or UNAVAILABLE,
                  "unit_end": last,
                  "request_ledger": ledger, "game_log": log, "game_memory": samples}
        if endings and len(endings) > 1:
            record["prior_unit_ends"] = endings[:-1]
        guarded("capture.record", write_new, staging / RECORD,
                (json.dumps(record, sort_keys=True) + "\n").encode())
        return folder.name, sorted(path for path in staging.iterdir()
                                   if self.base.regular(path) and path.name in KEPT)

    def refusal(self, core, extra, evidence):
        """Why the diagnostics cannot go in, or None: each of the import's limits with a
        margin, their own budget and the free disk."""
        added = sum(path.stat().st_size for path, _ in extra)
        expanded = sum(path.stat().st_size for path, _ in core) + added
        compressed = evidence.stat().st_size + added + MEMBER_OVERHEAD * len(extra)
        if added > DIAGNOSTIC_BYTES:
            return "over_budget"
        if len(core) + len(extra) > STORE_MEMBERS - MEMBER_MARGIN:
            return "too_many_members"
        if expanded > STORE_BYTES - BYTE_MARGIN or compressed > EVIDENCE_BYTES - BYTE_MARGIN:
            return "too_large"
        if shutil.disk_usage(evidence.parent).free < compressed + DISK_MARGIN:
            return "no_disk"
        return None

    def copy_ledger(self, game, folder):
        """The ledger's tail, or the previous copy's while the dispatcher has it aside."""
        for name in (self.diagnostics.REQUEST_LEDGER, self.diagnostics.PREVIOUS_LEDGER):
            found = read_regular_tail(game / name, LEDGER_BYTES)
            if found is not None:
                return kept(folder / LEDGER_COPY, *found)
        return "none"

    def copy_log(self, game, folder):
        found = self.diagnostics.newest_log_tail(game, self.base)
        return found if isinstance(found, str) else kept(folder / LOG_COPY, *found)

    def unit_endings(self):
        """Keep the failed engine's exit as well as its replacement's, in launch order."""
        output = self.worker.diagnostics.unit_read(self.diagnostics.BRIDGE_JOURNAL)
        records = self.diagnostics.journal_records(output)
        if records is None:
            return None
        units = {}
        for record in records:
            name, at = record.get("UNIT"), microseconds(record.get("__REALTIME_TIMESTAMP"))
            if isinstance(name, str) and self.diagnostics.BRIDGE_UNIT.fullmatch(name) and at:
                units.setdefault(name, []).append((at, record))
        ours = [found for found in units.values() if found[0][0] >= self.began_us]
        return [self.ending(found) for found in sorted(ours, key=lambda group: group[0][0])]

    def ending(self, records):
        """The first time each kind of the unit's records gives, how its main process
        first exited, and whether its stop job began before that exit."""
        def first(message):
            return next((at for at, record in records
                         if record.get("MESSAGE_ID") == message), None)
        exit_at, exit_record = next(((at, record) for at, record in records
                                     if record.get("EXIT_CODE")), (None, {}))
        code, status = exit_record.get("EXIT_CODE"), exit_record.get("EXIT_STATUS")
        stop_at = first(STOP_BEGAN)
        return {"stop_began_at": stop_at or "none", "process_exited_at": exit_at or "none",
                "main": f"{code}/{status}" if code in ("exited", "killed", "dumped")
                and NUMBER.fullmatch(str(status)) else "none",
                "out_of_memory_at": first(self.diagnostics.OOM_KILLED) or "none",
                "stop_finished_at": first(STOP_FINISHED) or "none",
                "stop_before_exit": "unknown" if None in (stop_at, exit_at)
                else "yes" if stop_at <= exit_at else "no"}


def waited(child, seconds):
    """The child's exit status once it ends within `seconds`, else None: it is then killed
    and looked for only REAP_SECONDS more, since a process stuck in I/O may not die at
    once, and one still there is left behind."""
    code = ended(child, seconds)
    if code is None:
        try:
            os.kill(child, signal.SIGKILL)
            ended(child, REAP_SECONDS)
        except OSError:
            pass
    return code


def ended(child, seconds):
    """The child's exit status once it ends within `seconds`, else None."""
    give_up = time.monotonic() + seconds
    while True:
        done, status = os.waitpid(child, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        if time.monotonic() >= give_up:
            return None
        time.sleep(WAIT_STEP_SECONDS)


def pack(members, candidate):
    """Pack `members`, each a file and its name in the archive, into the new root-only file
    `candidate`; its size and SHA256, once it is whole and within the copy's limit."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with (os.fdopen(os.open(candidate, flags, 0o600), "wb") as stream,
          tarfile.open(fileobj=stream, mode="w:gz") as archive):
        for path, name in members:
            archive.add(path, arcname=name, recursive=False)
    size = candidate.stat().st_size
    if size > EVIDENCE_BYTES - BYTE_MARGIN:
        raise OSError("capture archive too large")
    return size, sha256(candidate)


def copy_samples(source, staging):
    """The tail of the harness's memory samples, from its first whole line when cut."""
    found = read_regular_tail(source / SAMPLES, SAMPLE_BYTES)
    if found is None:
        return "none"
    data, cut = found
    if cut:
        data = data[data.find(b"\n") + 1:]
    return kept(staging / SAMPLES, data, cut)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def microseconds(value):
    return int(value) if isinstance(value, str) and NUMBER.fullmatch(value) else None


def host_state(layout, requested):
    """The game's order on this worker and the host's memory, swap, shared memory,
    temporary files and processes, as numbers, with the memory cap the worker asked the
    bridge for. That cap is only requested: a harness pinned before the bridge took it
    applies its own, and the harness's samples read the cap the kernel applied."""
    host = fields(read_small(layout.meminfo))
    games = sum(1 for entry in os.scandir(layout.games) if entry.is_dir(follow_symlinks=False))
    return {"order_on_worker": games,
            "memory_total": kibibytes(host.get("MemTotal")),
            "game_memory_max_requested": requested or UNAVAILABLE,
            "memory_available": kibibytes(host.get("MemAvailable")),
            "swap_used": swap_used(host),
            "shared_memory_used": used(layout.shared_memory),
            "temporary_filesystem_used": used(layout.temporary),
            **processes(layout.proc_root)}


def processes(root):
    """How many processes run, and for the names holding the most resident memory, each
    name's count and resident bytes."""
    page = mmap.PAGESIZE
    totals, count = {}, 0
    with os.scandir(root) as entries:
        for entry in entries:
            if count >= PROCESS_SCAN or not PID.fullmatch(entry.name):
                continue
            count += 1
            name = NAME_CHARACTER.sub("_", (read_small(root / entry.name / "comm") or "?")
                                      .strip()[:15]) or "?"
            pages = (read_small(root / entry.name / "statm") or "").split()
            resident = int(pages[1]) * page if len(pages) > 1 and pages[1].isdigit() else 0
            found = totals.setdefault(name, [0, 0])
            found[0] += 1
            found[1] += resident
    largest = sorted(totals.items(), key=lambda item: -item[1][1])[:PROCESS_NAMES_KEPT]
    return {"process_count": count,
            "processes": {name: {"count": n, "resident": b} for name, (n, b) in largest}}


def used(path):
    """The bytes in use on the filesystem holding `path`."""
    found = os.statvfs(path)
    return (found.f_blocks - found.f_bfree) * found.f_frsize


def fields(text):
    pairs = (line.split(":", 1) for line in (text or "").split("\n") if ":" in line)
    return {name.strip(): value.strip() for name, value in pairs}


def kibibytes(text):
    value = (text or "").removesuffix("kB").strip()
    return int(value) * 1024 if NUMBER.fullmatch(value) else UNAVAILABLE


def swap_used(host):
    total, free = kibibytes(host.get("SwapTotal")), kibibytes(host.get("SwapFree"))
    return UNAVAILABLE if UNAVAILABLE in (total, free) else max(total - free, 0)


def episode_folder(store):
    """The store's one private episode folder, or None without exactly one, or with a link."""
    private = store / "private_runs"
    try:
        names = [name for name in os.listdir(private) if EPISODE.fullmatch(name)]
    except OSError:
        return None
    folder = private / names[0] if len(names) == 1 else None
    return folder if folder and folder.is_dir() and not folder.is_symlink() else None


def read_regular_tail(path, limit):
    """A regular file's tail and whether it was cut, never through a link; None without one."""
    try:
        descriptor = os.open(path, NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("not a regular file")
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(size - limit, 0))
        return stream.read(limit), size > limit


def kept(path, data, cut):
    write_new(path, data)
    return {"bytes": len(data), "cut": "yes" if cut else "no"}


def write_new(path, data):
    """Root-only bytes in a new file; nothing is written through a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(data)


def read_small(path):
    try:
        with open(path, "rb") as stream:
            return stream.read(4096).decode(errors="replace")
    except OSError:
        return None

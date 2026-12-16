"""What a play game keeps of how its game process ran, privately in its own episode, so a
game that ends because the process went away can be explained after the worker is gone.

These are optional diagnostics, never part of the result. The worker first packs the
episode's own files exactly as it would without them; that core archive is the result,
and nothing here can change it, its import or the worker's status. Only then are the
diagnostics staged in the game's own folder, outside the store, and a second archive is
packed: the core's members and the diagnostics beside them. It replaces the core archive
only once it is complete, and only when it stays inside the import's member and byte
limits with a margin, the diagnostics stay inside their own budget, and the time left and
the free disk cover it. Otherwise the diagnostics are dropped and the core stands.

The worker's cleanup deletes the game's request ledger and its Lovely log, and the worker
itself is torn down, so the diagnostics are the ledger's tail and the log's tail, each
bounded; the harness's memory samples, which it keeps outside the episode's folders; and
one record:
- how the host stood as the episode began: the game's order on this worker, available
  memory, swap in use, bytes used on the shared-memory and temporary filesystems, and each
  process name's count and resident memory, the largest first;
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
import stat
import tarfile

RECORD = "game-capture.json"
LEDGER_COPY = "game-request-ledger.txt"
LOG_COPY = "game-log-tail.txt"
# The harness's memory samples, kept in the store beside the episode's folders.
SAMPLES_FOLDER = "diagnostics"
SAMPLES = "game-memory.jsonl"
LEDGER_BYTES = 1024 * 1024
SAMPLE_BYTES = 2 * 1024 * 1024
# Where the diagnostics are staged, in the game's own folder.
STAGING = "capture"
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
# Time kept after the attempt for the final status and the cleanup.
TIME_MARGIN_SECONDS = 60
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
                                      fallback=UNAVAILABLE)

    def augment(self, store, core, evidence, core_seconds):
        """Once the core archive `evidence` is packed from `core`, the members it holds,
        replace it with one that adds the diagnostics, when they fit; else leave it. The
        staged copies are removed either way, since the ledger's holds the seed."""
        try:
            episode, staged = self.stage(store)
            extra = [(path, f"private_runs/{episode}/{path.name}") for path in staged]
            if not extra:
                return
            refused = self.refusal(core, extra, evidence, core_seconds)
            if refused:
                self.base.log(f"capture dropped: {refused}")
                return
            self.pack(core + extra, evidence)
        finally:
            self.unstage()

    def unstage(self):
        staging = self.worker.layout.game_dir / STAGING
        if staging.exists():
            shutil.rmtree(staging)

    def stage(self, store):
        """The episode's ID and the diagnostics, written to a fresh root-only folder in the
        game's own folder; no episode, no diagnostics."""
        folder = episode_folder(store)
        if folder is None:
            return None, []
        staging = self.worker.layout.game_dir / STAGING
        staging.mkdir(mode=0o700)
        guarded, game = self.base.guarded, self.worker.layout.game
        ledger = guarded("capture.ledger", self.copy_ledger, game, staging, fallback=UNAVAILABLE)
        log = guarded("capture.log", self.copy_log, game, staging, fallback=UNAVAILABLE)
        samples = guarded("capture.samples", copy_samples, store / SAMPLES_FOLDER / folder.name,
                          staging, fallback=UNAVAILABLE)
        record = {"host_start": self.host or UNAVAILABLE,
                  "unit_end": guarded("capture.unit", self.unit_end, fallback=UNAVAILABLE),
                  "request_ledger": ledger, "game_log": log, "game_memory": samples}
        guarded("capture.record", write_new, staging / RECORD,
                (json.dumps(record, sort_keys=True) + "\n").encode())
        return folder.name, sorted(path for path in staging.iterdir()
                                   if self.base.regular(path))

    def refusal(self, core, extra, evidence, core_seconds):
        """Why the diagnostics cannot go in, or None: each of the import's limits with a
        margin, their own budget, the time left and the free disk."""
        added = sum(path.stat().st_size for path, _ in extra)
        expanded = sum(path.stat().st_size for path, _ in core) + added
        compressed = evidence.stat().st_size + added + MEMBER_OVERHEAD * len(extra)
        left = self.worker.seconds_left()
        if added > DIAGNOSTIC_BYTES:
            return "over_budget"
        if len(core) + len(extra) > STORE_MEMBERS - MEMBER_MARGIN:
            return "too_many_members"
        if expanded > STORE_BYTES - BYTE_MARGIN or compressed > EVIDENCE_BYTES - BYTE_MARGIN:
            return "too_large"
        if left < TIME_MARGIN_SECONDS + 2 * core_seconds:
            return "no_time"
        if shutil.disk_usage(evidence.parent).free < compressed + DISK_MARGIN:
            return "no_disk"
        return None

    def pack(self, members, evidence):
        """Pack `members` beside the core archive, stopping at the time cutoff, and only once
        it is whole put it in the core's place and give its size and SHA256 to the status.
        Whatever stops it removes its own partial file and leaves the core as it was."""
        cutoff = self.worker.job.deadline.timestamp() - TIME_MARGIN_SECONDS
        partial = evidence.with_name(evidence.name + ".capture.part")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            with (os.fdopen(os.open(partial, flags, 0o600), "wb") as stream,
                  tarfile.open(fileobj=stream, mode="w:gz") as archive):
                for path, name in members:
                    if self.worker.clock().timestamp() >= cutoff:
                        raise TimeoutError("capture past its cutoff")
                    archive.add(path, arcname=name, recursive=False)
            size = partial.stat().st_size
            if size > EVIDENCE_BYTES - BYTE_MARGIN:
                raise OSError("capture archive too large")
            digest = sha256(partial)
            os.replace(partial, evidence)
            self.worker.status["evidence_archive"] = {
                "bytes": size, "sha256": digest, **self.base.identity(self.worker.job)}
        finally:
            partial.unlink(missing_ok=True)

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

    def unit_end(self):
        """How the newest game unit started since this episode began ended, from systemd's
        records about it; none when the bridge started no unit in that time."""
        output = self.worker.diagnostics.unit_read(self.diagnostics.BRIDGE_JOURNAL)
        records = self.diagnostics.journal_records(output)
        if records is None:
            return UNAVAILABLE
        units = {}
        for record in records:
            name, at = record.get("UNIT"), microseconds(record.get("__REALTIME_TIMESTAMP"))
            if isinstance(name, str) and self.diagnostics.BRIDGE_UNIT.fullmatch(name) and at:
                units.setdefault(name, []).append((at, record))
        ours = [found for found in units.values() if found[0][0] >= self.began_us]
        return self.ending(ours[-1]) if ours else "none"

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


def host_state(layout):
    """The game's order on this worker and the host's memory, swap, shared memory,
    temporary files and processes, as numbers."""
    host = fields(read_small(layout.meminfo))
    games = sum(1 for entry in os.scandir(layout.games) if entry.is_dir(follow_symlinks=False))
    return {"order_on_worker": games,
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

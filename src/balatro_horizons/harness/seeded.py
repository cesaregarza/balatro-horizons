"""A seeded cloud episode's two guards on its game, on only when the worker asks for them.

The engine must report exactly the seed asked for, checked at the first private observation,
before the agent sees the game or any model request is made. The first game action is sent
only once the boundary file is durable on disk: from then on the game counts as played, and
the worker's status carries the mark. A failure of either stops the episode with its own
code, and `bh run` exits with that code's own status, so the worker can name it.
"""

import os
from pathlib import Path

SEED_NOT_APPLIED = "SEED_NOT_APPLIED"
BOUNDARY_UNWRITABLE = "BOUNDARY_UNWRITABLE"
# Apart from 0, 1 and the parser's 2, which `bh` already exits with.
EXIT_CODES = {SEED_NOT_APPLIED: 80, BOUNDARY_UNWRITABLE: 81}


class SeededStop(Exception):
    """The episode stops before the agent acts on a seed it can't trust, or before a first
    action whose boundary isn't recorded. Not a ValueError or OSError, which the runner
    treats as recoverable in places."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def engine_seed(raw):
    """The seed the engine's own random state reports, or None."""
    rng = ((raw.get("raw_engine") or {}).get("bh") or {}).get("rng")
    return rng.get("seed") if isinstance(rng, dict) else None


def sync_directory(path):
    """Sync a directory, so a file just created in it keeps its name after a power loss."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_boundary(path):
    """The mark, synced, then its directory synced, so it survives a power loss."""
    path = Path(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, b"crossed\n")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    sync_directory(path.parent)


class SeededGame:
    """The game, with the seed checked at its first observation and the boundary written
    before its first action. Everything else passes through."""

    def __init__(self, game, seed, boundary, *, start=None):
        self._game = game
        self._start = start
        self._seed = seed
        self._boundary = boundary
        self._checked = self._crossed = False

    def __getattr__(self, name):
        return getattr(self._game, name)

    def restart_engine(self, seed):
        """Retire the owned process before launching another with the same pair and seed.

        Keep the durable first-action mark. The new process must pass the seed check
        again, this time before replay can send even the first recorded move.
        """
        if not self._start or not self._crossed or seed != self._seed:
            raise ValueError("RECOVERY_GAME_MISMATCH")
        instance = self.bridge.instance_id
        if not instance:
            raise ValueError("RECOVERY_INSTANCE_MISSING")
        self._game.close()
        self._game = self._start()
        self._checked = False
        if not self.bridge.instance_id or instance == self.bridge.instance_id:
            raise ValueError("RECOVERY_INSTANCE_UNCHANGED")
        return self

    def observe_private(self):
        raw = self._game.observe_private()
        if not self._checked:
            if engine_seed(raw) != self._seed:
                raise SeededStop(SEED_NOT_APPLIED)
            self._checked = True
        return raw

    def apply_public_action(self, *arguments, **options):
        if not self._crossed:
            try:
                write_boundary(self._boundary)
            except OSError:
                raise SeededStop(BOUNDARY_UNWRITABLE) from None
            self._crossed = True
        return self._game.apply_public_action(*arguments, **options)

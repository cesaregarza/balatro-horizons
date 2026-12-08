"""Private stores: a seeded run's store, and everything under a seeded run's private root.

Every reader of stores calls `refuse_private` before it reads: `Store`, and any reader of a
bare data directory. A path is private when it, or any folder above it once symlinks are
resolved, holds a marker: the root's, written when the controller confirms the root, or a
store's own, written by the controller's import before its commit. Only the controller's
import and summary ask for private access. A store moved out of the root keeps its own
marker; an unmarked store under a root whose marker was deleted is not caught, so the root's
marker must never be deleted.
"""

from pathlib import Path

ROOT_MARKER = ".bh-private-root"
STORE_MARKER = ".bh-private-store"


class PrivateStoreRefused(PermissionError):
    def __init__(self):
        super().__init__("PRIVATE_STORE_REFUSED")


def refuse_private(path):
    """Refuse a path that is, or lies under, a private store or root."""
    resolved = Path(path).resolve()
    for folder in (resolved, *resolved.parents):
        if (folder / ROOT_MARKER).exists() or (folder / STORE_MARKER).exists():
            raise PrivateStoreRefused

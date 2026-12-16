"""Private diagnostics and exit classification for the episode runtime."""

import traceback
import uuid

from balatro_horizons.game.contract import (
    ERROR_NAMES,
    PUBLIC_NATIVE_FALLBACKS,
    NativeFailure,
)
from balatro_horizons.harness.failures import HarnessFailure
from balatro_horizons.harness.launch_pair import ConfigurationStop
from balatro_horizons.harness.money import BudgetExhausted
from balatro_horizons.harness.provider import OperatorAbort
from balatro_horizons.harness.seeded import SeededStop, sync_directory
from balatro_horizons.harness.soul import SOUL_RECEIPT_UNWRITTEN, SoulStop, StudyStop
from balatro_horizons.harness.terminals import UNEXPECTED_ERROR_REASON
from balatro_horizons.harness.transport import ProviderFailure


def record_failure(store, eid, error):
    """Keep failure diagnostics to the type, allowlisted details, and stack locations."""
    frames = traceback.extract_tb(error.__traceback__)
    try:
        store.private_json(
            eid,
            "failure-diagnostic.json",
            {
                "exception_type": type(error).__name__,
                "diagnostic": error.public() if isinstance(error, HarnessFailure) else None,
                "frames": [
                    {"file": frame.filename, "line": frame.lineno, "function": frame.name}
                    for frame in frames
                ],
            },
        )
    except OSError:
        # A diagnostic write must not mask the original runtime failure.
        pass


class RuntimeDiagnosticsMixin:
    """Keep private engine details out of the public episode journal."""

    def _record_failure(self, error):
        record_failure(self.store, self.eid, error)

    def _soul_reason(self, stop):
        """The stop's reason once its private receipt is durable, since the stopped
        observation's own raw copy is never written: the store's exclusive, synced write,
        then the folder synced. Any error at all gives SOUL_RECEIPT_UNWRITTEN and keeps the
        typed stop, never a failure a batch would retry; a file a failed write left is then
        no evidence. Only `bh run` installs the check, and it never resumes, so every stop
        is raised in the play loop and reaches here."""
        if self._durable_private("soul-trigger.json", stop.receipt):
            return stop.code
        return SOUL_RECEIPT_UNWRITTEN

    def _durable_private(self, name, data):
        """Write the episode's private `name` with the store's exclusive, synced write, then
        sync its folder so the name survives a power loss. True once both return; any error
        at all gives False and escapes nowhere, so no Soul record ever fails a game."""
        try:
            self.store.private_json(self.eid, name, data)
            sync_directory(self.store.episode_path(self.eid, True))
        except Exception:
            return False
        return True

    @staticmethod
    def _native_code(error, fallback):
        code = getattr(error, "code", None)
        return code if isinstance(code, str) and (
            code in ERROR_NAMES or code in PUBLIC_NATIVE_FALLBACKS
        ) else fallback

    def _record_native_error(self, error, phase):
        """Retain the Lua envelope privately without exposing its message in the journal."""
        name = getattr(error, "name", None)
        record = {
            "phase": phase,
            "code": error.code if isinstance(getattr(error, "code", None), str) else None,
            "name": name if isinstance(name, str) else None,
        }
        raw_message = getattr(error, "raw_message", None)
        if isinstance(raw_message, str):
            record["message"] = raw_message
        self.store.private_json(self.eid, f"engine-error-{uuid.uuid4().hex}.json", record)

    def classify_exit(self, error):
        """Map private runtime exceptions to the public terminal outcome."""
        if error is None:
            outcome, reason = self._play_result
            return outcome, reason, None
        if isinstance(error, OperatorAbort):
            return "OPERATOR_ABORT", "OPERATOR_REQUEST", None
        if isinstance(error, BudgetExhausted):
            return error.outcome, str(error), error.cost_context
        if isinstance(error, NativeFailure):
            self._record_native_error(error, "runtime")
            reason = self._native_code(error, "NATIVE_BRIDGE_FAILURE")
            self.log("action_status_unknown", {"code": reason})
            return "INFRASTRUCTURE_FAILURE", reason, None
        if isinstance(error, ProviderFailure):
            reason = str(error)
            self.log("action_status_unknown", {"code": reason})
            return "INFRASTRUCTURE_FAILURE", reason, None
        if isinstance(error, SoulStop):
            reason = self._soul_reason(error)
            if self.progress is not None and error.receipt["observation"] < self.progress.checked:
                # This observation was clean on the original worker. The replay
                # diverged before it could reproduce the expected private hash.
                self.log("action_status_unknown", {"code": "NATIVE_BRIDGE_FAILURE"})
                return "INFRASTRUCTURE_FAILURE", "NATIVE_BRIDGE_FAILURE", None
            return error.outcome, reason, None
        if isinstance(error, (SeededStop, ConfigurationStop, StudyStop)):
            return "INFRASTRUCTURE_FAILURE", error.code, None
        if isinstance(error, HarnessFailure):
            self.log("harness_failure", error.public())
            self._record_failure(error)
            return "INFRASTRUCTURE_FAILURE", error.code, None
        # Exception text may contain private native state; the type stays private too.
        self._record_failure(error)
        return "INFRASTRUCTURE_FAILURE", UNEXPECTED_ERROR_REASON, None

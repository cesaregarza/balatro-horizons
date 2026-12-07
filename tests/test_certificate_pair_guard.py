"""The capability certificate admits every standard deck/stake pair, and an old-schema
certificate, with per-pair profiles and no single profile hash, admits none.

These tests use a real certificate file and the real certificate check; only the
Windows session, the native lock and the game itself are synthetic.
"""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from recovery_support import replay_run

from balatro_horizons.api import create_app
from balatro_horizons.config import Config
from balatro_horizons.evidence import certification, lock, recovery
from balatro_horizons.evidence.provenance import implementation_fingerprint
from balatro_horizons.game import windows_context
from balatro_horizons.game.contract import NativeFailure
from balatro_horizons.run_configuration import require_native_selection
from balatro_horizons.storage.journal import atomic_json, digest

__all__ = ["replay_run"]

LOCK = {"fixture": "native-shaped-synthetic-only"}
PAIR = ("PLASMA", "GOLD")
OLD_SCHEMA = {"configurations": [list(PAIR)], "profile_hashes": {"PLASMA/GOLD": "a" * 64}}


@pytest.fixture
def certified_root(tmp_path, monkeypatch):
    """Install a passed certificate for LOCK; `old_schema()` swaps in the old schema."""
    root = tmp_path / "certified-root"
    certificate = {"status": "passed", "environment_hash": digest(LOCK),
                   "implementation_hash": implementation_fingerprint(), "profile_hash": "a" * 64}
    path = root / "private/capability-certificate.json"
    atomic_json(path, certificate)
    monkeypatch.setattr(certification, "ROOT", root)
    keys = set(certificate) - {"profile_hash"}
    return lambda: atomic_json(path, {k: certificate[k] for k in keys} | OLD_SCHEMA)


def environment(pair):
    config = Config()
    config.environment.deck, config.environment.stake = pair
    return config.environment


def test_an_old_schema_certificate_refuses_a_pair_directly(certified_root):
    assert certification.require_environment_certificate(LOCK, environment(PAIR))
    certified_root()
    with pytest.raises(NativeFailure) as refused:
        certification.require_environment_certificate(LOCK, environment(PAIR))
    assert refused.value.code == "NATIVE_CAPABILITY_CERTIFICATE_MISMATCH"


def test_native_selection_refuses_under_an_old_schema_certificate(certified_root, monkeypatch):
    monkeypatch.setattr(windows_context, "load_session", Mock())
    monkeypatch.setattr(lock, "read_lock", lambda: LOCK)
    require_native_selection(environment(PAIR))
    certified_root()
    with pytest.raises(ValueError, match="^NATIVE_CAPABILITY_CERTIFICATE_MISMATCH$"):
        require_native_selection(environment(PAIR))


def test_native_launch_refuses_under_an_old_schema_certificate_before_any_episode(
    store, certified_root, monkeypatch
):
    monkeypatch.setattr(windows_context, "load_session", Mock())
    monkeypatch.setattr(lock, "read_lock", lambda: LOCK)
    app = create_app(store.root, Config())
    start = Mock(return_value="c" * 32)
    app.state.runs.start = start
    deck, stake = PAIR
    with TestClient(app) as client:
        headers = {"X-BH-Operator": client.get("/api/bootstrap").json()["operator_token"]}
        admitted = client.post("/api/runs", headers=headers, json={
            "deck": deck, "stake": stake, "offline": False,
        })
        assert admitted.status_code == 200, admitted.text
        start.assert_called_once()
        certified_root()
        refused = client.post("/api/runs", headers=headers, json={
            "deck": deck, "stake": stake, "offline": False,
        })
    assert refused.status_code == 400
    assert "NATIVE_CAPABILITY_CERTIFICATE_MISMATCH" in refused.text
    start.assert_called_once()


def test_recovery_refuses_under_an_old_schema_certificate(replay_run, certified_root, monkeypatch):
    f = replay_run
    # The fixture stubs the certificate check; restore the real one for this test.
    monkeypatch.setattr(
        recovery, "require_environment_certificate", certification.require_environment_certificate
    )
    episodes = len(f.h.store.list_episodes())
    config = f.h.config.model_copy(deep=True)
    recovery.recovery_checkpoint(f.h.store, config, f.eid, 2)
    certified_root()
    with pytest.raises(ValueError, match="^NATIVE_CAPABILITY_CERTIFICATE_MISMATCH$"):
        recovery.recovery_checkpoint(f.h.store, config, f.eid, 2)
    assert len(f.h.store.list_episodes()) == episodes
    assert not f.order and not f.h.calls

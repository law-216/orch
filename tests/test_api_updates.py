"""Phase 4B M8 -- API-level tests for `orch.api.routes.updates`: the
shared loopback/Origin/Content-Type trust boundary (mirrors
`tests/test_api_provider_mutations.py`/`tests/test_api_system.py`), the
`confirm: true` requirement on every mutating route, active-run gating on
install, and the `require_same_instance` control-id check.

Uses an injected `FakeUpdateSource`/`orch_home` (see `orch.api.app
.create_app`'s `update_source`/`orch_home` parameters) so nothing here
ever makes a real HTTPS request or touches a real `%LOCALAPPDATA%\\Orch`.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("cryptography")

from pathlib import Path  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from orch.api.app import create_app  # noqa: E402
from orch.execution_lock import acquire_execution_lock  # noqa: E402
from orch.project_registry import ProjectRegistry  # noqa: E402
from orch.updater.trust_root import TRUSTED_UPDATE_KEYS  # noqa: E402

from tests.updater_test_support import FakeUpdateSource, make_manifest_dict, make_test_keypair, sha256_hex, sign_envelope  # noqa: E402

_LOOPBACK_BASE_URL = "http://127.0.0.1:8765"


@pytest.fixture
def test_key(monkeypatch):
    private_key, public_bytes = make_test_keypair()
    monkeypatch.setitem(TRUSTED_UPDATE_KEYS, "test-key-1", public_bytes)
    return private_key


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def app(tmp_path: Path, registry: ProjectRegistry):
    source = FakeUpdateSource()
    application = create_app(registry=registry, orch_home=tmp_path, update_source=source)
    application.state.instance_control_id = "correct-secret"
    application.state.orch_host = "127.0.0.1"
    application.state.orch_port = 8765
    application.state.test_source = source  # for tests to reconfigure
    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, client=("127.0.0.1", 55055), base_url=_LOOPBACK_BASE_URL)


# ---------------------------------------------------------------------------
# Trust boundary (AB/AC/AD)
# ---------------------------------------------------------------------------


def test_ac_check_rejected_from_non_loopback_peer(app):
    remote = TestClient(app, client=("203.0.113.5", 55055), base_url=_LOOPBACK_BASE_URL)
    response = remote.post("/api/v1/updates/check", json={})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "RemoteClientRejected"


def test_ac_channel_change_rejected_with_hostile_origin(client: TestClient):
    response = client.put(
        "/api/v1/updates/channel",
        json={"channel": "beta", "confirm": True},
        headers={"Origin": "http://evil.example.com"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "UntrustedOrigin"


def test_ad_remote_client_cannot_trigger_download(app):
    remote = TestClient(app, client=("198.51.100.7", 55055), base_url=_LOOPBACK_BASE_URL)
    response = remote.post("/api/v1/updates/download", json={"confirm": True})
    assert response.status_code == 403


def test_ad_unsafe_allow_remote_bind_state_does_not_weaken_protection(app):
    app.state.orch_host = "0.0.0.0"
    remote = TestClient(app, client=("198.51.100.7", 55055), base_url="http://0.0.0.0:8765")
    response = remote.post("/api/v1/updates/check", json={})
    assert response.status_code == 403


def test_status_route_has_no_mutation_trust_boundary_but_is_still_read_only(app):
    """GET /status carries none of the loopback/Origin dependencies (like
    GET /providers) -- confirmed reachable from a non-loopback peer, but
    it is read-only, mirroring `GET /providers`."""
    remote = TestClient(app, client=("203.0.113.5", 55055), base_url=_LOOPBACK_BASE_URL)
    response = remote.get("/api/v1/updates/status")
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Confirm required (AB)
# ---------------------------------------------------------------------------


def test_ab_channel_change_requires_confirm_true(client: TestClient):
    response = client.put("/api/v1/updates/channel", json={"channel": "beta", "confirm": False})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "ConfirmationRequired"


def test_ab_download_requires_confirm_true(client: TestClient):
    response = client.post("/api/v1/updates/download", json={"confirm": False})
    assert response.status_code == 422


def test_ab_install_requires_confirm_true(client: TestClient):
    response = client.post(
        "/api/v1/updates/install", json={"confirm": False}, headers={"x-orch-instance-id": "correct-secret"}
    )
    assert response.status_code == 422


def test_channel_change_with_confirm_actually_changes_it(app, client: TestClient, test_key):
    manifest = make_manifest_dict(version="0.5.0", channel="beta")
    app.state.test_source.manifest_bytes = sign_envelope(manifest, private_key=test_key)

    response = client.put("/api/v1/updates/channel", json={"channel": "beta", "confirm": True})
    assert response.status_code == 200

    check = client.post("/api/v1/updates/check", json={}).json()
    assert check["channel"] == "beta"
    assert check["available"] is True


def test_unknown_channel_is_rejected(client: TestClient):
    response = client.put("/api/v1/updates/channel", json={"channel": "nightly", "confirm": True})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UnknownChannel"


# ---------------------------------------------------------------------------
# require_same_instance (AC-adjacent -- M7's control-id mechanism reused)
# ---------------------------------------------------------------------------


def test_install_rejected_without_matching_instance_id(client: TestClient):
    response = client.post("/api/v1/updates/install", json={"confirm": True}, headers={"x-orch-instance-id": "wrong"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "InvalidInstanceId"


def test_install_rejected_with_no_instance_id_header_at_all(client: TestClient):
    response = client.post("/api/v1/updates/install", json={"confirm": True})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "InvalidInstanceId"


def test_install_rejected_when_app_never_had_a_control_id_wired(tmp_path, registry):
    """Mirrors `test_api_system.py`'s equivalent case -- a bare
    `create_app()` that never went through `_cmd_ui`'s startup wiring."""
    bare_app = create_app(registry=registry, orch_home=tmp_path, update_source=FakeUpdateSource())
    client = TestClient(bare_app, client=("127.0.0.1", 55055), base_url=_LOOPBACK_BASE_URL)
    response = client.post("/api/v1/updates/install", json={"confirm": True}, headers={"x-orch-instance-id": "anything"})
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Install requires READY_TO_INSTALL (Y/Z/AA are covered by
# tests/test_active_run_guard.py for the guard itself -- these tests only
# prove the install route is actually WIRED to it).
# ---------------------------------------------------------------------------


def test_install_conflicts_when_nothing_is_staged(client: TestClient):
    response = client.post(
        "/api/v1/updates/install", json={"confirm": True}, headers={"x-orch-instance-id": "correct-secret"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "UpdateNotReadyToInstall"


def test_y_active_orchestration_blocks_install(app, client: TestClient, registry, tmp_path):
    root = tmp_path / "busy-project"
    (root / ".orch" / "state" / "locks").mkdir(parents=True)
    registry.add_project(root, name="busy-project")
    acquire_execution_lock(root / ".orch", run_id="r1", plan_id="p1")

    response = client.post(
        "/api/v1/updates/install", json={"confirm": True}, headers={"x-orch-instance-id": "correct-secret"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ActiveOrchestrationInProgress"


def test_z_stale_dead_lock_does_not_permanently_block_install(app, client: TestClient, registry, tmp_path, monkeypatch):
    root = tmp_path / "crashed-project"
    (root / ".orch" / "state" / "locks").mkdir(parents=True)
    registry.add_project(root, name="crashed-project")
    acquire_execution_lock(root / ".orch", run_id="r1", plan_id="p1")

    import orch.active_run_guard as guard_module
    from orch.process_liveness import ProcessLiveness

    monkeypatch.setattr(guard_module, "check_process_liveness", lambda pid: ProcessLiveness.DEAD)

    # Falls through the active-run guard (dead lock = IDLE) to the NEXT
    # gate, `UpdateNotReadyToInstall` (nothing staged) -- proving the dead
    # lock itself was not what blocked this request.
    response = client.post(
        "/api/v1/updates/install", json={"confirm": True}, headers={"x-orch-instance-id": "correct-secret"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "UpdateNotReadyToInstall"


def test_aa_ambiguous_active_run_state_fails_closed(app, client: TestClient, registry, tmp_path):
    root = tmp_path / "corrupt-lock-project"
    lock_dir = root / ".orch" / "state" / "locks"
    lock_dir.mkdir(parents=True)
    registry.add_project(root, name="corrupt-lock-project")
    (lock_dir / "execution.json").write_text("not valid json {{{", encoding="utf-8")

    response = client.post(
        "/api/v1/updates/install", json={"confirm": True}, headers={"x-orch-instance-id": "correct-secret"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ActiveRunStateAmbiguous"


# ---------------------------------------------------------------------------
# Privacy (AO) -- what the check request actually reveals.
# ---------------------------------------------------------------------------


def test_ao_manifest_fetch_reveals_only_product_platform_channel(app, client: TestClient, test_key):
    manifest = make_manifest_dict(version="0.5.0")
    app.state.test_source.manifest_bytes = sign_envelope(manifest, private_key=test_key)

    response = client.post("/api/v1/updates/check", json={})
    assert response.status_code == 200

    source: FakeUpdateSource = app.state.test_source
    assert len(source.fetch_calls) == 1
    call = source.fetch_calls[0]
    assert set(call.keys()) == {"product", "platform", "channel"}
    assert call["product"] == "orch"


def test_ao_check_response_never_includes_secret_or_key_material(app, client: TestClient, test_key):
    manifest = make_manifest_dict(version="9.9.9")
    app.state.test_source.manifest_bytes = sign_envelope(manifest, private_key=test_key)

    response = client.post("/api/v1/updates/check", json={})
    body = response.text
    assert "BEGIN PRIVATE KEY" not in body
    assert "signature" not in json.loads(body)

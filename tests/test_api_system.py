"""Phase 4B M7 -- API-level tests for `orch.api.routes.system`'s graceful
shutdown route: the shared loopback/Origin/Content-Type trust boundary
(see `tests/test_api_provider_mutations.py`) PLUS the extra per-instance
`control_id` requirement unique to this route.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from orch.api.app import create_app  # noqa: E402
from orch.project_registry import ProjectRegistry  # noqa: E402

_LOOPBACK_BASE_URL = "http://127.0.0.1:8765"


class _FakeUvicornServer:
    def __init__(self) -> None:
        self.should_exit = False


@pytest.fixture
def app(tmp_path):
    registry = ProjectRegistry(tmp_path / "orch-home" / "projects.json")
    application = create_app(registry=registry)
    application.state.instance_control_id = "correct-secret"
    application.state.uvicorn_server = _FakeUvicornServer()
    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app, client=("127.0.0.1", 55055), base_url=_LOOPBACK_BASE_URL)


def test_shutdown_with_correct_instance_id_sets_should_exit(app, client: TestClient):
    response = client.post("/api/v1/system/shutdown", json={"instance_id": "correct-secret"})

    assert response.status_code == 200
    assert response.json()["status"] == "shutting_down"
    assert app.state.uvicorn_server.should_exit is True


def test_shutdown_with_wrong_instance_id_is_refused(app, client: TestClient):
    response = client.post("/api/v1/system/shutdown", json={"instance_id": "guessed-wrong"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "InvalidInstanceId"
    assert app.state.uvicorn_server.should_exit is False


def test_shutdown_when_no_instance_state_is_set_is_refused(tmp_path):
    """A freshly-created app that never went through `_cmd_ui`'s startup
    wiring has no `instance_control_id`/`uvicorn_server` on its state --
    this must fail closed, never crash or accept a lucky guess."""
    registry = ProjectRegistry(tmp_path / "orch-home" / "projects.json")
    bare_app = create_app(registry=registry)
    client = TestClient(bare_app, client=("127.0.0.1", 55055), base_url=_LOOPBACK_BASE_URL)

    response = client.post("/api/v1/system/shutdown", json={"instance_id": "anything"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "InvalidInstanceId"


def test_shutdown_rejected_from_non_loopback_peer(app):
    remote = TestClient(app, client=("203.0.113.5", 55055), base_url=_LOOPBACK_BASE_URL)

    response = remote.post("/api/v1/system/shutdown", json={"instance_id": "correct-secret"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "RemoteClientRejected"
    assert app.state.uvicorn_server.should_exit is False


def test_shutdown_rejected_with_hostile_origin(app):
    client = TestClient(app, client=("127.0.0.1", 55055), base_url=_LOOPBACK_BASE_URL)

    response = client.post(
        "/api/v1/system/shutdown",
        json={"instance_id": "correct-secret"},
        headers={"Origin": "http://evil.example.com"},
    )

    assert response.status_code == 403
    assert app.state.uvicorn_server.should_exit is False

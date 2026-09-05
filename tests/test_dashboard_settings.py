from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from orch.dashboard_settings import describe_settings_status  # noqa: E402
from orch.permissions import OUTSIDE_PROJECT_ROOT_POLICY  # noqa: E402

from tests.api_test_helpers import api_client, project_root, registry  # noqa: E402,F401


def test_describe_settings_status_reflects_real_config_and_host():
    status = describe_settings_status(host="127.0.0.1", port=8765)

    assert status.host == "127.0.0.1"
    assert status.port == 8765
    assert status.is_loopback is True
    # Matches `config/global.yaml`'s documented defaults.
    assert status.subscription_only is True
    assert status.allow_paid_fallback is False
    assert status.on_usage_limit == "wait_and_resume"
    assert status.outside_project_access == OUTSIDE_PROJECT_ROOT_POLICY


def test_describe_settings_status_flags_non_loopback_host():
    status = describe_settings_status(host="0.0.0.0", port=8765)

    assert status.is_loopback is False


def test_settings_route_falls_back_to_defaults_when_app_state_unset(api_client: TestClient):
    """`create_app()` used directly (no `_cmd_ui`) never sets
    `app.state.orch_host`/`orch_port` -- the route must still return real
    defaults, not raise.
    """
    from orch.ui_server import DEFAULT_HOST, DEFAULT_PORT

    response = api_client.get("/api/v1/settings/status")

    assert response.status_code == 200
    body = response.json()
    assert body["host"] == DEFAULT_HOST
    assert body["port"] == DEFAULT_PORT


def test_settings_route_reflects_app_state_when_set(api_client: TestClient):
    api_client.app.state.orch_host = "127.0.0.1"
    api_client.app.state.orch_port = 9999

    response = api_client.get("/api/v1/settings/status")

    assert response.status_code == 200
    assert response.json()["port"] == 9999

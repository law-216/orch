from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

import orch.provider_status as provider_status  # noqa: E402

from tests.api_test_helpers import api_client, project_root, registry  # noqa: E402,F401


def test_providers_route_returns_two_connection_level_entries(api_client: TestClient, monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    response = api_client.get("/api/v1/providers")

    assert response.status_code == 200
    body = response.json()
    assert {c["connection_id"] for c in body} == {"claude-code-cli", "codex-cli"}

    by_id = {c["connection_id"]: c for c in body}
    assert by_id["claude-code-cli"]["roles"] == ["primary_worker"]
    assert set(by_id["codex-cli"]["roles"]) == {"manager", "fallback_worker"}


def test_providers_route_never_reports_usage_numbers(api_client: TestClient, monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    response = api_client.get("/api/v1/providers")

    assert response.status_code == 200
    for entry in response.json():
        assert set(entry.keys()) == {
            "connection_id", "vendor", "connection_type", "display_name", "roles",
            "runtime_supported", "implementation_status", "status", "billing_model",
            "authenticated", "subscription_type", "detail_message",
            "subscription_only", "paid_fallback_allowed",
            "credential_configured", "billing_authorized", "execution_ready",
        }


def test_providers_route_reports_included_plan_billing_for_local_subscription_cli(
    api_client: TestClient, monkeypatch
):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    response = api_client.get("/api/v1/providers")

    assert response.status_code == 200
    assert all(c["billing_model"] == "included_plan" for c in response.json())


def test_providers_route_includes_m5_local_state_fields(api_client: TestClient, monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    response = api_client.get("/api/v1/providers")

    assert response.status_code == 200
    for entry in response.json():
        assert "credential_configured" in entry
        assert "billing_authorized" in entry
        assert "execution_ready" in entry
        # LOCAL_SUBSCRIPTION_CLI connections (the only ones in default
        # config) never carry credential-store-derived state.
        assert entry["credential_configured"] is None
        assert entry["billing_authorized"] is None

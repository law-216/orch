from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

import orch.provider_status as provider_status  # noqa: E402

from tests.api_test_helpers import api_client, project_root, registry  # noqa: E402,F401


def test_providers_route_returns_three_fixed_roles(api_client: TestClient, monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    response = api_client.get("/api/v1/providers")

    assert response.status_code == 200
    body = response.json()
    assert {p["provider_key"] for p in body} == {"openai_manager", "claude", "codex"}
    assert {p["role"] for p in body} == {"Manager", "Primary Worker", "Fallback Worker"}


def test_providers_route_never_reports_usage_numbers(api_client: TestClient, monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    response = api_client.get("/api/v1/providers")

    assert response.status_code == 200
    for entry in response.json():
        assert set(entry.keys()) == {
            "provider_key", "display_name", "role", "status", "authenticated", "subscription_type",
            "detail_message", "shared_account_with", "subscription_only", "paid_fallback_allowed",
        }

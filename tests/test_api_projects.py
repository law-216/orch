from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from orch.project_registry import ProjectRegistry  # noqa: E402

from tests.api_test_helpers import api_client, project_root, register_project, registry  # noqa: E402,F401


def test_list_projects_empty(api_client: TestClient):
    response = api_client.get("/api/v1/projects")
    assert response.status_code == 200
    assert response.json() == []


def test_list_projects_returns_registered_project_without_roadmap(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    response = api_client.get("/api/v1/projects")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["project_id"] == record.project_id
    assert body[0]["name"] == "myproject"
    assert body[0]["roadmap"] is None
    assert body[0]["blockers"] == []


def test_get_project_detail(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)

    response = api_client.get(f"/api/v1/projects/{record.project_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["project_id"] == record.project_id
    assert body["purpose"] == "A temperature converter library."
    assert body["project_type"] == "library"
    assert body["languages"] == ["Python"]
    assert body["roadmaps"] == []


def test_get_project_not_found_returns_envelope(api_client: TestClient):
    response = api_client.get("/api/v1/projects/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "ProjectNotFound"
    assert "does-not-exist" in body["error"]["message"]

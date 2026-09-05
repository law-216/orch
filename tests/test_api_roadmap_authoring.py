from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from pathlib import Path  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from orch.project_registry import ProjectRegistry  # noqa: E402

from tests.api_test_helpers import api_client, project_root, register_project, registry  # noqa: E402,F401


def _valid_roadmap() -> dict:
    return {
        "schema_version": 1,
        "name": "My Roadmap",
        "goal": "Ship it.",
        "stages": [{"id": "foundation", "title": "Foundation", "objective": "Set things up."}],
    }


def test_validate_returns_structured_field_errors(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    resp = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmap/validate",
        json={"roadmap": {"name": "x", "stages": []}},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert any(e["path"] == "goal" for e in body["errors"])
    assert any(e["path"] == "stages" for e in body["errors"])


def test_validate_success_does_not_write_anything(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    resp = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmap/validate", json={"roadmap": _valid_roadmap()}
    )

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert not (project_root / ".orch" / "roadmap.yaml").exists()


def test_save_success_then_refuses_second_save(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    resp = api_client.post(f"/api/v1/projects/{record.project_id}/roadmap/save", json={"roadmap": _valid_roadmap()})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert (project_root / ".orch" / "roadmap.yaml").is_file()

    resp2 = api_client.post(f"/api/v1/projects/{record.project_id}/roadmap/save", json={"roadmap": _valid_roadmap()})
    assert resp2.status_code == 409


def test_save_invalid_roadmap_returns_200_with_errors_not_500(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    resp = api_client.post(f"/api/v1/projects/{record.project_id}/roadmap/save", json={"roadmap": {"name": "x"}})

    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert not (project_root / ".orch" / "roadmap.yaml").exists()


def test_validate_accepts_raw_yaml_text(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)
    yaml_text = (
        "schema_version: 1\nname: My Roadmap\ngoal: Ship it.\n"
        "stages:\n  - id: foundation\n    title: Foundation\n    objective: Set things up.\n"
    )

    resp = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmap/validate", json={"roadmap_yaml": yaml_text}
    )

    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_validate_reports_invalid_yaml_as_structured_error_not_500(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    resp = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmap/validate", json={"roadmap_yaml": "not: valid: yaml: ["}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["errors"][0]["code"] == "invalid_yaml"


def test_draft_status_reflects_saved_roadmap(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    resp = api_client.get(f"/api/v1/projects/{record.project_id}/roadmap/draft")
    assert resp.json() == {"exists": False, "definition": None, "can_save": True}

    api_client.post(f"/api/v1/projects/{record.project_id}/roadmap/save", json={"roadmap": _valid_roadmap()})

    resp = api_client.get(f"/api/v1/projects/{record.project_id}/roadmap/draft")
    body = resp.json()
    assert body["exists"] is True
    assert body["definition"]["name"] == "My Roadmap"
    assert body["can_save"] is False

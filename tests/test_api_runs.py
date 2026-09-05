from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from orch.executor import start_run  # noqa: E402
from orch.project_registry import ProjectRegistry  # noqa: E402

from tests.api_test_helpers import api_client, project_root, register_project, registry  # noqa: E402,F401
from tests.test_executor import PYTHON, _persist_plan  # noqa: E402
from tests.test_run_project_command_executor import _project_command_plan_dict  # noqa: E402


def _pending_approval_run(project_root: Path, registry: ProjectRegistry) -> str:
    """A run paused `WAITING_FOR_APPROVAL` -- reuses the SAME
    `run_project_command`-against-an-unapproved-module fixture already
    proven in `tests/test_run_project_command_executor.py` (a module that
    doesn't resolve inside the project is classified
    `HUMAN_APPROVAL_REQUIRED`, so `start_run` creates a real, paused
    `RunRecord` rather than starting it outright). Returns the `run_id`.
    """
    persisted = _persist_plan(project_root, registry, _project_command_plan_dict((PYTHON, "-m", "os")))
    outcome = start_run(project_root, persisted.plan_id)
    assert outcome.started is True
    assert outcome.run is not None
    assert outcome.run.status.value == "waiting_for_approval"
    return outcome.run.run_id


def test_approve_pending_run(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    run_id = _pending_approval_run(project_root, registry)
    record = registry.find_by_root(project_root)
    assert record is not None

    response = api_client.post(f"/api/v1/projects/{record.project_id}/runs/{run_id}/approve", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["decided"] is True
    assert body["already_decided"] is False
    assert body["refusals"] == []


def test_approve_twice_is_idempotent(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    run_id = _pending_approval_run(project_root, registry)
    record = registry.find_by_root(project_root)
    assert record is not None

    first = api_client.post(f"/api/v1/projects/{record.project_id}/runs/{run_id}/approve", json={})
    second = api_client.post(f"/api/v1/projects/{record.project_id}/runs/{run_id}/approve", json={})

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["already_decided"] is True


def test_reject_pending_run_reports_rollback_evidence(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    run_id = _pending_approval_run(project_root, registry)
    record = registry.find_by_root(project_root)
    assert record is not None

    response = api_client.post(
        f"/api/v1/projects/{record.project_id}/runs/{run_id}/reject", json={"note": "not needed"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["decided"] is True
    assert body["run_status"] == "cancelled"
    assert "rolled_back_paths" in body
    assert "manual_attention_paths" in body


def test_approve_after_reject_is_refused(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    run_id = _pending_approval_run(project_root, registry)
    record = registry.find_by_root(project_root)
    assert record is not None

    api_client.post(f"/api/v1/projects/{record.project_id}/runs/{run_id}/reject", json={})
    response = api_client.post(f"/api/v1/projects/{record.project_id}/runs/{run_id}/approve", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["decided"] is False
    assert body["already_decided"] is False
    assert any(r["code"] == "not_waiting_for_approval" for r in body["refusals"])


def test_approve_unknown_run_returns_refusal_not_500(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    response = api_client.post(f"/api/v1/projects/{record.project_id}/runs/does-not-exist/approve", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["decided"] is False
    assert any(r["code"] == "run_not_found" for r in body["refusals"])

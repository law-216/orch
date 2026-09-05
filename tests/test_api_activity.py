from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from orch.project_registry import ProjectRegistry  # noqa: E402
from orch.roadmap_orchestrator import start_roadmap_run  # noqa: E402

from tests.api_test_helpers import api_client, project_root, register_project, registry  # noqa: E402,F401
from tests.test_roadmap_orchestrator import (  # noqa: E402
    _ReadOnlyPlanAnalyzer,
    _ScriptedStageManager,
    _stage_delegate,
    _stage_success,
    _write_roadmap,
)


def _single_stage_roadmap(root: Path) -> None:
    _write_roadmap(root, [{"id": "verification", "title": "Verification", "objective": "Verify everything works."}])


def _complete_a_run(project_root: Path):
    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="done")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()
    return start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])


def test_activity_empty_when_no_projects_have_runs(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    register_project(project_root, registry)

    response = api_client.get("/api/v1/activity")

    assert response.status_code == 200
    assert response.json() == []


def test_activity_aggregates_across_projects(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry, tmp_path: Path
):
    record_a = register_project(project_root, registry)
    _single_stage_roadmap(project_root)
    state_a = _complete_a_run(project_root)

    other_root = tmp_path / "project-b"
    other_root.mkdir()
    record_b = register_project(other_root, registry)
    _single_stage_roadmap(other_root)
    state_b = _complete_a_run(other_root)

    response = api_client.get("/api/v1/activity")

    assert response.status_code == 200
    entries = response.json()
    project_ids = {e["project_id"] for e in entries}
    assert project_ids == {record_a.project_id, record_b.project_id}
    roadmap_run_ids = {e["roadmap_run_id"] for e in entries}
    assert roadmap_run_ids == {state_a.roadmap_run_id, state_b.roadmap_run_id}
    # Newest-first ordering.
    timestamps = [e["at"] for e in entries]
    assert timestamps == sorted(timestamps, reverse=True)


def test_activity_project_id_filter(api_client: TestClient, project_root: Path, registry: ProjectRegistry, tmp_path: Path):
    record_a = register_project(project_root, registry)
    _single_stage_roadmap(project_root)
    _complete_a_run(project_root)

    other_root = tmp_path / "project-b"
    other_root.mkdir()
    register_project(other_root, registry)
    _single_stage_roadmap(other_root)
    _complete_a_run(other_root)

    response = api_client.get("/api/v1/activity", params={"project_id": record_a.project_id})

    assert response.status_code == 200
    entries = response.json()
    assert entries
    assert {e["project_id"] for e in entries} == {record_a.project_id}


def test_activity_event_type_filter(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    register_project(project_root, registry)
    _single_stage_roadmap(project_root)
    _complete_a_run(project_root)

    all_entries = api_client.get("/api/v1/activity").json()
    assert len(all_entries) > 1
    target_type = all_entries[-1]["event_type"]

    response = api_client.get("/api/v1/activity", params={"event_type": target_type})

    assert response.status_code == 200
    filtered = response.json()
    assert filtered
    assert all(e["event_type"] == target_type for e in filtered)


def test_activity_limit_is_clamped_and_hard_capped(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    register_project(project_root, registry)
    _single_stage_roadmap(project_root)
    _complete_a_run(project_root)

    response = api_client.get("/api/v1/activity", params={"limit": 1})
    assert response.status_code == 200
    assert len(response.json()) == 1

    too_high = api_client.get("/api/v1/activity", params={"limit": 9999})
    assert too_high.status_code == 422  # FastAPI's own Query(le=...) validation.


def test_activity_uses_only_the_most_recent_roadmap_run_per_project(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    """See `orch.activity.describe_global_activity`'s docstring: a global
    feed considers only a project's MOST RECENTLY UPDATED roadmap run, not
    its full run history.
    """
    register_project(project_root, registry)
    _single_stage_roadmap(project_root)
    first_state = _complete_a_run(project_root)
    second_state = _complete_a_run(project_root)
    assert first_state.roadmap_run_id != second_state.roadmap_run_id

    response = api_client.get("/api/v1/activity")

    assert response.status_code == 200
    roadmap_run_ids = {e["roadmap_run_id"] for e in response.json()}
    assert roadmap_run_ids == {second_state.roadmap_run_id}


def test_activity_skips_project_that_fails_to_load(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    """A moved/deleted/uninitialized registered project must not break the
    whole feed -- mirrors the same principle already established for
    `GET /projects` (see `tests/test_project_registry.py`).
    """
    record = register_project(project_root, registry)
    import shutil

    shutil.rmtree(project_root / ".orch")

    response = api_client.get("/api/v1/activity")

    assert response.status_code == 200
    assert response.json() == []
    assert registry.find_by_id(record.project_id) is not None  # still registered, just unusable

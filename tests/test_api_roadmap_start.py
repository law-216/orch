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


def test_start_requires_confirm_auto_reload_off_field(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    response = api_client.post(f"/api/v1/projects/{record.project_id}/roadmaps/start", json={})

    assert response.status_code == 422


def test_start_rejected_without_roadmap_yaml(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)
    # Deliberately no `_single_stage_roadmap` call -- no `.orch/roadmap.yaml`.

    response = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/start", json={"confirm_auto_reload_off": True}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "RoadmapCannotBeStarted"


def test_start_rejected_when_a_run_already_exists(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="done")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status.value == "project_complete"

    response = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/start", json={"confirm_auto_reload_off": True}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "RoadmapCannotBeStarted"


def test_project_detail_and_summary_expose_can_start_roadmap(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    detail = api_client.get(f"/api/v1/projects/{record.project_id}").json()
    assert detail["can_start_roadmap"] is True

    summaries = api_client.get("/api/v1/projects").json()
    assert next(p for p in summaries if p["project_id"] == record.project_id)["can_start_roadmap"] is True

    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="done")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()
    start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])

    detail_after = api_client.get(f"/api/v1/projects/{record.project_id}").json()
    assert detail_after["can_start_roadmap"] is False


def test_project_without_roadmap_yaml_cannot_start(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)

    detail = api_client.get(f"/api/v1/projects/{record.project_id}").json()
    assert detail["can_start_roadmap"] is False


def test_start_happy_path_via_api(api_client: TestClient, project_root: Path, registry: ProjectRegistry, monkeypatch):
    """Exercises the route itself (not just the domain function) end to
    end, with a scripted manager/worker so no real provider is ever
    invoked -- mirrors `tests/test_api_roadmaps.py`'s existing pattern.
    """
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="done")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()

    import orch.api.routes.roadmaps as roadmaps_route

    monkeypatch.setattr(
        roadmaps_route,
        "start_roadmap_run",
        lambda root, **kwargs: start_roadmap_run(
            root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[],
            human_auto_reload_confirmed_off=kwargs.get("human_auto_reload_confirmed_off", False),
        ),
    )

    response = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/start", json={"confirm_auto_reload_off": True}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "project_complete"

    # A second start attempt is now correctly rejected.
    second = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/start", json={"confirm_auto_reload_off": True}
    )
    assert second.status_code == 422

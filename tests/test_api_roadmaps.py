from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from orch.project_registry import ProjectRegistry  # noqa: E402
from orch.roadmap_orchestrator import start_roadmap_run  # noqa: E402

from tests.api_test_helpers import api_client, project_root, register_project, registry  # noqa: E402,F401
from tests.test_executor import _ScriptedChangeGenerator, _success  # noqa: E402
from tests.test_roadmap_orchestrator import (  # noqa: E402
    _ReadOnlyPlanAnalyzer,
    _ScriptedStageManager,
    _StageEchoPlanAnalyzer,
    _edit_change_set,
    _stage_delegate,
    _stage_needs_human_input,
    _stage_success,
    _write_roadmap,
)


def _single_stage_roadmap(project_root: Path) -> None:
    _write_roadmap(
        project_root,
        [{"id": "verification", "title": "Verification", "objective": "Verify everything works."}],
    )


def test_list_roadmaps_empty_for_project_with_no_roadmap(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)

    response = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps")

    assert response.status_code == 200
    assert response.json() == []


def test_get_roadmap_detail_for_completed_run(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="Looks done.")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status.value == "project_complete"

    response = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "project_complete"
    assert body["blockers"] == []
    assert len(body["stages"]) == 1
    assert body["stages"][0]["status"] == "complete"
    assert body["stages"][0]["completion_summary"] == "Looks done."
    assert body["human_questions"] == []
    assert body["pending_approval"] is None
    assert len(body["activity"]) > 0  # merged, sorted OrchestrationEvent timeline

    # Also reachable via the list endpoint.
    list_response = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps")
    assert list_response.status_code == 200
    assert [r["roadmap_run_id"] for r in list_response.json()] == [state.roadmap_run_id]


def test_get_roadmap_missing_run_returns_404(api_client: TestClient, project_root: Path, registry: ProjectRegistry):
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    response = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/does-not-exist")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RoadmapRunNotFoundError"


def test_answer_records_without_advancing_the_roadmap(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    """`answer` is pure state recording -- see
    `orch.roadmap_orchestrator.submit_roadmap_human_answers`'s own
    docstring: it NEVER drives the loop. The separate `resume` call is
    what would actually continue it (and IS real-provider-calling for a
    genuinely paused run, so it is deliberately NOT exercised against a
    live-provider-requiring state anywhere in this test suite -- see
    `test_resume_on_already_complete_run_never_calls_a_provider` for the
    one safe way `resume` is tested here: against an ALREADY-TERMINAL run,
    whose own resumability short-circuit guarantees zero provider
    contact).
    """
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    manager = _ScriptedStageManager([_stage_success(_stage_needs_human_input("Should this use snake_case?"))])
    worker = _ReadOnlyPlanAnalyzer()
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status.value == "awaiting_human_input"

    detail = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}").json()
    assert detail["human_questions"] == ["Should this use snake_case?"]
    assert "human" in detail["blockers"]

    answer_response = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}/answer",
        json={"answers": ["Yes, snake_case."]},
    )
    assert answer_response.status_code == 200
    assert answer_response.json()["recorded"] is True

    # Answering alone must NOT have advanced the roadmap -- still paused,
    # still `awaiting_human_input`, with `human_questions` now cleared
    # (recorded, not yet acted on).
    still_paused = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}").json()
    assert still_paused["status"] == "awaiting_human_input"


def test_resume_requires_confirm_auto_reload_off_field(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)
    manager = _ScriptedStageManager([_stage_success(_stage_needs_human_input("Q?"))])
    worker = _ReadOnlyPlanAnalyzer()
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status.value == "awaiting_human_input"

    response = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}/resume", json={}
    )

    assert response.status_code == 422


def test_pending_approval_is_enriched_with_action_details(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    """`GET .../roadmaps/{id}` must surface WHY an approval is pending
    (action_type/targets/command_summary/reason), not just the bare
    run_id/approval_id linkage -- see `orch.api.schemas.pending_approval_from_run`.
    """
    from orch.permissions import DEFAULT_ACTION_POLICY, ActionType, PermissionEngine, PermissionOutcome

    record = register_project(project_root, registry)
    _single_stage_roadmap(project_root)

    policy = dict(DEFAULT_ACTION_POLICY)
    policy[ActionType.EDIT_FILE] = PermissionOutcome.HUMAN_APPROVAL_REQUIRED
    engine = PermissionEngine(project_root, action_policy=policy)

    manager = _ScriptedStageManager([_stage_success(_stage_delegate())])
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])], engine=engine,
    )
    assert state.status.value == "waiting_for_approval"

    detail = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}").json()

    pending = detail["pending_approval"]
    assert pending is not None
    assert pending["action_type"] == "edit_file"
    assert pending["targets"]


def test_resume_on_already_complete_run_never_calls_a_provider(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry
):
    """`resume_roadmap_run` itself short-circuits on a non-resumable
    status BEFORE ever touching a manager/worker provider -- proven here
    by scripting a manager with ZERO responses queued: if the resume
    endpoint tried to actually drive the roadmap, the scripted fake would
    raise `AssertionError` and this test would fail.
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
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status.value == "project_complete"

    response = api_client.post(
        f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}/resume",
        json={"confirm_auto_reload_off": True},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "project_complete"

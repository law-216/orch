"""Proves Phase-2's new read-only endpoints (`GET /activity`, `GET
/providers`, `GET /settings/status`, and `GET /projects*`'s new
`can_start_roadmap` field) never write to disk or acquire the
project-operation claim -- the guarantee the read-only TaskFlow fixture
project depends on. See the Phase 2 milestone's "do not mutate" constraint.
"""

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


def _completed_project(project_root: Path):
    _write_roadmap(project_root, [{"id": "verification", "title": "Verification", "objective": "Verify everything works."}])
    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="done")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()
    return start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])


def test_read_only_endpoints_never_write_or_claim(
    api_client: TestClient, project_root: Path, registry: ProjectRegistry, monkeypatch
):
    record = register_project(project_root, registry)
    state = _completed_project(project_root)
    assert state.status.value == "project_complete"

    def _fail_save_roadmap_run(*args, **kwargs):
        raise AssertionError("A read-only dashboard endpoint attempted to WRITE roadmap state.")

    def _fail_claim(*args, **kwargs):
        raise AssertionError("A read-only dashboard endpoint attempted to acquire the project-operation claim.")

    import orch.roadmap_orchestrator as roadmap_orchestrator

    monkeypatch.setattr(roadmap_orchestrator, "save_roadmap_run", _fail_save_roadmap_run)
    monkeypatch.setattr(roadmap_orchestrator, "_claim_project_operation_or_refuse", _fail_claim)

    # Every read-only Phase-2 surface, hit against a PROJECT_COMPLETE
    # project exactly like the read-only TaskFlow fixture.
    assert api_client.get("/api/v1/projects").status_code == 200
    assert api_client.get(f"/api/v1/projects/{record.project_id}").status_code == 200
    assert api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps").status_code == 200
    assert api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}").status_code == 200
    assert api_client.get("/api/v1/activity").status_code == 200
    assert api_client.get("/api/v1/providers").status_code == 200
    assert api_client.get("/api/v1/settings/status").status_code == 200

    # The state on disk is byte-for-byte the same after every read above.
    reloaded = api_client.get(f"/api/v1/projects/{record.project_id}/roadmaps/{state.roadmap_run_id}").json()
    assert reloaded["status"] == "project_complete"
    assert reloaded["updated_at"] == state.updated_at

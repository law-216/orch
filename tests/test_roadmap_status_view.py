"""Tests for `orch.roadmap_orchestrator.StageView`/`RoadmapRunView`'s
structured status fields -- see this milestone's "ROADMAP STRUCTURED
STATUS FOR FUTURE GUI".
"""

from __future__ import annotations

from pathlib import Path

from orch.cli import _render_roadmap_status
from orch.project_registry import ProjectRegistry
from orch.roadmap_orchestrator import describe_roadmap_run, start_roadmap_run
from orch.roadmap_state import RoadmapStatus

from tests.test_executor import _initialize, project_root, registry  # noqa: F401
from tests.test_roadmap_orchestrator import (
    _ReadOnlyPlanAnalyzer,
    _ScriptedStageManager,
    _stage_delegate,
    _stage_success,
    _write_roadmap,
)


def _single_stage_roadmap(project_root: Path) -> None:
    _write_roadmap(project_root, [{"id": "verification", "title": "Verification", "objective": "Verify everything works."}])


def test_blockers_empty_while_running_toward_completion(project_root: Path, registry: ProjectRegistry):
    from orch.stage_decision import StageManagerDecision, StageManagerDecisionType

    _initialize(project_root, registry)
    _single_stage_roadmap(project_root)
    manager = _ScriptedStageManager(
        [_stage_success(_stage_delegate()), _stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="done"))]
    )
    worker = _ReadOnlyPlanAnalyzer()
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status == RoadmapStatus.PROJECT_COMPLETE

    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    assert view.blockers == ()
    assert view.stages[0].evidence_progress in ("new_evidence", "no_progress")


def test_convergence_blocked_view_reports_convergence_blocker(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _single_stage_roadmap(project_root)
    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate("t1", "Verify everything")),
            _stage_success(_stage_delegate("t2", "verify everything.")),
            _stage_success(_stage_delegate("t3", "Verify everything  ")),
            _stage_success(_stage_delegate("t4", "VERIFY EVERYTHING!")),
            _stage_success(_stage_delegate("t5", "verify everything?")),
        ]
    )
    worker = _ReadOnlyPlanAnalyzer()
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[])
    assert state.status == RoadmapStatus.STAGE_BLOCKED_CONVERGENCE

    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    assert view.blockers == ("convergence",)
    assert view.stages[0].evidence_progress == "convergence_blocked"

    rendered = _render_roadmap_status(view)
    assert "convergence" in rendered
    assert "Evidence: convergence_blocked" in rendered

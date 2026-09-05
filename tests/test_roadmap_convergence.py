"""Roadmap-level convergence blocking: `orch.orchestration_session.OrchestrationStatus.CONVERGENCE_BLOCKED`
must propagate to `orch.roadmap_state.StageStatus.BLOCKED_CONVERGENCE` /
`RoadmapStatus.STAGE_BLOCKED_CONVERGENCE`, kept distinct from the
capability-block statuses -- see `orch.roadmap_orchestrator._advance_stage`.
"""

from __future__ import annotations

from pathlib import Path

from orch.project_registry import ProjectRegistry
from orch.roadmap_orchestrator import start_roadmap_run
from orch.roadmap_state import RoadmapStatus, StageStatus, load_roadmap_run

from tests.test_executor import _initialize, project_root, registry  # noqa: F401 -- reused pytest fixtures
from tests.test_roadmap_orchestrator import (
    _ScriptedStageManager,
    _ReadOnlyPlanAnalyzer,
    _stage_delegate,
    _stage_success,
    _write_roadmap,
)


def _single_stage_roadmap(project_root: Path) -> None:
    _write_roadmap(
        project_root,
        [{"id": "verification", "title": "Verification", "objective": "Verify everything works."}],
        name="TaskFlow",
        goal="Build TaskFlow.",
    )


def test_convergence_block_propagates_to_stage_and_roadmap_status(project_root: Path, registry: ProjectRegistry):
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

    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[],
    )

    assert state.status == RoadmapStatus.STAGE_BLOCKED_CONVERGENCE
    assert state.stages[0].status == StageStatus.BLOCKED_CONVERGENCE

    # Durable across reload -- no in-memory-only state.
    reloaded = load_roadmap_run(
        (project_root / ".orch"), state.roadmap_run_id
    )
    assert reloaded.status == RoadmapStatus.STAGE_BLOCKED_CONVERGENCE
    assert reloaded.stages[0].status == StageStatus.BLOCKED_CONVERGENCE

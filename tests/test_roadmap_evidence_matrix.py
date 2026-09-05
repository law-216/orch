from __future__ import annotations

from pathlib import Path

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.project_registry import ProjectRegistry
from orch.roadmap_evidence import build_roadmap_evidence_matrix
from orch.roadmap_orchestrator import start_roadmap_run
from orch.roadmap_state import RoadmapRunState, StageRunRecord, StageStatus
from orch.stage_decision import AcceptanceCriterionClaim, StageManagerDecision, StageManagerDecisionType
from orch.stage_evidence import AcceptanceCriterionEvidence, StageEvidenceSummary, VerificationStatus

from tests.test_executor import (
    _initialize,
    _real_test_content,
    _ScriptedChangeGenerator,
    _success,
    project_root,  # noqa: F401
    registry,  # noqa: F401
)
from tests.test_roadmap_orchestrator import (
    _RoutingManager,
    _StageEchoPlanAnalyzer,
    _ScriptedStageManager,
    _stage_delegate,
    _stage_success,
    _two_stage_roadmap,
)


def _minimal_state(stages: tuple[StageRunRecord, ...]) -> RoadmapRunState:
    return RoadmapRunState(
        roadmap_run_id="r1", schema_version=1, project_name="p", project_root="/p", roadmap_name="n",
        roadmap_fingerprint="f", original_goal="g", status=None, current_stage_index=0,
        max_stage_iterations=10, max_total_iterations=100, total_iterations_used=0, stages=stages,
    )


def test_matrix_skips_incomplete_and_evidence_less_stages():
    stages = (
        StageRunRecord(stage_id="s1", title="S1", status=StageStatus.ACTIVE),
        StageRunRecord(stage_id="s2", title="S2", status=StageStatus.COMPLETE),  # no evidence_summary
    )
    matrix = build_roadmap_evidence_matrix(_minimal_state(stages))
    assert matrix.entries == ()


def test_matrix_includes_complete_stage_with_evidence():
    summary = StageEvidenceSummary(
        stage_id="s1", title="S1", completed_at="t0", files_changed=("a.py",), tests_executed=("5 passed",),
        acceptance_criteria_evidence=(
            AcceptanceCriterionEvidence(criterion="c1", verification_status=VerificationStatus.VERIFIED),
        ),
    )
    stages = (StageRunRecord(stage_id="s1", title="S1", status=StageStatus.COMPLETE, evidence_summary=summary),)
    matrix = build_roadmap_evidence_matrix(_minimal_state(stages))
    assert len(matrix.entries) == 1
    assert matrix.total_verified == 1
    assert "a.py" in matrix.entries[0].render_line()
    assert "5 passed" in matrix.entries[0].render_line()


def test_final_stage_manager_receives_prior_stage_evidence_digest(project_root: Path, registry: ProjectRegistry):
    """A LATER stage's goal prompt context includes the earlier stage's
    structured evidence digest (acceptance-criteria counts, files changed)
    -- not just its free-text completion summary -- see this milestone's
    "FINAL VERIFICATION SHOULD REUSE PRIOR EVIDENCE".
    """
    _initialize(project_root, registry)
    _two_stage_roadmap(project_root)

    def _edit_change_set() -> ChangeSet:
        return ChangeSet(
            step_id="s2",
            changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
        )

    stage1_manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(
                StageManagerDecision(
                    decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="stage 1 done",
                    acceptance_criteria_evidence=(
                        AcceptanceCriterionClaim(criterion="Tests exist", evidence_refs=["tests/test_converter.py"]),
                    ),
                )
            ),
        ]
    )
    stage2_manager = _ScriptedStageManager([_stage_success(StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary="stage 2 done"))])

    worker = _StageEchoPlanAnalyzer()
    start_roadmap_run(
        project_root, manager=_RoutingManager([stage1_manager, stage2_manager]), worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    stage2_goal_request = stage2_manager.goal_requests[0]
    assert len(stage2_goal_request.prior_stage_summaries) == 1
    digest = stage2_goal_request.prior_stage_summaries[0]
    assert "stage 1 done" in digest
    assert "VERIFIED" in digest
    assert "tests/test_converter.py" in digest

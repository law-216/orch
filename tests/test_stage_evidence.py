from __future__ import annotations

from pathlib import Path

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.orchestration_evidence import CommandEvidence, OrchestrationEvidence, RunEvidence
from orch.project_registry import ProjectRegistry
from orch.roadmap_orchestrator import start_roadmap_run
from orch.roadmap_state import StageStatus, load_roadmap_run
from orch.stage_decision import AcceptanceCriterionClaim, StageManagerDecision, StageManagerDecisionType
from orch.stage_evidence import VerificationStatus, evaluate_acceptance_criteria

from tests.test_executor import (
    _initialize,
    _real_test_content,
    _ScriptedChangeGenerator,
    _success,
    project_root,  # noqa: F401
    registry,  # noqa: F401
)
from tests.test_roadmap_orchestrator import (
    _StageEchoPlanAnalyzer,
    _ScriptedStageManager,
    _stage_delegate,
    _stage_success,
    _write_roadmap,
)


# ---------------------------------------------------------------------------
# Unit: deterministic evidence-ref resolution.
# ---------------------------------------------------------------------------


def _evidence_with_run(run_id: str, file_path: str, argv: tuple[str, ...]) -> OrchestrationEvidence:
    from orch.orchestration_evidence import FileChangeEvidence

    return OrchestrationEvidence(
        runs=(
            RunEvidence(
                run_id=run_id, plan_id="p1", task_id="t1", status="succeeded",
                file_changes=(
                    FileChangeEvidence(
                        relative_path=file_path, operation="edit", pre_change_hash="a", after_hash="b",
                        content_changed=True, application_status="applied", rollback_status="not_applicable",
                    ),
                ),
                commands=(CommandEvidence(argv=argv, cwd=".", return_code=0, timed_out=False, stdout_summary="", stderr_summary=""),),
            ),
        ),
    )


def test_all_refs_resolve_is_verified():
    evidence = _evidence_with_run("run1", "tests/test_x.py", ("pytest", "-q"))
    claims = (AcceptanceCriterionClaim(criterion="Tests pass", evidence_refs=["run1", "tests/test_x.py"]),)
    result = evaluate_acceptance_criteria(claims, evidence)
    assert result[0].verification_status == VerificationStatus.VERIFIED


def test_some_refs_resolve_is_partially_verified():
    evidence = _evidence_with_run("run1", "tests/test_x.py", ("pytest", "-q"))
    claims = (AcceptanceCriterionClaim(criterion="Tests pass", evidence_refs=["run1", "nonexistent_ref"]),)
    result = evaluate_acceptance_criteria(claims, evidence)
    assert result[0].verification_status == VerificationStatus.PARTIALLY_VERIFIED


def test_no_refs_resolve_is_unverified():
    evidence = _evidence_with_run("run1", "tests/test_x.py", ("pytest", "-q"))
    claims = (AcceptanceCriterionClaim(criterion="Tests pass", evidence_refs=["totally_made_up"]),)
    result = evaluate_acceptance_criteria(claims, evidence)
    assert result[0].verification_status == VerificationStatus.UNVERIFIED


def test_no_evidence_refs_given_is_unverified():
    evidence = _evidence_with_run("run1", "tests/test_x.py", ("pytest", "-q"))
    claims = (AcceptanceCriterionClaim(criterion="Tests pass, trust me", evidence_refs=()),)
    result = evaluate_acceptance_criteria(claims, evidence)
    assert result[0].verification_status == VerificationStatus.UNVERIFIED


# ---------------------------------------------------------------------------
# Integration: StageEvidenceSummary attached on real stage completion,
# persists across reload.
# ---------------------------------------------------------------------------


def test_stage_completion_attaches_evidence_summary_with_verified_criterion(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(
        project_root,
        [{"id": "foundation", "title": "Foundation", "objective": "Add real converter tests.",
          "acceptance_criteria": ["Real tests exist and pass."]}],
    )

    def _edit_change_set() -> ChangeSet:
        return ChangeSet(
            step_id="s2",
            changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
        )

    worker = _StageEchoPlanAnalyzer()
    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(
                StageManagerDecision(
                    decision_type=StageManagerDecisionType.STAGE_COMPLETE,
                    summary="Real tests added.",
                    acceptance_criteria_evidence=(
                        AcceptanceCriterionClaim(
                            criterion="Real tests exist and pass.", evidence_refs=["tests/test_converter.py"]
                        ),
                    ),
                )
            ),
        ]
    )

    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert state.stages[0].status == StageStatus.COMPLETE
    evidence_summary = state.stages[0].evidence_summary
    assert evidence_summary is not None
    assert "tests/test_converter.py" in evidence_summary.files_changed
    assert evidence_summary.verified_count == 1
    assert evidence_summary.acceptance_criteria_evidence[0].verification_status == VerificationStatus.VERIFIED

    # Durable across reload.
    reloaded = load_roadmap_run(project_root / ".orch", state.roadmap_run_id)
    assert reloaded.stages[0].evidence_summary is not None
    assert reloaded.stages[0].evidence_summary.verified_count == 1


def test_stage_completion_with_unverified_claim(project_root: Path, registry: ProjectRegistry):
    """A manager claiming a criterion is met with a made-up evidence ref is
    NEVER trusted -- Orch marks it UNVERIFIED, not VERIFIED, since the
    freeform claim alone is not proof (see this milestone's "do not rely
    only on a freeform AI statement saying verified").
    """
    _initialize(project_root, registry)
    _write_roadmap(
        project_root,
        [{"id": "foundation", "title": "Foundation", "objective": "Add real converter tests."}],
    )

    def _edit_change_set() -> ChangeSet:
        return ChangeSet(
            step_id="s2",
            changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
        )

    worker = _StageEchoPlanAnalyzer()
    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(
                StageManagerDecision(
                    decision_type=StageManagerDecisionType.STAGE_COMPLETE,
                    summary="Done.",
                    acceptance_criteria_evidence=(
                        AcceptanceCriterionClaim(criterion="Everything works", evidence_refs=["nonexistent_file.py"]),
                    ),
                )
            ),
        ]
    )

    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    evidence_summary = state.stages[0].evidence_summary
    assert evidence_summary is not None
    assert evidence_summary.unverified_count == 1
    assert evidence_summary.verified_count == 0

from __future__ import annotations

from orch.orchestration_evidence import build_orchestration_evidence
from orch.orchestration_session import (
    IterationRecord,
    IterationStage,
    OrchestrationStatus,
    PersistedPlanQuestion,
    new_orchestration_session,
)
from orch.project_profile import HumanAnswer
from orch.question_classification import QuestionClassification
from orch.run_model import (
    CommandResult,
    FileApplicationStatus,
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    RunStepState,
    StepStatus,
)
from orch.snapshot_fingerprint import SnapshotFingerprint


def _fingerprint() -> SnapshotFingerprint:
    return SnapshotFingerprint(tree_digest="a" * 64, profile_digest="b" * 64, coverage_complete=True)


def _run(run_id: str, *, steps: tuple[RunStepState, ...]) -> RunRecord:
    return RunRecord(
        run_id=run_id, schema_version=1, plan_id="p1", project_name="proj", project_root="/proj",
        goal="goal", created_at="t0", started_at="t0", completed_at="t1", status=RunStatus.SUCCEEDED,
        steps=steps, current_step_id=None, fingerprint_at_start=_fingerprint(), pause_fingerprint=None,
        approval_requests=(), error_message="",
    )


def _session_with_iterations(iterations, *, plan_questions=(), human_answers=(), manager_decisions=()):
    session = new_orchestration_session(project_name="proj", project_root="/proj", original_goal="goal")
    import dataclasses

    return dataclasses.replace(
        session, iterations=tuple(iterations), plan_questions=tuple(plan_questions),
        human_answers=tuple(human_answers), manager_decisions=tuple(manager_decisions),
        run_ids=tuple(i.run_id for i in iterations if i.run_id is not None),
    )


def test_build_from_session_with_no_runs_yet():
    session = _session_with_iterations([])
    evidence = build_orchestration_evidence(session, runs={})
    assert evidence.runs == ()
    assert evidence.rollback.complete is True
    assert evidence.worker_questions == ()


def test_file_change_and_command_evidence_assembled_from_run():
    file_change = FileChangeRecord(
        relative_path="src/a.py", operation="edit", pre_change_hash="h1", after_hash="h1",
        application_status=FileApplicationStatus.APPLIED, rollback_status=RollbackStatus.NOT_APPLICABLE,
        content_changed=False,
    )
    command_result = CommandResult(
        argv=("pytest", "-q"), cwd=".", return_code=0, started_at="t0", completed_at="t1",
        stdout="23 passed in 0.1s\n", stderr="",
    )
    step = RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(file_change,), command_result=command_result)
    run = _run("run1", steps=(step,))
    iteration = IterationRecord(iteration_number=1, stage=IterationStage.RUN_TERMINAL, task_id="t1", run_id="run1")
    session = _session_with_iterations([iteration])

    evidence = build_orchestration_evidence(session, runs={"run1": run})

    assert len(evidence.runs) == 1
    run_evidence = evidence.runs[0]
    assert run_evidence.task_id == "t1"
    fc = run_evidence.file_changes[0]
    assert fc.content_changed is False
    assert "NO substantive content change" in fc.render_line()
    cmd = run_evidence.commands[0]
    assert cmd.test_result is not None
    assert cmd.test_result.passed == 23
    assert len(evidence.test_results) == 1


def test_incomplete_rollback_is_surfaced():
    file_change = FileChangeRecord(
        relative_path="src/b.py", operation="edit", pre_change_hash="h1", after_hash="h2",
        application_status=FileApplicationStatus.APPLIED, rollback_status=RollbackStatus.FAILED, content_changed=True,
    )
    step = RunStepState(step_id="s1", status=StepStatus.FAILED, file_changes=(file_change,))
    run = _run("run1", steps=(step,))
    iteration = IterationRecord(iteration_number=1, stage=IterationStage.RUN_TERMINAL, task_id="t1", run_id="run1")
    session = _session_with_iterations([iteration])

    evidence = build_orchestration_evidence(session, runs={"run1": run})

    assert evidence.rollback.complete is False
    assert evidence.rollback.affected_paths == ("src/b.py",)
    assert "src/b.py" in evidence.rollback.failure_reason


def test_complete_rollback_when_no_failed_rollback_status():
    file_change = FileChangeRecord(
        relative_path="src/c.py", operation="edit", pre_change_hash="h1", after_hash="h2",
        application_status=FileApplicationStatus.APPLIED, rollback_status=RollbackStatus.NOT_APPLICABLE, content_changed=True,
    )
    step = RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(file_change,))
    run = _run("run1", steps=(step,))
    iteration = IterationRecord(iteration_number=1, stage=IterationStage.RUN_TERMINAL, task_id="t1", run_id="run1")
    session = _session_with_iterations([iteration])

    evidence = build_orchestration_evidence(session, runs={"run1": run})
    assert evidence.rollback.complete is True


def test_worker_questions_and_human_answers_included():
    question = PersistedPlanQuestion(
        question_id="q1", text="Snake case?", classification=QuestionClassification.ROUTINE_IMPLEMENTATION,
        task_id="t1", plan_id="p1", iteration=1, created_at="t0", resolved=True,
        resolution_source="orch_conservative_default",
    )
    answer = HumanAnswer(question="Deploy now?", answer="No", skipped=False, answered_at="t0")
    session = _session_with_iterations([], plan_questions=[question], human_answers=[answer])

    evidence = build_orchestration_evidence(session, runs={})

    assert evidence.worker_questions == (question,)
    assert evidence.human_answers == (answer,)


def test_execution_refusals_and_unsupported_action_types_surfaced():
    iteration = IterationRecord(
        iteration_number=1, stage=IterationStage.RUN_STARTED, task_id="t1",
        execution_refusal_reasons=("Unsupported action type",), unsupported_action_types=("run_command",),
    )
    session = _session_with_iterations([iteration])
    evidence = build_orchestration_evidence(session, runs={})
    assert evidence.execution_refusals == ("Unsupported action type",)
    assert evidence.unsupported_action_types == ("run_command",)


# ---------------------------------------------------------------------------
# Fingerprint payload: bounded, excludes IDs/timestamps.
# ---------------------------------------------------------------------------


def test_fingerprint_payload_excludes_run_and_plan_ids():
    file_change = FileChangeRecord(
        relative_path="src/a.py", operation="edit", pre_change_hash="h1", after_hash="h2",
        application_status=FileApplicationStatus.APPLIED, rollback_status=RollbackStatus.NOT_APPLICABLE, content_changed=True,
    )
    step = RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(file_change,))
    run_a = _run("run-a", steps=(step,))
    run_b = _run("run-b", steps=(step,))
    iteration_a = IterationRecord(iteration_number=1, stage=IterationStage.RUN_TERMINAL, task_id="t1", run_id="run-a")
    iteration_b = IterationRecord(iteration_number=1, stage=IterationStage.RUN_TERMINAL, task_id="t1", run_id="run-b")

    evidence_a = build_orchestration_evidence(_session_with_iterations([iteration_a]), runs={"run-a": run_a})
    evidence_b = build_orchestration_evidence(_session_with_iterations([iteration_b]), runs={"run-b": run_b})

    assert evidence_a.to_fingerprint_payload() == evidence_b.to_fingerprint_payload()

from __future__ import annotations

from orch.run_model import (
    FileApplicationStatus,
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    RunStepState,
    StepStatus,
)
from orch.run_summary import FileChangeOutcome, summarize_file_changes
from orch.snapshot_fingerprint import SnapshotFingerprint


def _fingerprint() -> SnapshotFingerprint:
    return SnapshotFingerprint(tree_digest="a" * 64, profile_digest="b" * 64, coverage_complete=True)


def _run(*, status: RunStatus, steps: tuple[RunStepState, ...], error_message: str = "") -> RunRecord:
    return RunRecord(
        run_id="run-1",
        schema_version=1,
        plan_id="plan-1",
        project_name="myproject",
        project_root="C:/fake/myproject",
        goal="A goal",
        created_at="2026-01-01T00:00:00+00:00",
        started_at="2026-01-01T00:00:01+00:00",
        completed_at="2026-01-01T00:00:02+00:00",
        status=status,
        steps=steps,
        current_step_id=None,
        fingerprint_at_start=_fingerprint(),
        error_message=error_message,
    )


def _applied_record(path: str, *, rollback_status: RollbackStatus) -> FileChangeRecord:
    return FileChangeRecord(
        relative_path=path,
        operation="edit",
        existed_before=True,
        pre_change_hash="c" * 64,
        backup_location="C:/fake/.orch/state/run-artifacts/run-1/backups/s1/x",
        after_hash="d" * 64,
        application_status=FileApplicationStatus.APPLIED,
        rollback_status=rollback_status,
    )


def test_no_changes_when_nothing_was_ever_applied():
    run = _run(
        status=RunStatus.FAILED,
        steps=(RunStepState(step_id="s1", status=StepStatus.FAILED, file_changes=()),),
    )

    summary = summarize_file_changes(run)

    assert summary.outcome == FileChangeOutcome.NO_CHANGES
    assert summary.changed_paths == ()
    assert summary.restored_paths == ()
    assert summary.manual_attention_paths == ()


def test_no_changes_when_a_record_was_only_prepared_never_applied():
    prepared = FileChangeRecord(
        relative_path="a.py",
        operation="edit",
        existed_before=True,
        pre_change_hash="c" * 64,
        backup_location="C:/fake/backup",
        application_status=FileApplicationStatus.PREPARED,
        rollback_status=RollbackStatus.NOT_APPLICABLE,
    )
    run = _run(
        status=RunStatus.FAILED,
        steps=(RunStepState(step_id="s1", status=StepStatus.FAILED, file_changes=(prepared,)),),
    )

    summary = summarize_file_changes(run)

    assert summary.outcome == FileChangeOutcome.NO_CHANGES


def test_retained_for_a_successful_run():
    record = _applied_record("a.py", rollback_status=RollbackStatus.NOT_APPLICABLE)
    run = _run(
        status=RunStatus.SUCCEEDED,
        steps=(RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(record,)),),
    )

    summary = summarize_file_changes(run)

    assert summary.outcome == FileChangeOutcome.RETAINED
    assert summary.changed_paths == ("a.py",)
    assert summary.restored_paths == ()
    assert summary.manual_attention_paths == ()


def test_restored_when_every_applied_file_rolled_back_cleanly():
    record = _applied_record("a.py", rollback_status=RollbackStatus.COMPLETED)
    run = _run(
        status=RunStatus.FAILED,
        steps=(RunStepState(step_id="s1", status=StepStatus.FAILED, file_changes=(record,)),),
    )

    summary = summarize_file_changes(run)

    assert summary.outcome == FileChangeOutcome.RESTORED
    assert summary.changed_paths == ("a.py",)
    assert summary.restored_paths == ("a.py",)
    assert summary.manual_attention_paths == ()


def test_restoration_incomplete_when_any_rollback_failed():
    ok = _applied_record("a.py", rollback_status=RollbackStatus.COMPLETED)
    broken = _applied_record("b.py", rollback_status=RollbackStatus.FAILED)
    run = _run(
        status=RunStatus.FAILED,
        steps=(
            RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(ok,)),
            RunStepState(step_id="s2", status=StepStatus.FAILED, file_changes=(broken,)),
        ),
    )

    summary = summarize_file_changes(run)

    assert summary.outcome == FileChangeOutcome.RESTORATION_INCOMPLETE
    assert set(summary.changed_paths) == {"a.py", "b.py"}
    assert summary.manual_attention_paths == ("b.py",)


def test_restoration_incomplete_never_lists_the_failed_path_as_restored():
    broken = _applied_record("b.py", rollback_status=RollbackStatus.FAILED)
    run = _run(
        status=RunStatus.FAILED,
        steps=(RunStepState(step_id="s1", status=StepStatus.FAILED, file_changes=(broken,)),),
    )

    summary = summarize_file_changes(run)

    assert "b.py" not in summary.restored_paths


def test_cancelled_run_with_clean_rollback_is_restored_not_no_changes():
    record = _applied_record("a.py", rollback_status=RollbackStatus.COMPLETED)
    run = _run(
        status=RunStatus.CANCELLED,
        steps=(RunStepState(step_id="s1", status=StepStatus.CANCELLED, file_changes=(record,)),),
    )

    summary = summarize_file_changes(run)

    assert summary.outcome == FileChangeOutcome.RESTORED

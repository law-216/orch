from __future__ import annotations

import dataclasses
import hashlib
import subprocess
from pathlib import Path

import pytest

from orch.approval_model import ApprovalRequest, ApprovalStatus
from orch.change_set import FileChangeOperation
from orch.crash_recovery import RecoveryRefusalCode, recover_run
from orch.execution_lock import acquire_execution_lock, read_execution_lock
from orch.file_application import run_backup_dir
from orch.process_liveness import ProcessLiveness, current_host
from orch.project_finalize import finalize_project_initialization
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry
from orch.project_snapshot import build_project_snapshot
from orch.run_loader import load_run
from orch.run_model import (
    RUN_STATE_SCHEMA_VERSION,
    FileApplicationStatus,
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    RunStepState,
    StepStatus,
)
from orch.run_state import save_run
from orch.snapshot_fingerprint import compute_snapshot_fingerprint

# ---------------------------------------------------------------------------
# Fixtures / helpers -- build realistic "the process was hard-killed here"
# persisted state directly (never through a real `start_run`, and never a
# real Claude/Codex/subprocess call).
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    return root


def _initialize(project_root: Path, registry: ProjectRegistry) -> LoadedProject:
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(project_root),
        purpose="A temperature converter library.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=("tests",),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
    )
    finalize_project_initialization(project_root, profile, registry=registry)
    return load_initialized_project(project_root)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backup_bytes(loaded: LoadedProject, run_id: str, step_id: str, relative_path: str, data: bytes) -> str:
    backup_dir = run_backup_dir(loaded.orch_dir, run_id) / step_id
    backup_dir.mkdir(parents=True, exist_ok=True)
    safe_name = relative_path.replace("\\", "__").replace("/", "__")
    backup_path = backup_dir / safe_name
    backup_path.write_bytes(data)
    return str(backup_path)


def _edit_record(
    loaded: LoadedProject,
    run_id: str,
    step_id: str,
    relative_path: str,
    *,
    original: bytes,
    applied: bytes,
    rollback_status: RollbackStatus = RollbackStatus.NOT_APPLICABLE,
) -> FileChangeRecord:
    backup_location = _backup_bytes(loaded, run_id, step_id, relative_path, original)
    return FileChangeRecord(
        relative_path=relative_path,
        operation=FileChangeOperation.EDIT.value,
        existed_before=True,
        pre_change_hash=_hash(original),
        backup_location=backup_location,
        after_hash=_hash(applied),
        application_status=FileApplicationStatus.APPLIED,
        rollback_status=rollback_status,
    )


def _create_record(
    relative_path: str, *, applied: bytes, rollback_status: RollbackStatus = RollbackStatus.NOT_APPLICABLE
) -> FileChangeRecord:
    return FileChangeRecord(
        relative_path=relative_path,
        operation=FileChangeOperation.CREATE.value,
        existed_before=False,
        pre_change_hash=None,
        backup_location=None,
        after_hash=_hash(applied),
        application_status=FileApplicationStatus.APPLIED,
        rollback_status=rollback_status,
    )


def _delete_record(
    loaded: LoadedProject,
    run_id: str,
    step_id: str,
    relative_path: str,
    *,
    original: bytes,
    rollback_status: RollbackStatus = RollbackStatus.NOT_APPLICABLE,
) -> FileChangeRecord:
    backup_location = _backup_bytes(loaded, run_id, step_id, relative_path, original)
    return FileChangeRecord(
        relative_path=relative_path,
        operation=FileChangeOperation.DELETE.value,
        existed_before=True,
        pre_change_hash=_hash(original),
        backup_location=backup_location,
        after_hash=None,
        application_status=FileApplicationStatus.APPLIED,
        rollback_status=rollback_status,
    )


def _build_run(
    loaded: LoadedProject,
    run_id: str,
    *,
    status: RunStatus,
    current_step_id: str | None,
    steps: list[RunStepState],
    approval_requests: tuple[ApprovalRequest, ...] = (),
    pause_fingerprint=None,
) -> RunRecord:
    fingerprint = compute_snapshot_fingerprint(build_project_snapshot(loaded.root), loaded.profile)
    return RunRecord(
        run_id=run_id,
        schema_version=RUN_STATE_SCHEMA_VERSION,
        plan_id="plan-1",
        project_name="myproject",
        project_root=str(loaded.root),
        goal="Test crash recovery.",
        created_at="2026-01-01T00:00:00+00:00",
        started_at="2026-01-01T00:00:01+00:00",
        completed_at=None,
        status=status,
        steps=tuple(steps),
        current_step_id=current_step_id,
        fingerprint_at_start=fingerprint,
        pause_fingerprint=pause_fingerprint,
        approval_requests=approval_requests,
    )


def _dead(pid: int) -> ProcessLiveness:
    """A scripted liveness checker standing in for a genuinely crashed
    process -- these fixtures acquire the execution lock/recovery claim
    using THIS TEST PROCESS's own real PID (see `acquire_execution_lock`),
    which is of course actually alive; every test below that means to
    simulate a real hard crash must inject this instead of relying on
    `orch.process_liveness.check_process_liveness`'s real OS inspection
    (which would correctly, and unhelpfully for these tests, report the
    test process itself as ALIVE). Live/unknown-owner protection has its
    own dedicated tests further down this file.
    """
    return ProcessLiveness.DEAD


# ---------------------------------------------------------------------------
# 19. Hard-crash recovery -- EDIT
# ---------------------------------------------------------------------------


def test_interrupted_edit_recovers_byte_for_byte(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"def test_placeholder():\n    assert True\n"
    applied = b"def test_real():\n    assert True\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)  # exactly what Orch left on disk right before the crash

    run_id = "run-crash-edit"
    step = RunStepState(
        step_id="s2",
        status=StepStatus.RUNNING,
        started_at="2026-01-01T00:00:02+00:00",
        file_changes=(_edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ("tests/test_converter.py",)
    assert outcome.manual_attention_paths == ()
    assert target.read_bytes() == original
    assert _hash(target.read_bytes()) == _hash(original)

    record = outcome.run.steps[0].file_changes[0]
    assert record.rollback_status == RollbackStatus.COMPLETED

    assert outcome.run.status == RunStatus.FAILED
    assert outcome.run.steps[0].status == StepStatus.FAILED
    assert "interrupted" in outcome.run.error_message.lower()

    assert outcome.lock_released is True
    assert read_execution_lock(loaded.orch_dir) is None

    # Durably persisted, not just returned in memory.
    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.FAILED
    assert reloaded.steps[0].file_changes[0].rollback_status == RollbackStatus.COMPLETED


# ---------------------------------------------------------------------------
# 20. User edit after crash must never be overwritten
# ---------------------------------------------------------------------------


def test_user_edit_after_crash_is_never_overwritten(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"def test_placeholder():\n    assert True\n"
    applied = b"def test_real():\n    assert True\n"
    user_edit = b"def test_user_version():\n    assert 1 == 1\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-crash-user-edit"
    step = RunStepState(
        step_id="s2",
        status=StepStatus.RUNNING,
        file_changes=(_edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    # The user edits the file AFTER the crash, before recovery ever runs.
    target.write_bytes(user_edit)

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("tests/test_converter.py",)
    assert outcome.recovered_paths == ()
    assert target.read_bytes() == user_edit  # untouched

    assert outcome.fully_resolved is False
    assert outcome.lock_released is False
    assert read_execution_lock(loaded.orch_dir) is not None  # still blocks a new `orch start`


# ---------------------------------------------------------------------------
# 21. CREATE recovery
# ---------------------------------------------------------------------------


def test_create_recovery_unchanged_since_crash_removed(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    applied = b"generated content\n"
    target = project_root / "src" / "new_file.py"
    target.write_bytes(applied)

    run_id = "run-create-a"
    step = RunStepState(step_id="s1", status=StepStatus.RUNNING, file_changes=(_create_record("src/new_file.py", applied=applied),))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.recovered_paths == ("src/new_file.py",)
    assert not target.exists()
    assert outcome.lock_released is True


def test_create_recovery_user_modified_file_not_removed(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    applied = b"generated content\n"
    target = project_root / "src" / "new_file.py"
    target.write_bytes(applied)

    run_id = "run-create-b"
    step = RunStepState(step_id="s1", status=StepStatus.RUNNING, file_changes=(_create_record("src/new_file.py", applied=applied),))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    target.write_bytes(b"user changed this after the crash\n")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("src/new_file.py",)
    assert target.read_bytes() == b"user changed this after the crash\n"
    assert outcome.lock_released is False


def test_create_recovery_already_absent_reconciles_idempotently(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    applied = b"generated content\n"
    # Never written -- simulates a previous partial recovery attempt having
    # already removed it.
    run_id = "run-create-c"
    step = RunStepState(step_id="s1", status=StepStatus.RUNNING, file_changes=(_create_record("src/new_file.py", applied=applied),))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.already_resolved_paths == ("src/new_file.py",)
    assert outcome.recovered_paths == ()
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# 22. DELETE recovery
# ---------------------------------------------------------------------------


def test_delete_recovery_restores_backup_when_still_absent(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original content to be restored\n"
    target = project_root / "src" / "deleted_file.py"

    run_id = "run-delete-a"
    step = RunStepState(
        step_id="s1",
        status=StepStatus.RUNNING,
        file_changes=(_delete_record(loaded, run_id, "s1", "src/deleted_file.py", original=original),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.recovered_paths == ("src/deleted_file.py",)
    assert target.read_bytes() == original
    assert outcome.lock_released is True


def test_delete_recovery_user_recreated_file_not_overwritten(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original content\n"
    target = project_root / "src" / "deleted_file.py"

    run_id = "run-delete-b"
    step = RunStepState(
        step_id="s1",
        status=StepStatus.RUNNING,
        file_changes=(_delete_record(loaded, run_id, "s1", "src/deleted_file.py", original=original),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    target.write_bytes(b"a completely different file the user created\n")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("src/deleted_file.py",)
    assert target.read_bytes() == b"a completely different file the user created\n"
    assert outcome.lock_released is False


def test_delete_recovery_missing_backup_fails_safely(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original content\n"

    run_id = "run-delete-c"
    record = _delete_record(loaded, run_id, "s1", "src/deleted_file.py", original=original)
    Path(record.backup_location).unlink()  # simulate a missing/corrupted backup
    step = RunStepState(step_id="s1", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("src/deleted_file.py",)
    assert not (project_root / "src" / "deleted_file.py").exists()  # content never fabricated
    assert outcome.lock_released is False


def test_edit_recovery_corrupted_backup_bytes_at_the_correct_location_fails_safely(
    project_root: Path, registry: ProjectRegistry
):
    """Distinct from a MISSING or WRONG-LOCATION backup: the backup file
    exists exactly where expected (inside this run's own backup area,
    under the correct path) but its BYTES have been tampered with/
    corrupted since it was written -- `_validate_backup`'s hash check
    against `pre_change_hash` must catch this independently of the
    location/existence checks.
    """
    loaded = _initialize(project_root, registry)
    original = b"original content\n"
    applied = b"applied content\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-corrupted-backup-bytes"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    # Corrupt the backup file's CONTENT in place, at its correct, expected location.
    Path(record.backup_location).write_bytes(b"this is not the original content at all\n")

    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("tests/test_converter.py",)
    assert outcome.recovered_paths == ()
    assert target.read_bytes() == applied  # never overwritten with the corrupted backup's bytes
    assert outcome.lock_released is False


# ---------------------------------------------------------------------------
# 23. Partial multi-file recovery
# ---------------------------------------------------------------------------


def test_partial_multi_file_recovery_persists_after_each_file(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original_a, applied_a = b"file a original\n", b"file a applied\n"
    original_b, applied_b = b"file b original\n", b"file b applied\n"

    target_a = project_root / "tests" / "a.py"
    target_b = project_root / "tests" / "b.py"
    target_a.write_bytes(applied_a)
    target_b.write_bytes(applied_b)

    run_id = "run-partial"
    record_a = _edit_record(loaded, run_id, "s2", "tests/a.py", original=original_a, applied=applied_a)
    record_b = _edit_record(loaded, run_id, "s2", "tests/b.py", original=original_b, applied=applied_b)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record_a, record_b))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    target_b.write_bytes(b"user conflicting edit\n")  # conflicts; a.py does not

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.recovered_paths == ("tests/a.py",)
    assert outcome.manual_attention_paths == ("tests/b.py",)
    assert target_a.read_bytes() == original_a
    assert target_b.read_bytes() == b"user conflicting edit\n"
    assert outcome.lock_released is False
    assert read_execution_lock(loaded.orch_dir) is not None  # new start remains blocked

    reloaded = load_run(loaded.orch_dir, run_id)
    records = {r.relative_path: r for r in reloaded.steps[0].file_changes}
    assert records["tests/a.py"].rollback_status == RollbackStatus.COMPLETED
    assert records["tests/b.py"].rollback_status == RollbackStatus.FAILED


# ---------------------------------------------------------------------------
# 24. Recovery crash / idempotence
# ---------------------------------------------------------------------------


def test_recovery_is_idempotent_after_a_crash_during_recovery_itself(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original_a, applied_a = b"file a original\n", b"file a applied\n"
    original_b, applied_b = b"file b original\n", b"file b applied\n"

    target_a = project_root / "tests" / "a.py"
    target_b = project_root / "tests" / "b.py"
    # Simulate: a PREVIOUS recovery attempt already restored file a's bytes
    # to disk but crashed before persisting that fact (or before finalizing
    # the run) -- the record on disk still says NOT_APPLICABLE even though
    # the current bytes already match the original.
    target_a.write_bytes(original_a)
    target_b.write_bytes(applied_b)

    run_id = "run-idempotent"
    record_a = _edit_record(loaded, run_id, "s2", "tests/a.py", original=original_a, applied=applied_a)
    record_b = _edit_record(loaded, run_id, "s2", "tests/b.py", original=original_b, applied=applied_b)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record_a, record_b))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.already_resolved_paths == ("tests/a.py",)
    assert outcome.recovered_paths == ("tests/b.py",)
    assert target_a.read_bytes() == original_a
    assert target_b.read_bytes() == original_b
    assert outcome.run.status == RunStatus.FAILED
    assert outcome.lock_released is True
    assert read_execution_lock(loaded.orch_dir) is None

    # Re-running recovery for the same (now fully terminal + resolved) run
    # is a safe, fully idempotent no-op: nothing is re-written, nothing is
    # corrupted, and there is no lock left for this run to release.
    second_outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert second_outcome.already_resolved_paths == ("tests/a.py", "tests/b.py")
    assert second_outcome.recovered_paths == ()
    assert second_outcome.manual_attention_paths == ()
    assert second_outcome.lock_released is False  # nothing left to release
    assert target_a.read_bytes() == original_a
    assert target_b.read_bytes() == original_b


# ---------------------------------------------------------------------------
# Terminal run, NO lock at all -- nothing to reconcile, never manufacture
# a lock just to clear it
# ---------------------------------------------------------------------------


def test_succeeded_run_with_no_lock_reports_not_needed(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    applied = b"applied and intentional\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-succeeded-no-lock"
    record = _edit_record(
        loaded, run_id, "s2", "tests/test_converter.py", original=b"original\n", applied=applied,
        rollback_status=RollbackStatus.NOT_APPLICABLE,
    )
    step = RunStepState(step_id="s2", status=StepStatus.SUCCEEDED, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.SUCCEEDED, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    # No lock at all -- must not be manufactured just to clear it.

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ()
    assert outcome.already_resolved_paths == ()
    assert outcome.manual_attention_paths == ()
    assert outcome.lock_released is False  # nothing to release
    assert target.read_bytes() == applied  # never touched
    assert read_execution_lock(loaded.orch_dir) is None


def test_failed_run_with_completed_rollback_and_no_lock_reports_not_needed(
    project_root: Path, registry: ProjectRegistry
):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(original)  # already fully rolled back

    run_id = "run-failed-completed-no-lock"
    record = _edit_record(
        loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=b"applied\n",
        rollback_status=RollbackStatus.COMPLETED,
    )
    step = RunStepState(step_id="s2", status=StepStatus.FAILED, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.FAILED, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    # No lock at all.

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ()
    assert outcome.already_resolved_paths == ("tests/test_converter.py",)
    assert outcome.manual_attention_paths == ()
    assert outcome.lock_released is False
    assert target.read_bytes() == original
    assert read_execution_lock(loaded.orch_dir) is None


# ---------------------------------------------------------------------------
# Stale lock + terminal run
# ---------------------------------------------------------------------------


def test_succeeded_run_with_stale_lock_is_never_rolled_back(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied and intentional\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-succeeded-stale-lock"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.SUCCEEDED, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.SUCCEEDED, current_step_id="s2", steps=[step])
    run = dataclasses.replace(run, completed_at="2026-01-01T00:05:00+00:00")
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.run.status == RunStatus.SUCCEEDED
    assert target.read_bytes() == applied  # never rolled back
    assert outcome.recovered_paths == ()
    assert outcome.manual_attention_paths == ()
    assert outcome.lock_released is True
    assert read_execution_lock(loaded.orch_dir) is None

    # The FileChangeRecord itself is untouched too -- still NOT_APPLICABLE,
    # never rewritten to look like a rollback happened.
    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.steps[0].file_changes[0].rollback_status == RollbackStatus.NOT_APPLICABLE


def test_failed_run_with_already_completed_rollback_reconciles_stale_lock_only(
    project_root: Path, registry: ProjectRegistry
):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(original)  # already fully rolled back in-process

    run_id = "run-failed-already-rolled-back"
    record = _edit_record(
        loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=b"applied\n",
        rollback_status=RollbackStatus.COMPLETED,
    )
    step = RunStepState(step_id="s2", status=StepStatus.FAILED, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.FAILED, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.recovered_paths == ()
    assert outcome.already_resolved_paths == ("tests/test_converter.py",)
    assert outcome.manual_attention_paths == ()
    assert outcome.lock_released is True
    assert target.read_bytes() == original


def test_ready_run_interrupted_before_anything_started_finalizes_as_cancelled(
    project_root: Path, registry: ProjectRegistry
):
    loaded = _initialize(project_root, registry)
    run_id = "run-ready-only"
    run = _build_run(
        loaded, run_id, status=RunStatus.READY, current_step_id=None,
        steps=[RunStepState(step_id="s1", status=StepStatus.PENDING)],
    )
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.run.status == RunStatus.CANCELLED
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# PREPARED-but-never-APPLIED is left alone
# ---------------------------------------------------------------------------


def test_prepared_but_never_applied_record_is_left_alone(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(original)  # never actually mutated

    run_id = "run-prepared-only"
    backup_location = _backup_bytes(loaded, run_id, "s2", "tests/test_converter.py", original)
    record = FileChangeRecord(
        relative_path="tests/test_converter.py",
        operation=FileChangeOperation.EDIT.value,
        existed_before=True,
        pre_change_hash=_hash(original),
        backup_location=backup_location,
        after_hash=None,
        application_status=FileApplicationStatus.PREPARED,
        rollback_status=RollbackStatus.NOT_APPLICABLE,
    )
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.recovered_paths == ()
    assert outcome.manual_attention_paths == ()
    assert target.read_bytes() == original  # untouched
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# Path / backup safety
# ---------------------------------------------------------------------------


def test_unsafe_relative_path_in_journal_is_never_trusted(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    run_id = "run-unsafe-path"
    record = FileChangeRecord(
        relative_path="../outside.txt",
        operation=FileChangeOperation.EDIT.value,
        existed_before=True,
        pre_change_hash=_hash(b"x"),
        backup_location=None,
        after_hash=_hash(b"y"),
        application_status=FileApplicationStatus.APPLIED,
        rollback_status=RollbackStatus.NOT_APPLICABLE,
    )
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outside_file = project_root.parent / "outside.txt"
    outside_file.write_text("must never be touched", encoding="utf-8")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("../outside.txt",)
    assert outside_file.read_text() == "must never be touched"


def test_backup_outside_expected_area_is_rejected(project_root: Path, registry: ProjectRegistry, tmp_path: Path):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    rogue_backup = tmp_path / "rogue_backup.txt"
    rogue_backup.write_bytes(original)

    run_id = "run-rogue-backup"
    record = FileChangeRecord(
        relative_path="tests/test_converter.py",
        operation=FileChangeOperation.EDIT.value,
        existed_before=True,
        pre_change_hash=_hash(original),
        backup_location=str(rogue_backup),
        after_hash=_hash(applied),
        application_status=FileApplicationStatus.APPLIED,
        rollback_status=RollbackStatus.NOT_APPLICABLE,
    )
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.manual_attention_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == applied  # never restored from an untrusted location


# ---------------------------------------------------------------------------
# Eligibility / lock ownership
# ---------------------------------------------------------------------------


def test_run_not_found_refuses_before_any_action(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    outcome = recover_run(project_root, "does-not-exist")

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.RUN_NOT_FOUND for r in outcome.eligibility.refusals)


def test_project_identity_mismatch_refuses(project_root: Path, registry: ProjectRegistry, tmp_path: Path):
    loaded = _initialize(project_root, registry)
    run_id = "run-wrong-project"
    run = _build_run(loaded, run_id, status=RunStatus.FAILED, current_step_id=None, steps=[])
    run = dataclasses.replace(run, project_root=str(tmp_path / "some-other-project"))
    save_run(loaded.orch_dir, run)

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.PROJECT_IDENTITY_MISMATCH for r in outcome.eligibility.refusals)


def test_recovering_an_unrelated_run_never_touches_a_different_runs_lock(
    project_root: Path, registry: ProjectRegistry
):
    loaded = _initialize(project_root, registry)
    run_a_id = "run-a-old-terminal"
    run_a = _build_run(loaded, run_a_id, status=RunStatus.SUCCEEDED, current_step_id=None, steps=[])
    save_run(loaded.orch_dir, run_a)

    # A DIFFERENT run currently holds the lock (e.g. a currently-active
    # execution, or a separately crashed one).
    acquire_execution_lock(loaded.orch_dir, run_id="run-b-active", plan_id="plan-1")

    outcome = recover_run(project_root, run_a_id)

    assert outcome.attempted is True
    assert outcome.lock_released is False  # run A does not own the lock
    assert read_execution_lock(loaded.orch_dir).run_id == "run-b-active"


# ---------------------------------------------------------------------------
# 26. Recovery never calls a provider or launches a subprocess
# ---------------------------------------------------------------------------


def test_recovery_never_launches_a_subprocess(project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch):
    def _boom(*args, **kwargs):
        raise AssertionError("orch.crash_recovery must never launch a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)

    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-no-subprocess"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)  # must not raise

    assert outcome.recovered_paths == ("tests/test_converter.py",)


def test_crash_recovery_module_imports_no_provider_or_subprocess_machinery():
    """A static guard against ever wiring change generation or command
    execution into recovery -- see module docstring "RECOVERY NEVER
    RE-EXECUTES ANYTHING".
    """
    import orch.crash_recovery as crash_recovery_mod

    module_globals = vars(crash_recovery_mod)
    forbidden_names = {"execute_command_spec", "AnalyzerRouter", "ChangeGenerationRequest", "subprocess"}
    assert forbidden_names.isdisjoint(module_globals.keys())


# ---------------------------------------------------------------------------
# Active-run protection -- recovery must not attack a live Orch run
# ---------------------------------------------------------------------------


def _alive(pid: int) -> ProcessLiveness:
    return ProcessLiveness.ALIVE


def _unknown(pid: int) -> ProcessLiveness:
    return ProcessLiveness.UNKNOWN


# ---------------------------------------------------------------------------
# Missing/mismatched execution lock -- RunStatus alone (e.g. RUNNING) is
# NEVER treated as proof of a crash; automatic recovery requires a
# TRUSTWORTHY, MATCHING execution lock with a proven-dead owner.
# ---------------------------------------------------------------------------


def test_running_run_with_applied_edit_and_no_execution_lock_refuses(project_root: Path, registry: ProjectRegistry):
    """No lock at all means Orch has NO owner metadata to check liveness
    against -- this must never be silently treated as "safe to recover"
    just because the RunRecord looks interrupted.
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-no-lock-at-all"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    # Deliberately no acquire_execution_lock call -- no lock exists.

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.NO_MATCHING_EXECUTION_LOCK for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied  # untouched

    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.RUNNING  # RunRecord untouched


def test_running_run_with_lock_owned_by_a_different_run_refuses(project_root: Path, registry: ProjectRegistry):
    """A currently-held lock belonging to a DIFFERENT run means another
    Orch execution currently owns the project -- recovering Run A must
    never proceed, and Run B's lock must never be touched.
    """
    from orch.execution_lock import ExecutionLock

    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_a_id = "run-a-interrupted"
    record = _edit_record(loaded, run_a_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run_a = _build_run(loaded, run_a_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run_a)

    # A DIFFERENT run (B) currently owns the project's execution lock.
    b_lock = acquire_execution_lock(loaded.orch_dir, run_id="run-b-active", plan_id="plan-1")

    outcome = recover_run(project_root, run_a_id, process_liveness_checker=_dead)  # would say DEAD if consulted

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.PROJECT_OWNED_BY_ANOTHER_EXECUTION for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied  # untouched

    reloaded = load_run(loaded.orch_dir, run_a_id)
    assert reloaded.status == RunStatus.RUNNING  # Run A untouched

    current_lock = read_execution_lock(loaded.orch_dir)
    assert current_lock == b_lock  # Run B's lock untouched


def test_running_run_with_matching_dead_lock_still_recovers(project_root: Path, registry: ProjectRegistry):
    """Regression guard: the new missing/mismatched-lock gate must not
    break the existing, legitimate crash-recovery path when the lock DOES
    match and its owner IS proven dead.
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-matching-dead"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == original
    assert outcome.lock_released is True


def test_failed_run_with_unresolved_changes_and_no_lock_fails_closed(project_root: Path, registry: ProjectRegistry):
    """Even for an already-TERMINAL run (FAILED, not RUNNING), genuinely
    unresolved APPLIED changes with no matching lock must still fail
    closed -- RunStatus being terminal is not, by itself, proof that no
    live execution could still be involved.
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-failed-unresolved-no-lock"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.FAILED, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.FAILED, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    # No lock at all.

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.NO_MATCHING_EXECUTION_LOCK for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied


def test_recovery_resolves_a_normal_incomplete_rollback(project_root: Path, registry: ProjectRegistry):
    """Mirrors what a NORMAL (in-process) `orch start` failure whose own
    rollback itself failed leaves behind (see `orch.executor`'s
    conditional lock-release logic) -- not a hard crash, but the exact
    same unresolved state: an `APPLIED` file whose `rollback_status` is
    `FAILED`, and the execution lock deliberately left in place. `orch
    recover` must be able to pick this up and finish the job.
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)  # the in-process rollback never actually restored it

    run_id = "run-normal-incomplete-rollback"
    record = _edit_record(
        loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied,
        rollback_status=RollbackStatus.FAILED,
    )
    step = RunStepState(step_id="s2", status=StepStatus.FAILED, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.FAILED, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")  # left held by the executor, on purpose

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == original
    assert outcome.lock_released is True
    assert read_execution_lock(loaded.orch_dir) is None  # a subsequent `orch start` may now proceed


def test_live_execution_lock_owner_refuses_recovery_and_touches_nothing(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-live-owner"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_alive)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.OWNER_PROCESS_ALIVE for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied  # untouched

    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.RUNNING  # RunRecord untouched
    assert read_execution_lock(loaded.orch_dir) is not None  # lock untouched


def test_unknown_owner_liveness_refuses_recovery(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-unknown-owner"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_unknown)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.OWNER_LIVENESS_UNKNOWN for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied
    assert read_execution_lock(loaded.orch_dir) is not None


def test_different_host_lock_refuses_automatic_recovery_even_if_pid_would_say_dead(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    import orch.execution_lock as execution_lock_mod

    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-different-host"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)

    # Simulate a lock acquired on a DIFFERENT machine.
    monkeypatch.setattr(execution_lock_mod, "_current_host", lambda: "other-machine")
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)  # would say DEAD if trusted

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.OWNER_LIVENESS_UNKNOWN for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied
    assert read_execution_lock(loaded.orch_dir) is not None


def test_missing_host_lock_refuses_automatic_recovery_even_if_pid_would_say_dead(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    """A `host` of `None` (the recording process could not determine its
    own hostname) must NEVER be treated as "assume this machine" -- see
    `_resolve_liveness`'s docstring. Without this, a project on
    shared/removable storage could have a `None`-host lock from a
    DIFFERENT machine matched against an unrelated, coincidentally
    same-PID process on THIS machine, producing a false DEAD verdict.
    """
    import orch.execution_lock as execution_lock_mod

    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-missing-host"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)

    # Simulate a lock whose recording process could not determine its own hostname.
    monkeypatch.setattr(execution_lock_mod, "_current_host", lambda: None)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)  # would say DEAD if trusted

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.OWNER_LIVENESS_UNKNOWN for r in outcome.eligibility.refusals)
    assert target.read_bytes() == applied
    assert read_execution_lock(loaded.orch_dir) is not None


# ---------------------------------------------------------------------------
# Concurrent recovery mutex
# ---------------------------------------------------------------------------


def _write_execution_lock(loaded: LoadedProject, *, run_id: str, process_id: int, host: str | None = None):
    import json

    from orch.execution_lock import EXECUTION_LOCK_SCHEMA_VERSION, ExecutionLock, execution_lock_path

    lock = ExecutionLock(
        schema_version=EXECUTION_LOCK_SCHEMA_VERSION,
        run_id=run_id,
        plan_id="plan-1",
        acquired_at="2026-01-01T00:00:00+00:00",
        process_id=process_id,
        host=host,
    )
    path = execution_lock_path(loaded.orch_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lock.to_dict()), encoding="utf-8")
    return lock


def _write_recovery_claim(loaded: LoadedProject, *, run_id: str, process_id: int, host: str | None = None):
    import json

    from orch.recovery_claim import RECOVERY_CLAIM_SCHEMA_VERSION, RecoveryClaim, recovery_claim_path

    claim = RecoveryClaim(
        schema_version=RECOVERY_CLAIM_SCHEMA_VERSION,
        run_id=run_id,
        acquired_at="2026-01-01T00:00:00+00:00",
        process_id=process_id,
        host=host,
    )
    path = recovery_claim_path(loaded.orch_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(claim.to_dict()), encoding="utf-8")
    return claim


def test_concurrent_recovery_refuses_while_a_live_attempt_holds_the_claim(project_root: Path, registry: ProjectRegistry):
    from orch.recovery_claim import acquire_recovery_claim

    loaded = _initialize(project_root, registry)
    run_id = "run-concurrent"
    run = _build_run(loaded, run_id, status=RunStatus.SUCCEEDED, current_step_id=None, steps=[])
    save_run(loaded.orch_dir, run)

    acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=None)  # this test process "is" the first attempt

    outcome = recover_run(project_root, run_id, process_liveness_checker=_alive)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.RECOVERY_ALREADY_IN_PROGRESS for r in outcome.eligibility.refusals)


def test_dead_recovery_claim_owner_is_reclaimed_and_recovery_proceeds(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    run_id = "run-reclaim"
    run = _build_run(loaded, run_id, status=RunStatus.SUCCEEDED, current_step_id=None, steps=[])
    save_run(loaded.orch_dir, run)

    _write_recovery_claim(
        loaded, run_id="some-other-run", process_id=999_999, host=current_host()
    )  # a crashed prior attempt, on THIS machine

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.run.status == RunStatus.SUCCEEDED

    from orch.recovery_claim import read_recovery_claim

    assert read_recovery_claim(loaded.orch_dir) is None  # reclaimed, used, and released again


def test_corrupt_recovery_claim_fails_closed(project_root: Path, registry: ProjectRegistry):
    from orch.recovery_claim import recovery_claim_path

    loaded = _initialize(project_root, registry)
    run_id = "run-corrupt-claim"
    run = _build_run(loaded, run_id, status=RunStatus.SUCCEEDED, current_step_id=None, steps=[])
    save_run(loaded.orch_dir, run)

    path = recovery_claim_path(loaded.orch_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json", encoding="utf-8")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.RECOVERY_CLAIM_CORRUPT for r in outcome.eligibility.refusals)


def test_execution_lock_and_recovery_claim_liveness_are_checked_independently(
    project_root: Path, registry: ProjectRegistry
):
    """A crashed original run (execution lock owner DEAD) plus a
    SEPARATELY crashed recovery attempt (recovery claim owner also DEAD,
    but a DIFFERENT process_id) -- both gates must independently resolve
    DEAD, using the RIGHT pid for each, before recovery proceeds.
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-original-crash"
    record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    step = RunStepState(step_id="s2", status=StepStatus.RUNNING, file_changes=(record,))
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step])
    save_run(loaded.orch_dir, run)

    _write_execution_lock(loaded, run_id=run_id, process_id=11111, host=current_host())
    _write_recovery_claim(loaded, run_id=run_id, process_id=22222, host=current_host())

    def _checker(pid: int) -> ProcessLiveness:
        assert pid in (11111, 22222)
        return ProcessLiveness.DEAD

    outcome = recover_run(project_root, run_id, process_liveness_checker=_checker)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == original
    assert outcome.lock_released is True

    from orch.recovery_claim import read_recovery_claim

    assert read_recovery_claim(loaded.orch_dir) is None


def test_live_recovery_claim_owner_blocks_even_though_execution_owner_is_dead(
    project_root: Path, registry: ProjectRegistry
):
    loaded = _initialize(project_root, registry)
    run_id = "run-mixed"
    run = _build_run(loaded, run_id, status=RunStatus.SUCCEEDED, current_step_id=None, steps=[])
    save_run(loaded.orch_dir, run)

    _write_execution_lock(loaded, run_id=run_id, process_id=11111, host=current_host())
    _write_recovery_claim(loaded, run_id=run_id, process_id=22222, host=current_host())

    def _checker(pid: int) -> ProcessLiveness:
        return ProcessLiveness.DEAD if pid == 11111 else ProcessLiveness.ALIVE

    outcome = recover_run(project_root, run_id, process_liveness_checker=_checker)

    assert outcome.attempted is False
    assert any(r.code == RecoveryRefusalCode.RECOVERY_ALREADY_IN_PROGRESS for r in outcome.eligibility.refusals)

    assert read_execution_lock(loaded.orch_dir).process_id == 11111  # untouched


def test_start_remains_blocked_while_recovery_claim_indicates_unresolved_recovery(
    project_root: Path, registry: ProjectRegistry
):
    from orch.execution_lock import ExecutionLockHeldError
    from orch.execution_lock import acquire_execution_lock as acquire_exec_lock
    from orch.recovery_claim import acquire_recovery_claim

    loaded = _initialize(project_root, registry)
    run_id = "run-blocked"
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id=None, steps=[])
    save_run(loaded.orch_dir, run)
    acquire_exec_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")
    acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=None)  # a recovery attempt is in progress

    with pytest.raises(ExecutionLockHeldError):
        acquire_exec_lock(loaded.orch_dir, run_id="new-run", plan_id="plan-2")


# ---------------------------------------------------------------------------
# Command-step hard crash
# ---------------------------------------------------------------------------


def test_command_step_interruption_blocks_automatic_file_recovery(project_root: Path, registry: ProjectRegistry):
    from orch.command_spec import CommandSpec

    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)  # Orch's earlier edit already landed on disk

    run_id = "run-command-crash"
    edit_record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    edit_step = RunStepState(step_id="s2", status=StepStatus.SUCCEEDED, file_changes=(edit_record,))
    command_step = RunStepState(
        step_id="s3",
        status=StepStatus.RUNNING,
        command_spec=CommandSpec(argv=("pytest",), cwd=".", purpose="Verify."),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s3", steps=[edit_step, command_step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ()
    assert outcome.already_resolved_paths == ()
    assert outcome.manual_attention_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == applied  # UNTOUCHED -- never restored underneath a possibly-live child
    assert outcome.lock_released is False
    assert read_execution_lock(loaded.orch_dir) is not None
    assert "external command" in outcome.message.lower()

    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.FAILED  # bookkeeping only -- no project file was touched
    assert reloaded.steps[1].status == StepStatus.FAILED


def test_command_step_interruption_never_calls_provider_or_subprocess(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    from orch.command_spec import CommandSpec

    def _boom(*args, **kwargs):
        raise AssertionError("recovery must never launch a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)

    loaded = _initialize(project_root, registry)
    run_id = "run-command-crash-no-subprocess"
    command_step = RunStepState(
        step_id="s3",
        status=StepStatus.RUNNING,
        command_spec=CommandSpec(argv=("pytest",), cwd=".", purpose="Verify."),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s3", steps=[command_step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)  # must not raise

    assert outcome.attempted is True
    assert outcome.manual_attention_paths == ()  # nothing was ever applied in this run


def test_completed_command_step_does_not_block_file_recovery(project_root: Path, registry: ProjectRegistry):
    """A command step that already finished (SUCCEEDED/FAILED, not
    RUNNING) before the crash is not a "possibly still active child" --
    normal file recovery must still proceed for an EARLIER step's edit
    when the crash happened on a LATER, non-command step instead.
    """
    from orch.command_spec import CommandSpec

    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-command-already-finished"
    edit_record = _edit_record(loaded, run_id, "s2", "tests/test_converter.py", original=original, applied=applied)
    edit_step = RunStepState(step_id="s2", status=StepStatus.SUCCEEDED, file_changes=(edit_record,))
    command_step = RunStepState(
        step_id="s3",
        status=StepStatus.SUCCEEDED,
        command_spec=CommandSpec(argv=("pytest",), cwd=".", purpose="Verify."),
    )
    later_step = RunStepState(step_id="s4", status=StepStatus.RUNNING)
    run = _build_run(
        loaded, run_id, status=RunStatus.RUNNING, current_step_id="s4", steps=[edit_step, command_step, later_step]
    )
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == original
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# 44. Crash recovery does not eat an intentional approval pause
# ---------------------------------------------------------------------------


def test_recovery_does_not_touch_a_valid_intentional_pause(project_root: Path, registry: ProjectRegistry):
    """`WAITING_FOR_APPROVAL` plus a valid PENDING approval plus a matching
    execution lock whose owner is now DEAD (exactly what a normal `orch
    start` exiting after creating a pause looks like) must NEVER be
    treated as a crash -- see `orch.crash_recovery`'s "INTENTIONAL PAUSE
    VS. CRASH".
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied and intentional (a prior AUTOMATIC step)\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-intentional-pause"
    record = _edit_record(loaded, run_id, "s1", "tests/test_converter.py", original=original, applied=applied)
    step1 = RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(record,))

    approval = ApprovalRequest(
        approval_id="appr-1", run_id=run_id, plan_id="plan-1", step_id="s2", action_type="edit_file",
        targets=("src/converter.py",), command_spec=None, reason="requires approval",
        requested_at="2026-01-01T00:00:02+00:00", status=ApprovalStatus.PENDING,
    )
    step2 = RunStepState(step_id="s2", status=StepStatus.WAITING_FOR_APPROVAL, approval_id="appr-1")

    pause_fp = compute_snapshot_fingerprint(build_project_snapshot(loaded.root), loaded.profile)
    run = _build_run(
        loaded, run_id, status=RunStatus.WAITING_FOR_APPROVAL, current_step_id="s2", steps=[step1, step2],
        approval_requests=(approval,), pause_fingerprint=pause_fp,
    )
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ()
    assert outcome.already_resolved_paths == ()
    assert outcome.manual_attention_paths == ()
    assert outcome.lock_released is False  # the project remains reserved for approve/reject/resume
    assert "not a crash" in outcome.message.lower() or "intentionally paused" in outcome.message.lower()

    # The predecessor's intentional mutation is untouched -- never rolled back.
    assert target.read_bytes() == applied

    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.WAITING_FOR_APPROVAL  # never finalized as crashed
    assert reloaded.steps[1].status == StepStatus.WAITING_FOR_APPROVAL
    assert reloaded.approval_requests[0].status == ApprovalStatus.PENDING

    assert read_execution_lock(loaded.orch_dir) is not None


def test_recovery_does_not_touch_an_approved_intentional_pause(project_root: Path, registry: ProjectRegistry):
    """Scenario C: `WAITING_FOR_APPROVAL` plus an APPROVED (not yet
    resumed) request is STILL an intentional pause -- recovery must wait
    for explicit `orch resume`, never act on its own.
    """
    loaded = _initialize(project_root, registry)
    run_id = "run-approved-pause"
    approval = ApprovalRequest(
        approval_id="appr-1", run_id=run_id, plan_id="plan-1", step_id="s1", action_type="edit_file",
        targets=("src/converter.py",), command_spec=None, reason="requires approval",
        requested_at="2026-01-01T00:00:00+00:00", status=ApprovalStatus.APPROVED, decided_at="2026-01-01T00:00:05+00:00",
    )
    step1 = RunStepState(step_id="s1", status=StepStatus.WAITING_FOR_APPROVAL, approval_id="appr-1")
    pause_fp = compute_snapshot_fingerprint(build_project_snapshot(loaded.root), loaded.profile)
    run = _build_run(
        loaded, run_id, status=RunStatus.WAITING_FOR_APPROVAL, current_step_id="s1", steps=[step1],
        approval_requests=(approval,), pause_fingerprint=pause_fp,
    )
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.lock_released is False
    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.WAITING_FOR_APPROVAL
    assert read_execution_lock(loaded.orch_dir) is not None


def test_recovery_falls_through_for_rejected_but_still_waiting_run(project_root: Path, registry: ProjectRegistry):
    """Scenario E: a `REJECTED` approval coexisting with `WAITING_FOR_APPROVAL`
    is exactly what a hard crash mid-`orch reject` leaves behind (see
    `orch.executor.reject_run`'s docstring) -- never treated as a clean
    intentional pause. Recovery must fall through to the normal,
    liveness-gated crash path and finish the interrupted rollback.
    """
    loaded = _initialize(project_root, registry)
    applied = b"generated\n"
    target = project_root / "src" / "generated.py"
    target.write_bytes(applied)  # Orch created this file; not yet rolled back

    run_id = "run-crashed-mid-reject"
    record = _create_record("src/generated.py", applied=applied)
    step1 = RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(record,))

    approval = ApprovalRequest(
        approval_id="appr-1", run_id=run_id, plan_id="plan-1", step_id="s2", action_type="edit_file",
        targets=("tests/test_converter.py",), command_spec=None, reason="requires approval",
        requested_at="2026-01-01T00:00:02+00:00", status=ApprovalStatus.REJECTED, decided_at="2026-01-01T00:00:05+00:00",
    )
    step2 = RunStepState(step_id="s2", status=StepStatus.WAITING_FOR_APPROVAL, approval_id="appr-1")

    pause_fp = compute_snapshot_fingerprint(build_project_snapshot(loaded.root), loaded.profile)
    run = _build_run(
        loaded, run_id, status=RunStatus.WAITING_FOR_APPROVAL, current_step_id="s2", steps=[step1, step2],
        approval_requests=(approval,), pause_fingerprint=pause_fp,
    )
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    # Falls through to the NORMAL crash-recovery path: the created file is
    # rolled back (removed), and the run is finalized as FAILED, never left
    # claiming an intentional pause.
    assert outcome.attempted is True
    assert outcome.recovered_paths == ("src/generated.py",)
    assert not target.exists()
    assert outcome.lock_released is True
    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.FAILED


def test_recovery_falls_through_when_pause_fingerprint_missing(project_root: Path, registry: ProjectRegistry):
    """A `WAITING_FOR_APPROVAL` run with NO durable pause checkpoint is
    inconsistent with a clean pause -- fails closed into the normal
    liveness-gated path rather than being trusted.
    """
    loaded = _initialize(project_root, registry)
    run_id = "run-no-checkpoint"
    approval = ApprovalRequest(
        approval_id="appr-1", run_id=run_id, plan_id="plan-1", step_id="s1", action_type="edit_file",
        targets=("src/converter.py",), command_spec=None, reason="requires approval",
        requested_at="2026-01-01T00:00:00+00:00", status=ApprovalStatus.PENDING,
    )
    step1 = RunStepState(step_id="s1", status=StepStatus.WAITING_FOR_APPROVAL, approval_id="appr-1")
    run = _build_run(
        loaded, run_id, status=RunStatus.WAITING_FOR_APPROVAL, current_step_id="s1", steps=[step1],
        approval_requests=(approval,), pause_fingerprint=None,
    )
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    # No files were ever APPLIED for this run, so the normal path finds
    # nothing to recover either -- but critically, it does NOT take the
    # "nothing to recover, leave the lock" intentional-pause shortcut; it
    # finalizes the run via the ordinary interrupted-run path instead.
    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.FAILED
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# 45. Resume, then crash -- normal crash recovery applies
# ---------------------------------------------------------------------------


def test_resumed_run_that_then_crashes_recovers_normally(project_root: Path, registry: ProjectRegistry):
    """After `orch resume` reclaims execution ownership and the run moves
    back to `RUNNING`, a hard crash from that point on must be recovered
    exactly like any other interrupted `RUNNING` run -- no special,
    unsafe exception for a previously-paused-then-resumed run.
    """
    loaded = _initialize(project_root, registry)
    original = b"original\n"
    applied = b"applied by the approved, now-resumed step\n"
    target = project_root / "tests" / "test_converter.py"
    target.write_bytes(applied)

    run_id = "run-resumed-then-crashed"
    approval = ApprovalRequest(
        approval_id="appr-1", run_id=run_id, plan_id="plan-1", step_id="s1", action_type="edit_file",
        targets=("tests/test_converter.py",), command_spec=None, reason="requires approval",
        requested_at="2026-01-01T00:00:00+00:00", status=ApprovalStatus.APPROVED, decided_at="2026-01-01T00:00:01+00:00",
    )
    # The approved step is now RUNNING (resume already reclaimed ownership
    # and re-entered the step loop) -- not WAITING_FOR_APPROVAL anymore.
    record = _edit_record(loaded, run_id, "s1", "tests/test_converter.py", original=original, applied=applied)
    step1 = RunStepState(step_id="s1", status=StepStatus.SUCCEEDED, file_changes=(record,))
    step2 = RunStepState(step_id="s2", status=StepStatus.RUNNING)

    run = _build_run(
        loaded, run_id, status=RunStatus.RUNNING, current_step_id="s2", steps=[step1, step2],
        approval_requests=(approval,),
    )
    save_run(loaded.orch_dir, run)
    # The lock's process_id now belongs to the RESUME process (not the
    # original pausing one) -- also dead, exactly like any other crash.
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert outcome.recovered_paths == ("tests/test_converter.py",)
    assert target.read_bytes() == original
    assert outcome.lock_released is True
    reloaded = load_run(loaded.orch_dir, run_id)
    assert reloaded.status == RunStatus.FAILED  # never SUCCEEDED -- genuinely interrupted
    assert reloaded.steps[1].status == StepStatus.FAILED
    # The approval itself remains part of the durable audit history, untouched.
    assert reloaded.approval_requests[0].status == ApprovalStatus.APPROVED

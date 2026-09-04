from __future__ import annotations

from pathlib import Path

import pytest

from orch.crash_recovery import recover_run
from orch.execution_lock import acquire_execution_lock, read_execution_lock
from orch.project_loader import LoadedProject
from orch.project_registry import ProjectRegistry
from orch.run_loader import load_run
from orch.run_model import (
    DirectoryChangeRecord,
    FileApplicationStatus,
    RollbackStatus,
    RunStatus,
    RunStepState,
    StepStatus,
)
from orch.run_state import save_run

from tests.test_crash_recovery import (
    _build_run,
    _dead,
    _initialize,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)


def _dir_record(relative_path: str, *, existed_before: bool = False, application_status=FileApplicationStatus.APPLIED) -> DirectoryChangeRecord:
    return DirectoryChangeRecord(relative_path=relative_path, existed_before=existed_before, application_status=application_status)


# ---------------------------------------------------------------------------
# X: crash after the PREPARED journal was persisted but before mkdir ever
# ran -- the record is simply left alone (never touches the filesystem).
# ---------------------------------------------------------------------------


def test_prepared_but_never_applied_directory_is_left_alone(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    run_id = "run-crash-dir-prepared"
    step = RunStepState(
        step_id="s1", status=StepStatus.RUNNING, started_at="2026-01-01T00:00:02+00:00",
        directory_changes=(_dir_record("src/taskflow", application_status=FileApplicationStatus.PREPARED),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert outcome.attempted is True
    assert not (project_root / "src" / "taskflow").exists()
    assert outcome.run.steps[0].directory_changes[0].application_status == FileApplicationStatus.PREPARED
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# Y: crash after mkdir -- empty directory is recovered (removed); a
# non-empty one (content Orch did not itself track resolving) is left
# completely alone, never rmtree.
# ---------------------------------------------------------------------------


def test_applied_empty_directory_is_recovered(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    (project_root / "src" / "taskflow").mkdir(parents=True)

    run_id = "run-crash-dir-empty"
    step = RunStepState(
        step_id="s1", status=StepStatus.RUNNING, started_at="2026-01-01T00:00:02+00:00",
        directory_changes=(_dir_record("src/taskflow"),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert not (project_root / "src" / "taskflow").exists()
    assert outcome.run.steps[0].directory_changes[0].rollback_status == RollbackStatus.COMPLETED
    assert outcome.lock_released is True


def test_applied_non_empty_directory_is_never_deleted(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    target = project_root / "src" / "taskflow"
    target.mkdir(parents=True)
    (target / "unrelated.txt").write_text("do not touch me", encoding="utf-8")

    run_id = "run-crash-dir-nonempty"
    step = RunStepState(
        step_id="s1", status=StepStatus.RUNNING, started_at="2026-01-01T00:00:02+00:00",
        directory_changes=(_dir_record("src/taskflow"),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert target.is_dir()
    assert (target / "unrelated.txt").read_text(encoding="utf-8") == "do not touch me"
    assert outcome.run.steps[0].directory_changes[0].rollback_status == RollbackStatus.FAILED
    assert outcome.manual_attention_paths == ("src/taskflow",)
    # A directory needing manual attention keeps the project reserved --
    # mirrors file recovery's identical "lock stays held" posture.
    assert outcome.lock_released is False
    assert read_execution_lock(loaded.orch_dir) is not None


def test_existed_before_directory_is_never_touched_even_if_now_empty(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    target = project_root / "src"  # already exists from the project fixture itself
    assert target.is_dir()

    run_id = "run-crash-dir-preexisting"
    step = RunStepState(
        step_id="s1", status=StepStatus.RUNNING, started_at="2026-01-01T00:00:02+00:00",
        directory_changes=(_dir_record("src", existed_before=True),),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert target.is_dir()  # never removed -- Orch did not create it
    assert outcome.run.steps[0].directory_changes[0].application_status == FileApplicationStatus.APPLIED
    assert outcome.lock_released is True


# ---------------------------------------------------------------------------
# Nested creation: deepest-first removal, and a later step's file inside a
# directory is reconciled by the FILE pass before the directory pass runs.
# ---------------------------------------------------------------------------


def test_nested_directories_recover_deepest_first(project_root: Path, registry: ProjectRegistry):
    loaded = _initialize(project_root, registry)
    nested = project_root / "src" / "taskflow" / "core"
    nested.mkdir(parents=True)

    run_id = "run-crash-dir-nested"
    step = RunStepState(
        step_id="s1", status=StepStatus.RUNNING, started_at="2026-01-01T00:00:02+00:00",
        directory_changes=(
            _dir_record("src/taskflow"),
            _dir_record("src/taskflow/core"),
        ),
    )
    run = _build_run(loaded, run_id, status=RunStatus.RUNNING, current_step_id="s1", steps=[step])
    save_run(loaded.orch_dir, run)
    acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id="plan-1")

    outcome = recover_run(project_root, run_id, process_liveness_checker=_dead)

    assert not (project_root / "src" / "taskflow").exists()
    assert outcome.manual_attention_paths == ()
    records = outcome.run.steps[0].directory_changes
    assert all(r.rollback_status == RollbackStatus.COMPLETED for r in records)

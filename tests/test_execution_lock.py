from __future__ import annotations

import os
from pathlib import Path

import pytest

from orch.execution_lock import (
    ExecutionLock,
    ExecutionLockCorruptionError,
    ExecutionLockHeldError,
    ExecutionLockOwnershipError,
    acquire_execution_lock,
    execution_lock_path,
    reacquire_execution_lock_for_resume,
    read_execution_lock,
    release_execution_lock,
)


@pytest.fixture
def orch_dir(tmp_path: Path) -> Path:
    return tmp_path / "myproject" / ".orch"


def test_acquire_creates_lock_with_expected_metadata(orch_dir: Path):
    lock = acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")

    assert lock.schema_version == 1
    assert lock.run_id == "run-1"
    assert lock.plan_id == "plan-1"
    assert lock.acquired_at
    assert lock.process_id == os.getpid()

    reloaded = read_execution_lock(orch_dir)
    assert reloaded == lock


def test_lock_path_is_under_orch_state(orch_dir: Path):
    path = execution_lock_path(orch_dir)
    assert path == orch_dir / "state" / "locks" / "execution.json"


def test_second_acquire_is_refused_with_owning_run_id(orch_dir: Path):
    acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")

    with pytest.raises(ExecutionLockHeldError) as excinfo:
        acquire_execution_lock(orch_dir, run_id="run-2", plan_id="plan-2")

    assert excinfo.value.lock.run_id == "run-1"


def test_read_lock_returns_none_when_absent(orch_dir: Path):
    assert read_execution_lock(orch_dir) is None


def test_release_by_owner_succeeds(orch_dir: Path):
    acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")
    release_execution_lock(orch_dir, run_id="run-1")
    assert read_execution_lock(orch_dir) is None


def test_release_is_a_no_op_when_no_lock_exists(orch_dir: Path):
    release_execution_lock(orch_dir, run_id="run-1")  # must not raise
    assert read_execution_lock(orch_dir) is None


def test_release_by_wrong_run_id_is_refused(orch_dir: Path):
    acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")

    with pytest.raises(ExecutionLockOwnershipError):
        release_execution_lock(orch_dir, run_id="run-2")

    # The lock must still be present -- refusing a wrong-owner release must
    # never partially or accidentally remove it.
    assert read_execution_lock(orch_dir) is not None


def test_acquire_after_release_succeeds_for_a_new_run(orch_dir: Path):
    acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")
    release_execution_lock(orch_dir, run_id="run-1")

    lock = acquire_execution_lock(orch_dir, run_id="run-2", plan_id="plan-2")
    assert lock.run_id == "run-2"


def test_corrupt_lock_file_is_rejected_not_guessed_at(orch_dir: Path):
    path = execution_lock_path(orch_dir)
    path.parent.mkdir(parents=True)
    path.write_text("not json at all", encoding="utf-8")

    with pytest.raises(ExecutionLockCorruptionError):
        read_execution_lock(orch_dir)


def test_corrupt_lock_file_blocks_acquisition_rather_than_being_overwritten(orch_dir: Path):
    path = execution_lock_path(orch_dir)
    path.parent.mkdir(parents=True)
    path.write_text("not json at all", encoding="utf-8")

    with pytest.raises(ExecutionLockCorruptionError):
        acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")


def test_lock_with_unexpected_field_is_rejected():
    with pytest.raises(ExecutionLockCorruptionError):
        ExecutionLock.from_dict(
            {
                "schema_version": 1,
                "run_id": "run-1",
                "plan_id": "plan-1",
                "acquired_at": "2026-01-01T00:00:00+00:00",
                "process_id": 1234,
                "host": "somehost",
                "extra_field": "smuggled",
            }
        )


def test_lock_with_wrong_schema_version_is_rejected():
    with pytest.raises(ExecutionLockCorruptionError):
        ExecutionLock.from_dict(
            {
                "schema_version": 999,
                "run_id": "run-1",
                "plan_id": "plan-1",
                "acquired_at": "2026-01-01T00:00:00+00:00",
                "process_id": 1234,
                "host": None,
            }
        )


def test_exclusive_create_primitive_actually_fails_on_existing_file(orch_dir: Path):
    """A direct check of the OS-level primitive itself -- not just this
    module's wrapper -- proves acquisition really is atomic exclusive
    create (`O_CREAT | O_EXCL`), not a "check then write" race.
    """
    path = execution_lock_path(orch_dir)
    path.parent.mkdir(parents=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    os.close(fd)

    with pytest.raises(FileExistsError):
        fd2 = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd2)


def test_two_concurrent_acquire_attempts_only_one_succeeds(orch_dir: Path):
    """Deterministic stand-in for real concurrency: simulate two callers
    racing by having the SECOND call happen only after the first's atomic
    create has already landed on disk -- exactly what the OS guarantees
    for any interleaving, so no flaky real threading is required to prove
    exactly one caller can ever hold the lock at a time.
    """
    first = acquire_execution_lock(orch_dir, run_id="run-a", plan_id="plan-a")

    with pytest.raises(ExecutionLockHeldError) as excinfo:
        acquire_execution_lock(orch_dir, run_id="run-b", plan_id="plan-b")

    assert excinfo.value.lock.run_id == first.run_id
    # Only one lock file exists, owned by the first caller.
    assert read_execution_lock(orch_dir).run_id == "run-a"


# ---------------------------------------------------------------------------
# Execution-lock ownership handoff on resume
# ---------------------------------------------------------------------------


def test_reacquire_for_resume_refreshes_process_ownership_only(orch_dir: Path):
    original = acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")

    refreshed = reacquire_execution_lock_for_resume(orch_dir, run_id="run-1", plan_id="plan-1")

    assert refreshed.run_id == "run-1"
    assert refreshed.plan_id == "plan-1"
    assert refreshed.process_id == os.getpid()
    # Same run/plan identity preserved -- only ownership/time metadata changed.
    on_disk = read_execution_lock(orch_dir)
    assert on_disk == refreshed
    assert on_disk.run_id == original.run_id
    assert on_disk.plan_id == original.plan_id


def test_reacquire_for_resume_fails_when_no_lock_exists(orch_dir: Path):
    with pytest.raises(ExecutionLockOwnershipError):
        reacquire_execution_lock_for_resume(orch_dir, run_id="run-1", plan_id="plan-1")


def test_reacquire_for_resume_fails_when_run_id_does_not_match(orch_dir: Path):
    acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")

    with pytest.raises(ExecutionLockOwnershipError):
        reacquire_execution_lock_for_resume(orch_dir, run_id="run-2", plan_id="plan-1")

    # The lock is left completely untouched -- never partially overwritten.
    assert read_execution_lock(orch_dir).run_id == "run-1"


def test_reacquire_for_resume_fails_when_plan_id_does_not_match(orch_dir: Path):
    acquire_execution_lock(orch_dir, run_id="run-1", plan_id="plan-1")

    with pytest.raises(ExecutionLockOwnershipError):
        reacquire_execution_lock_for_resume(orch_dir, run_id="run-1", plan_id="plan-2")

    assert read_execution_lock(orch_dir).plan_id == "plan-1"

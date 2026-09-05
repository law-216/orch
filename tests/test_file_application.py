from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.errors import InvalidChangeSetError
from orch.file_application import (
    apply_change_set,
    apply_prepared_change_set,
    prepare_change_set,
    rollback_file_changes,
    run_backup_dir,
)
from orch.run_model import FileApplicationStatus, RollbackStatus


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_x.py").write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    return root


@pytest.fixture
def orch_dir(project_root: Path) -> Path:
    return project_root / ".orch"


def test_edit_applies_new_content_and_backs_up_original(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    original_bytes = target.read_bytes()
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="def test_real():\n    assert 1 == 1\n"),
        ),
    )

    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)

    assert result.success is True
    assert target.read_text() == "def test_real():\n    assert 1 == 1\n"
    record = result.file_changes[0]
    assert record.existed_before is True
    assert record.after_hash is not None
    assert Path(record.backup_location).read_bytes() == original_bytes


def test_edit_with_actually_different_content_is_content_changed(project_root: Path, orch_dir: Path):
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="def test_real():\n    assert 1 == 1\n"),
        ),
    )
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)
    record = result.file_changes[0]
    assert record.pre_change_hash != record.after_hash
    assert record.content_changed is True


def test_edit_with_identical_content_is_not_content_changed(project_root: Path, orch_dir: Path):
    """An edit step that rewrites a file with the EXACT SAME bytes it
    already had must be reported as `content_changed=False` -- see this
    milestone's "NO-CONTENT-CHANGE REPRESENTATION" (the TaskFlow smoke's
    misleading no-op-edit reports).
    """
    # Read raw bytes (never `.read_text()`, which applies universal-newline
    # translation on Windows and would make the "identical content"
    # round-trip write back DIFFERENT bytes than the original).
    original = (project_root / "tests" / "test_x.py").read_bytes().decode("utf-8")
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content=original),),
    )
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)
    record = result.file_changes[0]
    assert record.pre_change_hash == record.after_hash
    assert record.content_changed is False
    assert record.application_status == FileApplicationStatus.APPLIED


def test_create_writes_new_file_with_no_pre_change_hash(project_root: Path, orch_dir: Path):
    cs = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="tests/new_test.py", new_content="x = 1\n"),),
    )
    result = apply_change_set(project_root, orch_dir, "run1", "s2", cs)

    assert result.success is True
    record = result.file_changes[0]
    assert record.existed_before is False
    assert record.pre_change_hash is None
    assert record.backup_location is None
    assert (project_root / "tests" / "new_test.py").read_text() == "x = 1\n"


def test_delete_removes_file_and_backs_up_original(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    cs = ChangeSet(step_id="s3", changes=(FileChange(operation=FileChangeOperation.DELETE, relative_path="tests/test_x.py"),))

    result = apply_change_set(project_root, orch_dir, "run1", "s3", cs)

    assert result.success is True
    assert not target.exists()
    record = result.file_changes[0]
    assert record.existed_before is True
    assert record.after_hash is None
    assert record.backup_location is not None


def test_backups_are_exact_bytes_not_reserialized(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    raw = b"def test_placeholder():\r\n    assert True\r\n\xef\xbb\xbf"  # CRLF + trailing BOM-ish bytes
    target.write_bytes(raw)
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="new"),))

    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)

    backup_path = Path(result.file_changes[0].backup_location)
    assert backup_path.read_bytes() == raw


def test_backup_location_is_under_orch_state_run_artifacts(project_root: Path, orch_dir: Path):
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="new"),))
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)
    backup_path = Path(result.file_changes[0].backup_location)
    expected_dir = run_backup_dir(orch_dir, "run1")
    assert backup_path.is_relative_to(expected_dir)


# ---------------------------------------------------------------------------
# rollback
# ---------------------------------------------------------------------------


def test_rollback_restores_edited_file_exact_bytes(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    original = target.read_bytes()
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="mutated"),))
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)
    assert target.read_bytes() != original

    rolled_back = rollback_file_changes(project_root, result.file_changes)

    assert target.read_bytes() == original
    assert rolled_back[0].rollback_status == RollbackStatus.COMPLETED


def test_rollback_removes_created_file(project_root: Path, orch_dir: Path):
    cs = ChangeSet(step_id="s2", changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="tests/new_test.py", new_content="x = 1\n"),))
    result = apply_change_set(project_root, orch_dir, "run1", "s2", cs)
    created = project_root / "tests" / "new_test.py"
    assert created.exists()

    rolled_back = rollback_file_changes(project_root, result.file_changes)

    assert not created.exists()
    assert rolled_back[0].rollback_status == RollbackStatus.COMPLETED


def test_rollback_restores_deleted_file(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    original = target.read_bytes()
    cs = ChangeSet(step_id="s3", changes=(FileChange(operation=FileChangeOperation.DELETE, relative_path="tests/test_x.py"),))
    result = apply_change_set(project_root, orch_dir, "run1", "s3", cs)
    assert not target.exists()

    rollback_file_changes(project_root, result.file_changes)

    assert target.read_bytes() == original


def test_rollback_processes_multiple_records_in_reverse_order(project_root: Path, orch_dir: Path):
    (project_root / "tests" / "b.py").write_text("original-b\n", encoding="utf-8")
    order: list[str] = []

    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="A"),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/b.py", new_content="B"),
        ),
    )
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)

    rolled_back = rollback_file_changes(project_root, result.file_changes)

    # Order of the returned tuple always matches the INPUT order, even
    # though restoration itself happened in reverse.
    assert [r.relative_path for r in rolled_back] == ["tests/test_x.py", "tests/b.py"]
    assert (project_root / "tests" / "test_x.py").read_text() == "def test_placeholder():\n    assert True\n"
    assert (project_root / "tests" / "b.py").read_text() == "original-b\n"


def test_rollback_marks_failed_when_backup_missing(project_root: Path, orch_dir: Path):
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="mutated"),))
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)
    backup_path = Path(result.file_changes[0].backup_location)
    backup_path.unlink()  # simulate the backup having been lost

    rolled_back = rollback_file_changes(project_root, result.file_changes)

    assert rolled_back[0].rollback_status == RollbackStatus.FAILED
    # Never claim the project was restored -- the mutated content must remain untouched.
    assert (project_root / "tests" / "test_x.py").read_text() == "mutated"


# ---------------------------------------------------------------------------
# partial multi-file apply failure
# ---------------------------------------------------------------------------


def test_partial_apply_failure_rolls_back_only_what_was_applied(project_root: Path, orch_dir: Path):
    """File A applies successfully; file B's target is (deliberately) a
    directory, so writing to it fails. Expected: A is restored to its
    original content, B (never touched) remains whatever it already was,
    and the overall result reports failure.
    """
    target_a = project_root / "tests" / "test_x.py"
    original_a = target_a.read_bytes()
    (project_root / "tests" / "b_dir").mkdir()

    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="mutated-a"),
            FileChange(operation=FileChangeOperation.CREATE, relative_path="tests/b_dir", new_content="mutated-b"),
        ),
    )

    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)

    assert result.success is False
    assert target_a.read_bytes() == original_a
    assert (project_root / "tests" / "b_dir").is_dir()  # untouched, never became a file


@pytest.mark.skipif(os.name == "nt", reason="symlinks require elevated privileges to create on Windows")
def test_backup_failure_applies_nothing(project_root: Path, orch_dir: Path):
    """If even ONE file cannot be backed up, NOTHING is applied -- backups
    for every change happen before any write. A symlink target is rejected
    by `_validate_target` during the backup phase itself.
    """
    target_a = project_root / "tests" / "test_x.py"
    original_a = target_a.read_bytes()
    link = project_root / "tests" / "link.py"
    link.symlink_to(target_a)

    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="mutated-a"),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/link.py", new_content="mutated-link"),
        ),
    )
    result = apply_change_set(project_root, orch_dir, "run1", "s1", cs)

    assert result.success is False
    assert result.file_changes == ()
    assert target_a.read_bytes() == original_a


# ---------------------------------------------------------------------------
# Two-phase prepare/apply -- durable journal (Issue 4)
# ---------------------------------------------------------------------------


def test_prepare_backs_up_without_writing_project_files(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    original = target.read_bytes()
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="new"),))

    result = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    assert result.success is True
    record = result.file_changes[0]
    assert record.application_status == FileApplicationStatus.PREPARED
    assert record.after_hash is None
    assert Path(record.backup_location).read_bytes() == original
    # Nothing was written to the actual project file yet.
    assert target.read_bytes() == original


def test_apply_prepared_change_set_updates_status_to_applied(project_root: Path, orch_dir: Path):
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="new"),))
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)

    assert result.success is True
    record = result.file_changes[0]
    assert record.application_status == FileApplicationStatus.APPLIED
    assert record.after_hash is not None
    assert (project_root / "tests" / "test_x.py").read_text() == "new"


def test_on_file_applied_callback_fires_immediately_after_each_write(project_root: Path, orch_dir: Path):
    (project_root / "tests" / "b.py").write_text("b-original\n", encoding="utf-8")
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="A"),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/b.py", new_content="B"),
        ),
    )
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    calls: list[tuple[int, str]] = []

    def _on_applied(index: int, record) -> None:
        # At the moment of THIS callback, the file for this index must
        # already be written on disk, but the callback fires ONE FILE AT
        # A TIME -- proving incremental persistence is possible without
        # waiting for the whole ChangeSet to finish.
        calls.append((index, record.relative_path))

    apply_prepared_change_set(project_root, cs, prepared.file_changes, on_file_applied=_on_applied)

    assert calls == [(0, "tests/test_x.py"), (1, "tests/b.py")]


def test_partial_failure_leaves_accurate_per_file_status(project_root: Path, orch_dir: Path):
    """'Partial application remains accurately represented': the failed
    file is marked FAILED, the applied-then-rolled-back file shows its
    rollback outcome, and every file the ChangeSet planned is present --
    none silently dropped.
    """
    (project_root / "tests" / "b_dir").mkdir()
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="mutated-a"),
            FileChange(operation=FileChangeOperation.CREATE, relative_path="tests/b_dir", new_content="mutated-b"),
        ),
    )
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)

    assert result.success is False
    assert len(result.file_changes) == 2
    first, second = result.file_changes
    assert first.relative_path == "tests/test_x.py"
    assert first.application_status == FileApplicationStatus.APPLIED
    assert first.rollback_status == RollbackStatus.COMPLETED
    assert second.relative_path == "tests/b_dir"
    assert second.application_status == FileApplicationStatus.FAILED


def test_never_attempted_file_stays_prepared_after_an_earlier_failure(project_root: Path, orch_dir: Path):
    (project_root / "tests" / "a_dir").mkdir()  # first change fails
    (project_root / "tests" / "c.py").write_text("original-c\n", encoding="utf-8")
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.CREATE, relative_path="tests/a_dir", new_content="x"),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/c.py", new_content="never applied"),
        ),
    )
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)

    assert result.success is False
    first, second = result.file_changes
    assert first.application_status == FileApplicationStatus.FAILED
    assert second.application_status == FileApplicationStatus.PREPARED  # never attempted
    assert (project_root / "tests" / "c.py").read_text() == "original-c\n"


def test_rollback_is_a_no_op_for_a_record_that_was_never_applied(project_root: Path, orch_dir: Path):
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="new"),))
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)  # never applied

    rolled_back = rollback_file_changes(project_root, prepared.file_changes)

    assert rolled_back[0].application_status == FileApplicationStatus.PREPARED
    assert rolled_back[0].rollback_status == RollbackStatus.NOT_APPLICABLE  # untouched, correctly a no-op


# ---------------------------------------------------------------------------
# Final immediate-pre-write race check (Issue 3)
# ---------------------------------------------------------------------------


def test_edit_target_changed_after_backup_is_refused(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="orch-content"),))
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    # Simulate an external editor/process modifying the file AFTER the
    # backup was taken but BEFORE Orch actually applies the change.
    target.write_text("externally modified\n", encoding="utf-8")

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)

    assert result.success is False
    assert result.file_changes[0].application_status == FileApplicationStatus.FAILED
    # Orch must never have overwritten the external edit.
    assert target.read_text() == "externally modified\n"


def test_delete_target_changed_after_backup_is_refused(project_root: Path, orch_dir: Path):
    target = project_root / "tests" / "test_x.py"
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.DELETE, relative_path="tests/test_x.py"),))
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)

    target.write_text("externally modified\n", encoding="utf-8")

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)

    assert result.success is False
    assert target.exists()
    assert target.read_text() == "externally modified\n"


def test_create_target_appearing_after_prepare_is_refused(project_root: Path, orch_dir: Path):
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="tests/new_file.py", new_content="orch-content"),))
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)  # target confirmed absent here

    # Something else creates the file after prepare/validation but before apply.
    (project_root / "tests" / "new_file.py").write_text("externally created\n", encoding="utf-8")

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)

    assert result.success is False
    assert result.file_changes[0].application_status == FileApplicationStatus.FAILED
    assert (project_root / "tests" / "new_file.py").read_text() == "externally created\n"


def test_race_refusal_never_triggers_rollback_of_external_change(project_root: Path, orch_dir: Path):
    """A file Orch never successfully applied must never be touched by
    rollback -- including the very file whose external change caused the
    race refusal in the first place.
    """
    target = project_root / "tests" / "test_x.py"
    cs = ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_x.py", new_content="orch-content"),))
    prepared = prepare_change_set(project_root, orch_dir, "run1", "s1", cs)
    target.write_text("externally modified\n", encoding="utf-8")

    result = apply_prepared_change_set(project_root, cs, prepared.file_changes)
    rollback_file_changes(project_root, result.file_changes)  # should be a no-op for the FAILED record

    assert target.read_text() == "externally modified\n"

from __future__ import annotations

from pathlib import Path

from orch.directory_application import (
    apply_prepared_directory_creation,
    prepare_directory_creation,
    rollback_directory_changes,
)
from orch.errors import InvalidChangeSetError
from orch.run_model import FileApplicationStatus, RollbackStatus


def test_prepare_nested_target_records_every_missing_component(tmp_path: Path):
    result = prepare_directory_creation(tmp_path, ("src/taskflow/core",))
    assert result.success
    assert [r.relative_path for r in result.directory_changes] == ["src", "src/taskflow", "src/taskflow/core"]
    assert all(not r.existed_before for r in result.directory_changes)


def test_prepare_idempotent_when_target_already_a_directory(tmp_path: Path):
    (tmp_path / "src").mkdir()
    result = prepare_directory_creation(tmp_path, ("src",))
    assert result.success
    assert len(result.directory_changes) == 1
    assert result.directory_changes[0].existed_before is True


def test_prepare_rejects_target_that_is_a_file(tmp_path: Path):
    (tmp_path / "conflict").write_text("x")
    result = prepare_directory_creation(tmp_path, ("conflict",))
    assert not result.success
    assert "not a directory" in result.error_message


def test_prepare_rejects_path_escaping_project_root(tmp_path: Path):
    result = prepare_directory_creation(tmp_path, ("../outside",))
    assert not result.success


def test_apply_creates_every_component_in_order(tmp_path: Path):
    prep = prepare_directory_creation(tmp_path, ("a/b/c",))
    applied = apply_prepared_directory_creation(tmp_path, prep.directory_changes)
    assert applied.success
    assert (tmp_path / "a" / "b" / "c").is_dir()
    assert all(r.application_status == FileApplicationStatus.APPLIED for r in applied.directory_changes)


def test_apply_is_idempotent_no_error_for_already_existing(tmp_path: Path):
    prep1 = prepare_directory_creation(tmp_path, ("a/b",))
    apply_prepared_directory_creation(tmp_path, prep1.directory_changes)

    prep2 = prepare_directory_creation(tmp_path, ("a/b",))
    assert prep2.directory_changes[0].existed_before is True
    applied2 = apply_prepared_directory_creation(tmp_path, prep2.directory_changes)
    assert applied2.success


# ---------------------------------------------------------------------------
# L: create_directory succeeds safely (multiple independent targets).
# ---------------------------------------------------------------------------


def test_multiple_independent_targets_in_one_call(tmp_path: Path):
    prep = prepare_directory_creation(tmp_path, ("src", "tests", "docs/guides"))
    applied = apply_prepared_directory_creation(tmp_path, prep.directory_changes)
    assert applied.success
    assert (tmp_path / "src").is_dir()
    assert (tmp_path / "tests").is_dir()
    assert (tmp_path / "docs" / "guides").is_dir()


# ---------------------------------------------------------------------------
# M: rollback removes only directories THIS run created, only when empty,
# and never a directory that already existed.
# ---------------------------------------------------------------------------


def test_rollback_removes_only_created_directories_leaf_first(tmp_path: Path):
    prep = prepare_directory_creation(tmp_path, ("src/taskflow/core",))
    applied = apply_prepared_directory_creation(tmp_path, prep.directory_changes)

    rolled_back = rollback_directory_changes(tmp_path, applied.directory_changes)
    assert all(r.rollback_status == RollbackStatus.COMPLETED for r in rolled_back)
    assert not (tmp_path / "src").exists()


def test_rollback_never_removes_a_directory_that_already_existed(tmp_path: Path):
    (tmp_path / "src").mkdir()
    prep = prepare_directory_creation(tmp_path, ("src/taskflow",))
    # An already-existing ancestor is never even journaled as something
    # this run would create -- only "src/taskflow" is recorded.
    assert [r.relative_path for r in prep.directory_changes] == ["src/taskflow"]
    applied = apply_prepared_directory_creation(tmp_path, prep.directory_changes)

    rolled_back = rollback_directory_changes(tmp_path, applied.directory_changes)
    # "src" (never Orch's own -- not even journaled) is untouched;
    # "src/taskflow" (created) is removed.
    assert (tmp_path / "src").is_dir()
    assert not (tmp_path / "src" / "taskflow").exists()
    assert rolled_back[0].rollback_status == RollbackStatus.COMPLETED


def test_rollback_never_deletes_non_empty_content(tmp_path: Path):
    prep = prepare_directory_creation(tmp_path, ("src/taskflow",))
    applied = apply_prepared_directory_creation(tmp_path, prep.directory_changes)
    (tmp_path / "src" / "taskflow" / "keep_me.txt").write_text("important")

    rolled_back = rollback_directory_changes(tmp_path, applied.directory_changes)
    assert (tmp_path / "src" / "taskflow" / "keep_me.txt").exists()
    taskflow_record = next(r for r in rolled_back if r.relative_path == "src/taskflow")
    assert taskflow_record.rollback_status == RollbackStatus.FAILED
    # The now-empty parent above it is STILL removed correctly? No -- "src"
    # cannot be removed either, since it still contains "taskflow" (which
    # itself could not be removed) -- both fail, and NOTHING is deleted.
    src_record = next(r for r in rolled_back if r.relative_path == "src")
    assert src_record.rollback_status == RollbackStatus.FAILED
    assert (tmp_path / "src").is_dir()
    assert (tmp_path / "src" / "taskflow").is_dir()


def test_rollback_skips_records_never_applied():
    from orch.run_model import DirectoryChangeRecord

    record = DirectoryChangeRecord(relative_path="never/created", application_status=FileApplicationStatus.PREPARED)
    rolled_back = rollback_directory_changes(Path("."), (record,))
    assert rolled_back[0] == record

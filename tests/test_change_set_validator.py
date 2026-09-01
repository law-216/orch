from __future__ import annotations

import os
from pathlib import Path

import pytest

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.change_set_validator import validate_change_set
from orch.permissions import ActionType
from orch.plan_model import PlanStep


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "src" / "existing.py").write_text("x = 1\n", encoding="utf-8")
    return root


def _edit_step(**overrides) -> PlanStep:
    defaults: dict[str, object] = dict(
        step_id="s1",
        title="Edit file",
        description="Edit src/existing.py",
        proposed_action_type=ActionType.EDIT_FILE,
        target_paths=("src/existing.py",),
    )
    defaults.update(overrides)
    return PlanStep(**defaults)


def _edit_change(path: str = "src/existing.py", content: str = "x = 2\n") -> ChangeSet:
    return ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path=path, new_content=content),),
    )


# ---------------------------------------------------------------------------
# Valid cases
# ---------------------------------------------------------------------------


def test_valid_planned_edit(project_root: Path):
    step = _edit_step()
    result = validate_change_set(step, _edit_change(), project_root)
    assert result.valid is True
    assert result.violations == ()


def test_valid_planned_create(project_root: Path):
    step = _edit_step(
        step_id="s1",
        proposed_action_type=ActionType.CREATE_FILE,
        target_paths=("src/new.py",),
    )
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="src/new.py", new_content="y = 1\n"),),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is True


def test_valid_planned_delete(project_root: Path):
    step = _edit_step(proposed_action_type=ActionType.DELETE_FILE, target_paths=("src/existing.py",))
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.DELETE, relative_path="src/existing.py"),),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is True


def test_step_with_no_changes_is_valid_regardless_of_action_type(project_root: Path):
    step = _edit_step(proposed_action_type=ActionType.RUN_TESTS, target_paths=())
    cs = ChangeSet(step_id="s1", changes=())
    result = validate_change_set(step, cs, project_root)
    assert result.valid is True


# ---------------------------------------------------------------------------
# Rejected cases
# ---------------------------------------------------------------------------


def test_extra_unplanned_file_rejected(project_root: Path):
    step = _edit_step(target_paths=("src/existing.py",))
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="src/existing.py", new_content="x = 2\n"),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="src/unplanned.py", new_content="z = 1\n"),
        ),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any("unplanned.py" in v and "target_paths" in v for v in result.violations)


def test_dotdot_path_rejected(project_root: Path):
    step = _edit_step(target_paths=("../../escape.py",))
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="../../escape.py", new_content="x"),),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any("outside the project root" in v for v in result.violations)


def test_absolute_path_outside_project_rejected(project_root: Path, tmp_path: Path):
    outside = str(tmp_path / "outside.py")
    step = _edit_step(target_paths=(outside,))
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path=outside, new_content="x"),),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False


def test_orch_target_rejected(project_root: Path):
    step = _edit_step(
        proposed_action_type=ActionType.CREATE_FILE, target_paths=(".orch/state/plans/x.json",)
    )
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(
                operation=FileChangeOperation.CREATE, relative_path=".orch/state/plans/x.json", new_content="{}"
            ),
        ),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any(".orch" in v for v in result.violations)


@pytest.mark.skipif(os.name == "nt", reason="symlinks require elevated privileges to create on Windows")
def test_symlink_target_rejected(project_root: Path):
    link = project_root / "src" / "link.py"
    link.symlink_to(project_root / "src" / "existing.py")
    step = _edit_step(target_paths=("src/link.py",))
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="src/link.py", new_content="x"),),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any("symlink" in v for v in result.violations)


@pytest.mark.skipif(os.name != "nt", reason="exercises a Windows directory junction specifically")
def test_parent_directory_junction_escape_rejected_on_windows(project_root: Path, tmp_path: Path):
    """A target such as `redirected/subdir/file.txt` must not escape the
    project merely because `redirected` itself (a PARENT component, not
    the leaf) is a junction pointing outside -- see
    `orch.change_set_validator.validate_change_set`'s docstring. Uses a
    real Windows directory junction (created via `mklink /J`, which -- unlike
    `os.symlink` -- needs no elevated privilege) rather than only reasoning
    about `Path.resolve()` semantics.
    """
    import subprocess

    outside = tmp_path / "outside"
    (outside / "subdir").mkdir(parents=True)
    (outside / "subdir" / "file.txt").write_text("secret", encoding="utf-8")

    junction = project_root / "redirected"
    result_proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
    )
    assert result_proc.returncode == 0, result_proc.stderr

    target = "redirected/subdir/file.txt"
    # Sanity check: the leaf itself is not a symlink -- proves this
    # specific case can only be caught by the containment check, not by
    # `Path.is_symlink()` on the leaf.
    assert (project_root / target).is_symlink() is False

    step = _edit_step(target_paths=(target,))
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path=target, new_content="x"),),
    )
    result = validate_change_set(step, cs, project_root)

    assert result.valid is False
    assert any("outside the project root" in v for v in result.violations)


def test_wrong_operation_for_step_rejected(project_root: Path):
    step = _edit_step(proposed_action_type=ActionType.CREATE_FILE, target_paths=("src/existing.py",))
    cs = ChangeSet(
        step_id="s1",
        changes=(
            FileChange(operation=FileChangeOperation.DELETE, relative_path="src/existing.py"),
        ),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any("operation" in v for v in result.violations)


def test_non_mutation_action_type_rejects_any_changes(project_root: Path):
    step = _edit_step(proposed_action_type=ActionType.READ_FILE, target_paths=("src/existing.py",))
    cs = _edit_change()
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any("does not propose a file create/edit/delete" in v for v in result.violations)


def test_mismatched_step_id_rejected(project_root: Path):
    step = _edit_step(step_id="s1")
    cs = ChangeSet(
        step_id="different",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="src/existing.py", new_content="x"),),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    assert any("step_id" in v for v in result.violations)


def test_multiple_violations_are_all_reported(project_root: Path):
    step = _edit_step(proposed_action_type=ActionType.CREATE_FILE, target_paths=("src/existing.py",))
    cs = ChangeSet(
        step_id="different",
        changes=(
            FileChange(operation=FileChangeOperation.DELETE, relative_path="src/unplanned.py"),
        ),
    )
    result = validate_change_set(step, cs, project_root)
    assert result.valid is False
    # step_id mismatch + unplanned target + wrong operation, all surfaced.
    assert len(result.violations) >= 3


# ---------------------------------------------------------------------------
# Validation never writes anything.
# ---------------------------------------------------------------------------


def test_validation_never_writes_or_deletes_anything(project_root: Path):
    before = (project_root / "src" / "existing.py").read_bytes()
    step = _edit_step(proposed_action_type=ActionType.DELETE_FILE, target_paths=("src/existing.py",))
    cs = ChangeSet(
        step_id="s1",
        changes=(FileChange(operation=FileChangeOperation.DELETE, relative_path="src/existing.py"),),
    )
    validate_change_set(step, cs, project_root)
    assert (project_root / "src" / "existing.py").read_bytes() == before
    assert (project_root / "src" / "existing.py").is_file()

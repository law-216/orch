"""Deterministic safety validation of a `ChangeSet` against its `PlanStep`.

This is Orch's ONLY gate between a future change-generation provider's
proposed `ChangeSet` and anything ever being written to disk (a future
executor, not implemented yet). Nothing here writes, edits, or deletes a
file -- `validate_change_set` is a pure function that returns a
`ChangeSetValidationResult`; a future executor is expected to refuse to
apply a `ChangeSet` unless `result.valid` is True.

Every check here is deterministic and structural -- there is no AI
judgment call, and a provider's own `rationale`/description text is never
consulted to decide validity, exactly like `orch.plan_permissions`'
classification never reads a step's free-text fields as a permission
grant.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from orch.change_set import ChangeSet, FileChangeOperation
from orch.permissions import ActionType, is_path_within_root
from orch.plan_model import PlanStep

# Only these action types propose a single, unambiguous file operation a
# ChangeSet can be validated against. Any other action type (read_file,
# run_tests, bulk_delete_*, ...) never accepts a non-empty ChangeSet -- see
# `validate_change_set`.
_ACTION_TYPE_TO_OPERATION: dict[ActionType, FileChangeOperation] = {
    ActionType.CREATE_FILE: FileChangeOperation.CREATE,
    ActionType.EDIT_FILE: FileChangeOperation.EDIT,
    ActionType.DELETE_FILE: FileChangeOperation.DELETE,
}


@dataclass(frozen=True)
class ChangeSetValidationResult:
    """The outcome of validating one `ChangeSet` against its `PlanStep`.

    `violations` is always empty when `valid` is True, and never empty
    when `valid` is False -- every reason a `ChangeSet` was rejected is
    reported, not just the first one found, so a future GUI/executor can
    show a complete picture rather than a single opaque failure.
    """

    valid: bool
    violations: tuple[str, ...]


def _touches_orch_directory(relative_path: str) -> bool:
    parts = Path(relative_path.replace("\\", "/")).parts
    return bool(parts) and parts[0] == ".orch"


def validate_change_set(step: PlanStep, change_set: ChangeSet, project_root: Path | str) -> ChangeSetValidationResult:
    """Validate `change_set` against `step` and `project_root`.

    Checks (all must pass for `valid` to be True):

    - `change_set.step_id` matches `step.step_id`.
    - `step.proposed_action_type` is one of `create_file`/`edit_file`/
      `delete_file` if `change_set.changes` is non-empty -- any other
      action type (a read, a command, a bulk operation, ...) never
      accepts a file change.
    - every `FileChange.relative_path` is one of `step.target_paths` --
      a provider can never add an unplanned file.
    - every `FileChange.operation` matches the operation implied by
      `step.proposed_action_type` (`edit_file` requires `edit`, etc.).
    - every path resolves inside `project_root` (catches `..` escapes,
      absolute paths that survived construction some other way than
      `orch.change_set.FileChange.from_dict`'s own checks, AND a target
      whose path only escapes because some PARENT directory component --
      not the leaf itself -- is a symlink/junction pointing outside the
      project, e.g. a planned `safe-link/subdir/file.txt` where
      `safe-link` is a redirecting junction: `is_path_within_root` calls
      `Path.resolve()`, which follows symlinks/junctions in EVERY path
      component, not just the last one, so this is already caught here --
      see `tests/test_change_set_validator.py`'s junction-based regression
      test, which proves this against a real Windows junction rather than
      only reasoning about it).
    - no path targets `.orch/` (Orch's own bookkeeping, never project
      content a provider may touch).
    - the leaf target itself is not a symlink (a provider must never write
      through one, even a same-project symlink `is_path_within_root` alone
      would consider safe -- `Path.is_symlink()` only inspects the final
      path component, which is exactly why this is a SEPARATE check from
      the containment check above rather than relying on containment
      alone).

    `FileChange.new_content`/`operation` internal consistency (e.g. delete
    never carrying content) is already enforced by
    `orch.change_set.FileChange.from_dict` and is not re-checked here.
    """
    root = Path(project_root).resolve()
    violations: list[str] = []

    if change_set.step_id != step.step_id:
        violations.append(
            f"ChangeSet step_id '{change_set.step_id}' does not match PlanStep step_id '{step.step_id}'."
        )

    expected_operation = _ACTION_TYPE_TO_OPERATION.get(step.proposed_action_type)
    if expected_operation is None and change_set.changes:
        violations.append(
            f"PlanStep '{step.step_id}' has action type '{step.proposed_action_type.value}', which does "
            "not propose a file create/edit/delete; a ChangeSet is not permitted for this step."
        )

    allowed_targets = set(step.target_paths)

    for change in change_set.changes:
        if change.relative_path not in allowed_targets:
            violations.append(
                f"'{change.relative_path}' is not one of PlanStep '{step.step_id}''s planned target_paths."
            )

        if expected_operation is not None and change.operation != expected_operation:
            violations.append(
                f"'{change.relative_path}' uses operation '{change.operation.value}', but PlanStep "
                f"'{step.step_id}' proposes '{expected_operation.value}'."
            )

        if _touches_orch_directory(change.relative_path):
            violations.append(
                f"'{change.relative_path}' targets Orch's own '.orch/' directory, which is never a valid "
                "change target."
            )

        candidate = root / change.relative_path
        if not is_path_within_root(root, candidate):
            violations.append(f"'{change.relative_path}' resolves outside the project root.")
        elif candidate.is_symlink():
            violations.append(
                f"'{change.relative_path}' is a symlink; symlink targets are never valid change targets."
            )

    return ChangeSetValidationResult(valid=not violations, violations=tuple(violations))

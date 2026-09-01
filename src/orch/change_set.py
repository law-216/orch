"""Provider-independent schema for AI-proposed text-file changes.

`ChangeSet`/`FileChange` are the schema a FUTURE, highly-constrained
change-generation provider capability (not implemented yet -- see
`orch.plan_model`'s module docstring and this milestone's "NO AI EXECUTOR
YET" scope) will be required to produce for a single `PlanStep`. Nothing
here applies a `ChangeSet` to disk; see `orch.change_set_validator` for the
separate, deterministic safety check a future executor must run BEFORE
ever writing anything, and `orch.plan_model` for why closed, strict
schemas are Orch's standard defense against a provider claiming more than
it should be able to (a hallucinated field, or a permission/approval claim
smuggled into structured output).

STRICT SCHEMA: exactly like `ProjectPlan`/`PlanStep`, `ChangeSet`/
`FileChange` are closed schemas -- an unrecognized field (including an
AI-supplied `"permission"`/`"approved"` claim) fails validation rather than
being silently ignored.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.errors import InvalidChangeSetError

_ALLOWED_FILE_CHANGE_KEYS: frozenset[str] = frozenset({"operation", "relative_path", "new_content", "rationale"})
_ALLOWED_CHANGE_SET_KEYS: frozenset[str] = frozenset({"step_id", "changes"})


class FileChangeOperation(str, Enum):
    """The closed vocabulary of operations a `FileChange` may propose."""

    CREATE = "create"
    EDIT = "edit"
    DELETE = "delete"


def _validate_project_relative_path(path: str) -> None:
    normalized = path.replace("\\", "/")
    if not normalized or normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise InvalidChangeSetError(f"FileChange 'relative_path' must be project-relative, got: {path!r}.")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise InvalidChangeSetError(f"FileChange 'relative_path' must not escape the project root: {path!r}.")


@dataclass(frozen=True)
class FileChange:
    """A single proposed create/edit/delete of one project-relative text file.

    `new_content` is the file's proposed FULL new text content for
    `create`/`edit` (never a diff/patch -- a full-content replacement is
    unambiguous and needs no separate patch-application logic); it must be
    `None` for `delete`. Nothing here ever carries a `permission`/
    `approved` field -- see module docstring.
    """

    operation: FileChangeOperation
    relative_path: str
    new_content: str | None = None
    rationale: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "operation": self.operation.value,
            "relative_path": self.relative_path,
            "new_content": self.new_content,
            "rationale": self.rationale,
        }

    @staticmethod
    def from_dict(data: object) -> "FileChange":
        """Strictly parse a `FileChange` JSON object.

        Raises `InvalidChangeSetError` for a non-mapping, an unrecognized
        key, an unrecognized `operation`, a path escaping the project root
        (absolute or `..`), a `delete` carrying `new_content`, or a
        `create`/`edit` missing it. Never guesses a missing field.
        """
        if not isinstance(data, dict):
            raise InvalidChangeSetError(f"FileChange must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _ALLOWED_FILE_CHANGE_KEYS)
        if unexpected:
            raise InvalidChangeSetError(f"Unexpected field(s) in FileChange: {', '.join(unexpected)}.")

        raw_operation = data.get("operation")
        if not isinstance(raw_operation, str) or raw_operation not in {op.value for op in FileChangeOperation}:
            raise InvalidChangeSetError(f"FileChange has an unrecognized operation {raw_operation!r}.")
        operation = FileChangeOperation(raw_operation)

        relative_path = data.get("relative_path")
        if not isinstance(relative_path, str) or not relative_path:
            raise InvalidChangeSetError("FileChange is missing a non-empty 'relative_path'.")
        _validate_project_relative_path(relative_path)

        new_content = data.get("new_content")
        if operation == FileChangeOperation.DELETE:
            if new_content is not None:
                raise InvalidChangeSetError(f"FileChange for '{relative_path}' is a delete but has 'new_content'.")
        else:
            if not isinstance(new_content, str):
                raise InvalidChangeSetError(
                    f"FileChange for '{relative_path}' ({raw_operation}) must have string 'new_content'."
                )

        rationale = data.get("rationale", "")
        if not isinstance(rationale, str):
            raise InvalidChangeSetError(f"FileChange for '{relative_path}' field 'rationale' must be a string.")

        return FileChange(
            operation=operation, relative_path=relative_path, new_content=new_content, rationale=rationale
        )


@dataclass(frozen=True)
class ChangeSet:
    """A proposed set of file changes for exactly one `PlanStep`.

    Never applied by anything in this milestone -- see
    `orch.change_set_validator` for the safety check a future executor
    must pass this through first.
    """

    step_id: str
    changes: tuple[FileChange, ...]

    def to_dict(self) -> dict[str, object]:
        return {"step_id": self.step_id, "changes": [c.to_dict() for c in self.changes]}

    @staticmethod
    def from_dict(data: object) -> "ChangeSet":
        """Strictly parse a `ChangeSet` JSON object.

        Raises `InvalidChangeSetError` for a non-mapping, an unrecognized
        key, a missing/empty `step_id`, or a malformed `changes` list (each
        entry parsed via `FileChange.from_dict`).
        """
        if not isinstance(data, dict):
            raise InvalidChangeSetError(f"ChangeSet must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _ALLOWED_CHANGE_SET_KEYS)
        if unexpected:
            raise InvalidChangeSetError(f"Unexpected field(s) in ChangeSet: {', '.join(unexpected)}.")

        step_id = data.get("step_id")
        if not isinstance(step_id, str) or not step_id:
            raise InvalidChangeSetError("ChangeSet is missing a non-empty 'step_id'.")

        raw_changes = data.get("changes")
        if not isinstance(raw_changes, list):
            raise InvalidChangeSetError(f"ChangeSet '{step_id}' field 'changes' must be a list.")

        return ChangeSet(step_id=step_id, changes=tuple(FileChange.from_dict(item) for item in raw_changes))

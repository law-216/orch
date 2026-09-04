"""Prepare-then-apply-then-rollback directory creation service for `create_directory`.

The directory analogue of `orch.file_application` -- read that module's
docstring first, this one deliberately mirrors its structure and
terminology throughout. This is the ONLY place any Orch code ever creates
a project directory on behalf of a plan step (see `orch.executor`, the
only caller).

WHY DIRECTORIES ARE SIMPLER THAN FILES: a directory has no content/hash to
back up, and creating it (unlike a file write) is naturally idempotent --
"mkdir -p" semantics are exactly what a `create_directory` step wants (a
worker asking Orch to ensure `src/taskflow/core` exists should not fail
merely because `src` already exists from an earlier step). So there is no
"backup" phase; PREPARE here means "validate every path and determine
exactly which not-yet-existing path components this call would create, in
creation order" -- still durably persisted BEFORE any `mkdir` call, for
the identical crash-safety reason `file_application.py` persists `PREPARED`
`FileChangeRecord`s first (see `orch.crash_recovery`'s directory-recovery
extension).

IDEMPOTENT, NEVER DESTRUCTIVE: if the full target path already exists and
IS a real directory, `prepare_directory_creation` records ONE
`DirectoryChangeRecord(existed_before=True)` -- nothing to create, and
critically, this record is NEVER later removed by rollback/recovery
regardless of what happens to the directory afterward (see
`rollback_directory_changes`/`orch.crash_recovery`'s "ROLLBACK HONESTY"
analogue: Orch never destroys something it did not itself create). If the
target exists as something OTHER than a directory (a file, a symlink),
preparation fails for this step -- creating a directory through/over it
would be unsafe and is never attempted.

ORDERING (creation): for a target like `src/taskflow/core` where none of
`src`, `src/taskflow`, `src/taskflow/core` yet exist, THREE
`DirectoryChangeRecord`s are produced, in ROOT-TO-LEAF order (`src` first,
`src/taskflow/core` last) -- this is both the order they are created in
(`apply_prepared_directory_creation`, since a child cannot be created
before its parent exists) and the order journaled. Rollback
(`rollback_directory_changes`) and crash recovery
(`orch.crash_recovery`'s directory pass) both process in the REVERSE of
this order (leaf-to-root), and both require a directory to be EMPTY
before removing it -- never `rmtree`, ever, anywhere in this module.

NO RECURSIVE DELETION: exactly like `file_application.py`'s "NO
BULK/RECURSIVE DELETION", nothing in this module ever removes a
non-empty directory or its contents. A non-empty directory a rollback/
recovery attempt encounters (something -- a human, a later step's file,
an external process -- put content there) is left completely alone and
reported as needing manual attention.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path

from orch.errors import InvalidChangeSetError
from orch.permissions import is_path_within_root
from orch.run_model import DirectoryChangeRecord, FileApplicationStatus, RollbackStatus


def _validate_target(project_root: Path, relative_path: str) -> Path:
    """Re-resolve `relative_path` against `project_root` and re-check
    safety -- mirrors `orch.file_application._validate_target` exactly.
    """
    candidate = project_root / relative_path
    if not is_path_within_root(project_root, candidate):
        raise InvalidChangeSetError(f"'{relative_path}' resolves outside the project root '{project_root}'.")
    if candidate.is_symlink():
        raise InvalidChangeSetError(f"'{relative_path}' is a symlink; refusing to create a directory through it.")
    return candidate


def _relative_parts(relative_path: str) -> tuple[str, ...]:
    normalized = relative_path.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise InvalidChangeSetError(f"'{relative_path}' is not a safe relative directory path.")
    return tuple(parts)


@dataclass(frozen=True)
class PrepareDirResult:
    """The outcome of one `prepare_directory_creation` call.

    `directory_changes` is empty on failure -- mirrors
    `orch.file_application.PrepareResult`'s identical posture.
    """

    success: bool
    directory_changes: tuple[DirectoryChangeRecord, ...]
    error_message: str = ""


@dataclass(frozen=True)
class DirectoryApplyResult:
    """The outcome of one `apply_prepared_directory_creation` call.

    `directory_changes` always has the same length/order as the input
    `PrepareDirResult.directory_changes` -- mirrors
    `orch.file_application.ChangeSetApplyResult` exactly.
    """

    success: bool
    directory_changes: tuple[DirectoryChangeRecord, ...]
    error_message: str = ""


def _prepare_one_target(project_root: Path, relative_path: str) -> tuple[DirectoryChangeRecord, ...]:
    """Return the ordered (root-to-leaf) `DirectoryChangeRecord`s needed to
    ensure `relative_path` exists as a directory. Raises
    `InvalidChangeSetError` if the target (or any ancestor along the way)
    exists as something other than a directory.
    """
    target = _validate_target(project_root, relative_path)
    parts = _relative_parts(relative_path)

    if target.is_dir() and not target.is_symlink():
        return (DirectoryChangeRecord(relative_path=relative_path, existed_before=True),)
    if target.exists() or target.is_symlink():
        raise InvalidChangeSetError(f"'{relative_path}' already exists and is not a directory.")

    records: list[DirectoryChangeRecord] = []
    accumulated = project_root
    accumulated_relative_parts: list[str] = []
    for part in parts:
        accumulated = accumulated / part
        accumulated_relative_parts.append(part)
        accumulated_relative = "/".join(accumulated_relative_parts)
        if accumulated.is_dir() and not accumulated.is_symlink():
            continue  # an existing ancestor -- never journaled as something Orch will create
        if accumulated.exists() or accumulated.is_symlink():
            raise InvalidChangeSetError(
                f"'{accumulated_relative}' already exists and is not a directory; cannot create '{relative_path}' through it."
            )
        records.append(DirectoryChangeRecord(relative_path=accumulated_relative, existed_before=False))
    return tuple(records)


def prepare_directory_creation(
    project_root: Path | str, target_paths: tuple[str, ...]
) -> PrepareDirResult:
    """PHASE A: validate every target and determine exactly which
    not-yet-existing path components each would create, in creation
    order. Creates NOTHING on disk.

    `target_paths` mirrors `PlanStep.target_paths` for a `create_directory`
    step -- each is prepared independently, in order; a later target that
    is an ancestor/descendant of an earlier one simply finds its ancestors
    already accounted for and contributes no duplicate record (this
    function's per-target walk always checks the CURRENT filesystem state,
    which reflects nothing yet -- see `apply_prepared_directory_creation`
    for why duplicates across targets cannot occur: nothing is created
    until phase B).
    """
    root = Path(project_root).resolve()
    try:
        all_records: list[DirectoryChangeRecord] = []
        seen_paths: set[str] = set()
        for relative_path in target_paths:
            for record in _prepare_one_target(root, relative_path):
                if record.relative_path in seen_paths:
                    continue
                seen_paths.add(record.relative_path)
                all_records.append(record)
    except (OSError, InvalidChangeSetError) as exc:
        return PrepareDirResult(success=False, directory_changes=(), error_message=f"Could not prepare directory creation: {exc}")
    return PrepareDirResult(success=True, directory_changes=tuple(all_records), error_message="")


def apply_prepared_directory_creation(
    project_root: Path | str,
    prepared_records: tuple[DirectoryChangeRecord, ...],
) -> DirectoryApplyResult:
    """PHASE B: create every `existed_before=False` record's directory, in
    order (root-to-leaf, guaranteed by `prepare_directory_creation`'s
    ordering). `existed_before=True` records are left exactly as `APPLIED`
    with nothing to do -- see module docstring "IDEMPOTENT, NEVER
    DESTRUCTIVE".

    Immediately before each `mkdir`, re-validates the path and re-checks
    it still does not exist (or already exists as a directory, in which
    case this record is simply reconciled to `APPLIED` without error --
    mirrors `orch.file_application`'s "FINAL FILE-WRITE RACE" narrowing
    the window, not eliminating it).
    """
    root = Path(project_root).resolve()
    results: list[DirectoryChangeRecord] = []

    for record in prepared_records:
        if record.existed_before:
            results.append(dataclasses.replace(record, application_status=FileApplicationStatus.APPLIED))
            continue
        try:
            target = _validate_target(root, record.relative_path)
            if target.is_dir() and not target.is_symlink():
                pass  # created by an earlier record in this same call, or otherwise already present
            elif target.exists() or target.is_symlink():
                raise InvalidChangeSetError(f"'{record.relative_path}' now exists and is not a directory.")
            else:
                target.mkdir(parents=False)
        except (OSError, InvalidChangeSetError) as exc:
            results.append(dataclasses.replace(record, application_status=FileApplicationStatus.FAILED))
            rolled_back = rollback_directory_changes(root, tuple(results))
            return DirectoryApplyResult(
                success=False,
                directory_changes=rolled_back + prepared_records[len(results) :],
                error_message=f"Creating directory '{record.relative_path}' failed: {exc}",
            )
        results.append(dataclasses.replace(record, application_status=FileApplicationStatus.APPLIED))

    return DirectoryApplyResult(success=True, directory_changes=tuple(results), error_message="")


def rollback_directory_changes(
    project_root: Path | str, directory_changes: tuple[DirectoryChangeRecord, ...]
) -> tuple[DirectoryChangeRecord, ...]:
    """Undo every `existed_before=False`, `APPLIED` entry of
    `directory_changes`, in REVERSE (leaf-to-root) order -- mirrors
    `orch.file_application.rollback_file_changes`'s "ROLLBACK HONESTY"
    exactly, for directories:

    - `existed_before=True` records are NEVER touched (Orch never created
      them) -- always returned unchanged.
    - A record not `APPLIED` (still `PREPARED`/`FAILED`) was never
      created -- returned unchanged; nothing to undo.
    - An `APPLIED`, Orch-created record is removed ONLY if the directory
      is currently EMPTY. A non-empty directory is left completely alone
      (never `rmtree`) and marked `RollbackStatus.FAILED` -- this is the
      correct, conservative outcome when something (a later step's file,
      an external process) populated it since creation.
    """
    root = Path(project_root).resolve()
    results_by_original_index: dict[int, DirectoryChangeRecord] = {}

    for index, record in reversed(list(enumerate(directory_changes))):
        if record.existed_before or record.application_status != FileApplicationStatus.APPLIED:
            results_by_original_index[index] = record
            continue
        try:
            target = root / record.relative_path
            if not target.exists():
                results_by_original_index[index] = dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED)
                continue
            if target.is_symlink() or not target.is_dir():
                results_by_original_index[index] = dataclasses.replace(record, rollback_status=RollbackStatus.FAILED)
                continue
            if any(target.iterdir()):
                results_by_original_index[index] = dataclasses.replace(record, rollback_status=RollbackStatus.FAILED)
                continue
            target.rmdir()
            results_by_original_index[index] = dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED)
        except OSError:
            results_by_original_index[index] = dataclasses.replace(record, rollback_status=RollbackStatus.FAILED)

    return tuple(results_by_original_index[i] for i in range(len(directory_changes)))

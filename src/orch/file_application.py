"""Prepare-then-apply-then-rollback file mutation service for a validated `ChangeSet`.

This is the ONLY place any Orch code ever writes, creates, or deletes a
project file on behalf of a plan step (see `orch.executor`, the only
caller). It never runs before `orch.change_set_validator.validate_change_set`
has already returned `valid=True` for the exact `ChangeSet`/`PlanStep` pair
being applied -- see that module's docstring for what "valid" already
guarantees (every path is one of `PlanStep.target_paths`, inside the
project root, not a symlink, not `.orch/`, and matches the operation
implied by `PlanStep.proposed_action_type`). This module does not repeat
that policy decision; it re-resolves and re-checks path safety immediately
before every actual filesystem operation anyway (see `_validate_target`),
because a validated path can still be raced by something else on disk
between validation and the write itself.

TWO-PHASE ARCHITECTURE (PREPARE, then APPLY) -- see this milestone's
"DURABLE PRE-MUTATION JOURNAL" design note. A backup merely EXISTING on
disk before a write is not enough for crash recovery to reason about --
the `RunRecord` itself must durably know about it FIRST:

    prepare_change_set(...)   -- validates every target, creates an
                                  exact-byte backup for every file that
                                  already exists, and returns
                                  `FileChangeRecord`s with
                                  `application_status = PREPARED`. Writes
                                  NOTHING to the project itself.
        |
        v
    caller (orch.executor) durably persists the `PREPARED` records on the
    `RunRecord` -- via `orch.run_state.save_run` -- BEFORE calling apply.
    A crash here leaves enough information (backup location, pre-change
    hash, "nothing written yet") for a human/future recovery command to
    reason about exactly what Orch was about to do.
        |
        v
    apply_prepared_change_set(...) -- for each PREPARED record, re-checks
                                  the final immediate-pre-write safety
                                  condition (see "FINAL FILE-WRITE RACE"
                                  below), then performs the actual write/
                                  delete, and updates that record's
                                  `application_status` to `APPLIED` (or
                                  `FAILED` if the race check or the write
                                  itself failed). Accepts an optional
                                  `on_file_applied` callback invoked
                                  immediately after EACH successful write
                                  -- this is how `orch.executor` persists
                                  `RunRecord` after every individual file,
                                  not just once at the end.

`apply_change_set` remains as a simple, single-call convenience wrapper
around both phases (used directly by tests and any caller that does not
need the intermediate durability point) -- it is NOT what `orch.executor`
uses for an actual run; see that module.

ORDERING: for a multi-file `ChangeSet`, ALL backups are created first
(the PREPARE phase, for every change) before ANY change is actually
applied. Application then proceeds one change at a time, in order. If
application fails partway through, every change that WAS successfully
applied so far (never the one that failed, and never one never attempted)
is rolled back immediately, in reverse order. `file_changes` on the
returned result always has the SAME length as `change_set.changes`, in
the SAME order, so a caller can always see the true state of every
planned file -- `PREPARED` (backed up, never touched), `APPLIED` (written,
possibly since rolled back), or `FAILED` (the final safety check or the
write itself refused) -- never silently dropped. `orch.executor`
additionally uses `rollback_file_changes` directly for whole-run rollback
(undoing every step's successful mutations, across the entire run, after
a later step fails) -- see that module.

EXACT BYTES, NEVER RE-SERIALIZED TEXT: a backup is the original file's raw
bytes, read and written verbatim (see `_backup_one`) -- never decoded,
re-encoded, or passed through any text-processing step that could
normalize line endings or a BOM. Restoring a backup writes those same raw
bytes back, unchanged.

FINAL FILE-WRITE RACE (read before assuming this is a transaction):
immediately before the actual write/delete of an existing target
(edit/delete), `_apply_one` re-reads and re-hashes the file and requires
it still equals the hash captured at backup time -- if anything (a human,
an editor, another process) changed it since the backup was taken, THIS
FILE's application is refused; Orch never overwrites someone else's
concurrent edit. For a `create`, `_apply_one` requires the target still
does not exist immediately before writing -- if something else created it
since validation, THIS FILE's application is refused. This materially
narrows the race window versus checking only once, far earlier, but it is
NOT a filesystem transaction: an extremely small window remains between
this final comparison and the OS-level write/delete/rename call itself,
because Orch has no filesystem locking or OS-level transaction available
to it in this milestone. This is a documented, accepted limitation, not a
claim of perfect atomicity against a concurrent writer.

ATOMIC WRITES: a create/edit writes to a temporary file in the SAME
directory as the real target (guaranteeing the same filesystem, so the
final `os.replace` is atomic on every platform Orch supports) and only
then replaces the target -- a reader of the target file never observes a
partially-written file, exactly like `orch.state.save_plan`/
`orch.run_state.save_run`'s existing tmp-then-replace pattern.

NO BULK/RECURSIVE DELETION: `_apply_one` only ever removes the single,
exact, already-validated target file for a `delete` operation -- there is
no directory-recursive deletion anywhere in this module, and no code path
here can ever be reached for `bulk_delete_files`/`bulk_delete_directories`
(see `orch.change_set_validator`, which never accepts a `ChangeSet` for
any action type other than `create_file`/`edit_file`/`delete_file`).

ROLLBACK HONESTY (read before assuming more than this guarantees):
`rollback_file_changes` can only ever restore files Orch ITSELF
successfully applied (`application_status == APPLIED`) through this
module in the run being rolled back -- it operates purely on the
`FileChangeRecord`s this module already produced, and never restores a
backup over a file some earlier preflight merely inspected, and never
touches a record that never reached `APPLIED` (nothing was written for
it, so there is nothing to undo). It cannot undo an arbitrary side effect
of an external program a later command step ran (see
`orch.command_execution`'s own "SIDE-EFFECT LIMITATION"). If a rollback
write itself fails (e.g. the backup can no longer be read, or the target
became unwritable), the affected record's `rollback_status` is marked
`RollbackStatus.FAILED` and this module NEVER claims the file was
restored -- callers must surface those paths for manual attention rather
than reporting a clean recovery.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.errors import InvalidChangeSetError
from orch.permissions import is_path_within_root
from orch.run_model import FileApplicationStatus, FileChangeRecord, RollbackStatus

RUN_ARTIFACTS_SUBDIR = "run-artifacts"
BACKUPS_SUBDIR = "backups"


def run_backup_dir(orch_dir: Path | str, run_id: str) -> Path:
    """Return `<orch_dir>/state/run-artifacts/<run_id>/backups` -- never creates it.

    Lives under the same already-gitignored `.orch/state/` subdirectory as
    saved plans/runs (see `orch.state`/`orch.run_state`) -- backups are
    Orch's own local recovery data, never placed beside project source.
    """
    return Path(orch_dir) / "state" / RUN_ARTIFACTS_SUBDIR / run_id / BACKUPS_SUBDIR


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backup_file_path(backup_dir: Path, step_id: str, relative_path: str) -> Path:
    safe_name = relative_path.replace("\\", "__").replace("/", "__")
    return backup_dir / step_id / safe_name


def _validate_target(project_root: Path, relative_path: str) -> Path:
    """Re-resolve `relative_path` against `project_root` and re-check safety
    immediately before touching the filesystem -- see module docstring.
    """
    candidate = project_root / relative_path
    if not is_path_within_root(project_root, candidate):
        raise InvalidChangeSetError(f"'{relative_path}' resolves outside the project root '{project_root}'.")
    if candidate.is_symlink():
        raise InvalidChangeSetError(f"'{relative_path}' is a symlink; refusing to write through it.")
    return candidate


@dataclass(frozen=True)
class PrepareResult:
    """The outcome of one `prepare_change_set` call.

    `file_changes` is empty on failure -- backing up even ONE file failing
    means nothing has a durable, complete `PREPARED` record yet, so
    nothing is reported as prepared (the backup phase itself never writes
    to any project file, so nothing needs to be undone either).
    """

    success: bool
    file_changes: tuple[FileChangeRecord, ...]
    error_message: str = ""


@dataclass(frozen=True)
class ChangeSetApplyResult:
    """The outcome of one `apply_prepared_change_set`/`apply_change_set` call.

    `file_changes` ALWAYS has the same length and order as the
    `ChangeSet.changes` it was built from -- every planned file is
    represented, with its true `FileChangeRecord.application_status`:
    `APPLIED` (written; `rollback_status` reflects whether a subsequent
    rollback, if any, actually succeeded), `FAILED` (the file that
    triggered the failure -- the final safety check or the write/delete
    itself refused; never written), or `PREPARED` (backed up but never
    attempted, because an earlier file in the same `ChangeSet` failed
    first -- see module docstring "ORDERING").
    """

    success: bool
    file_changes: tuple[FileChangeRecord, ...]
    error_message: str = ""


def _backup_one(project_root: Path, backup_dir: Path, step_id: str, change: FileChange) -> FileChangeRecord:
    target = _validate_target(project_root, change.relative_path)
    existed = target.is_file()
    pre_change_hash: str | None = None
    backup_location: str | None = None
    if existed:
        original_bytes = target.read_bytes()
        pre_change_hash = _hash_bytes(original_bytes)
        backup_path = _backup_file_path(backup_dir, step_id, change.relative_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_bytes(original_bytes)
        backup_location = str(backup_path)
    return FileChangeRecord(
        relative_path=change.relative_path,
        operation=change.operation.value,
        existed_before=existed,
        pre_change_hash=pre_change_hash,
        backup_location=backup_location,
        after_hash=None,
        application_status=FileApplicationStatus.PREPARED,
        rollback_status=RollbackStatus.NOT_APPLICABLE,
    )


def prepare_change_set(
    project_root: Path | str,
    orch_dir: Path | str,
    run_id: str,
    step_id: str,
    change_set: ChangeSet,
) -> PrepareResult:
    """PHASE A: validate every target and back up every file that already
    exists. Writes NOTHING to the project itself -- see module docstring.

    Callers MUST have already confirmed `orch.change_set_validator.validate_change_set`
    returned `valid=True` for this exact `(step, change_set)` pair -- this
    function does not re-run that policy check, only path-safety
    re-validation at each backup.
    """
    root = Path(project_root).resolve()
    backup_dir = run_backup_dir(orch_dir, run_id)
    try:
        records = tuple(_backup_one(root, backup_dir, step_id, change) for change in change_set.changes)
    except (OSError, InvalidChangeSetError) as exc:
        return PrepareResult(success=False, file_changes=(), error_message=f"Could not create backup(s): {exc}")
    return PrepareResult(success=True, file_changes=records, error_message="")


def _require_unchanged_since_backup(target: Path, record: FileChangeRecord, relative_path: str) -> None:
    """FINAL FILE-WRITE RACE check for an edit/delete -- see module
    docstring. Re-reads and re-hashes the CURRENT file and requires it
    still matches the hash captured when the backup was made.
    """
    if not target.is_file():
        raise InvalidChangeSetError(
            f"'{relative_path}' no longer exists (or is no longer a regular file) since this change "
            "was prepared; refusing to proceed."
        )
    current_hash = _hash_bytes(target.read_bytes())
    if current_hash != record.pre_change_hash:
        raise InvalidChangeSetError(
            f"'{relative_path}' changed after its backup was taken; refusing to overwrite what may be "
            "someone else's concurrent edit."
        )


def _require_still_absent(target: Path, relative_path: str) -> None:
    """FINAL FILE-WRITE RACE check for a create -- see module docstring."""
    if target.exists() or target.is_symlink():
        raise InvalidChangeSetError(
            f"'{relative_path}' now exists (created by something else since this change was validated); "
            "refusing to overwrite it."
        )


def _apply_one(project_root: Path, change: FileChange, record: FileChangeRecord) -> FileChangeRecord:
    """Actually write/delete one file. `record` is the already-`PREPARED`
    record for this change (see `_backup_one`); returns a NEW record with
    `application_status = APPLIED` and `after_hash` filled in. Revalidates
    the target path again, then performs the FINAL immediate-pre-write
    race check (module docstring), immediately before the write/delete --
    never trusts the earlier backup-time validation alone.
    """
    target = _validate_target(project_root, change.relative_path)

    if change.operation == FileChangeOperation.CREATE:
        _require_still_absent(target, change.relative_path)
        assert change.new_content is not None  # guaranteed by FileChange.from_dict for create/edit
        content_bytes = change.new_content.encode("utf-8")
        tmp_path = target.with_name(f"{target.name}.orch-tmp-{uuid.uuid4().hex}")
        tmp_path.write_bytes(content_bytes)
        os.replace(tmp_path, target)
        # A create always changes existence -- content_changed=True
        # unconditionally (see run_model.FileChangeRecord's docstring).
        return dataclasses.replace(
            record, after_hash=_hash_bytes(content_bytes), application_status=FileApplicationStatus.APPLIED,
            content_changed=True,
        )

    _require_unchanged_since_backup(target, record, change.relative_path)

    if change.operation == FileChangeOperation.DELETE:
        target.unlink()
        # A delete always changes existence -- content_changed=True
        # unconditionally.
        return dataclasses.replace(
            record, after_hash=None, application_status=FileApplicationStatus.APPLIED, content_changed=True
        )

    assert change.new_content is not None
    content_bytes = change.new_content.encode("utf-8")
    new_hash = _hash_bytes(content_bytes)
    tmp_path = target.with_name(f"{target.name}.orch-tmp-{uuid.uuid4().hex}")
    tmp_path.write_bytes(content_bytes)
    os.replace(tmp_path, target)
    # An edit only changed CONTENT if the new bytes actually differ from
    # the original backed-up bytes -- see this milestone's "NO-CONTENT-
    # CHANGE REPRESENTATION" (fixes the TaskFlow smoke's misleading
    # no-op-edit reports).
    return dataclasses.replace(
        record, after_hash=new_hash, application_status=FileApplicationStatus.APPLIED,
        content_changed=new_hash != record.pre_change_hash,
    )


def apply_prepared_change_set(
    project_root: Path | str,
    change_set: ChangeSet,
    prepared_records: tuple[FileChangeRecord, ...],
    *,
    on_file_applied: Callable[[int, FileChangeRecord], None] | None = None,
) -> ChangeSetApplyResult:
    """PHASE B: apply every already-`PREPARED` record, one at a time.

    `prepared_records` must be the exact, same-order output of
    `prepare_change_set` for `change_set` -- already durably persisted by
    the caller (see `orch.executor`) before this is ever called.
    `on_file_applied`, when given, is invoked with `(index, updated_record)`
    immediately after EACH successful write -- callers use this to persist
    `RunRecord` incrementally rather than only once at the end (see module
    docstring "TWO-PHASE ARCHITECTURE").

    On the first failure (the final race check or the write/delete itself
    raising), every change applied so far is rolled back immediately
    (reverse order); the file that failed is marked `FAILED`; every change
    never attempted remains `PREPARED`. `file_changes` on the result always
    has the same length/order as `change_set.changes` -- see
    `ChangeSetApplyResult`.
    """
    root = Path(project_root).resolve()
    results: list[FileChangeRecord] = list(prepared_records)
    applied_indices: list[int] = []
    error_message = ""

    for index, (change, record) in enumerate(zip(change_set.changes, prepared_records)):
        try:
            updated = _apply_one(root, change, record)
        except (OSError, InvalidChangeSetError) as exc:
            results[index] = dataclasses.replace(record, application_status=FileApplicationStatus.FAILED)
            error_message = f"Applying change to '{change.relative_path}' failed: {exc}"
            break
        results[index] = updated
        applied_indices.append(index)
        if on_file_applied is not None:
            on_file_applied(index, updated)
    else:
        return ChangeSetApplyResult(success=True, file_changes=tuple(results), error_message="")

    # A failure occurred (the `break` above) -- roll back everything that
    # WAS successfully applied so far; everything else (the failed file,
    # and anything never attempted) is left exactly as `results` already
    # has it (FAILED / still PREPARED respectively).
    if applied_indices:
        applied_records = tuple(results[i] for i in applied_indices)
        rolled_back = rollback_file_changes(root, applied_records)
        for position, i in enumerate(applied_indices):
            results[i] = rolled_back[position]

    return ChangeSetApplyResult(success=False, file_changes=tuple(results), error_message=error_message)


def apply_change_set(
    project_root: Path | str,
    orch_dir: Path | str,
    run_id: str,
    step_id: str,
    change_set: ChangeSet,
) -> ChangeSetApplyResult:
    """Convenience, single-call wrapper: `prepare_change_set` then
    `apply_prepared_change_set`, with no intermediate persistence point.

    `orch.executor` does NOT use this for an actual run -- it calls the
    two phases directly so it can durably persist the `PREPARED` records
    on `RunRecord` in between (see module docstring). This wrapper exists
    for simpler callers/tests that do not need that durability point.
    """
    prepare_result = prepare_change_set(project_root, orch_dir, run_id, step_id, change_set)
    if not prepare_result.success:
        return ChangeSetApplyResult(success=False, file_changes=(), error_message=prepare_result.error_message)
    return apply_prepared_change_set(project_root, change_set, prepare_result.file_changes)


def rollback_file_changes(
    project_root: Path | str, file_changes: tuple[FileChangeRecord, ...]
) -> tuple[FileChangeRecord, ...]:
    """Undo every entry of `file_changes`, in REVERSE order, restoring exact bytes.

    Only ever acts on records with `application_status == APPLIED` -- see
    module docstring "ROLLBACK HONESTY". A record that is still `PREPARED`
    or is `FAILED` was never written, so it is returned unchanged (rollback
    is correctly a no-op for it, not an error). An `edit`/`delete` restores
    the backed-up original bytes; a `create` (never `existed_before`) is
    simply removed. Returns a NEW tuple (same length and order as the
    input) with each `APPLIED` record's `rollback_status` updated to
    `COMPLETED` or `FAILED` -- never silently drops a record, and never
    claims `COMPLETED` for a restore that actually raised.
    """
    root = Path(project_root).resolve()
    results_by_original_index: dict[int, FileChangeRecord] = {}

    for index, record in reversed(list(enumerate(file_changes))):
        if record.application_status != FileApplicationStatus.APPLIED:
            results_by_original_index[index] = record
            continue
        try:
            target = root / record.relative_path
            if record.existed_before:
                if not record.backup_location:
                    raise InvalidChangeSetError(
                        f"'{record.relative_path}' has no backup location to restore from."
                    )
                original_bytes = Path(record.backup_location).read_bytes()
                tmp_path = target.with_name(f"{target.name}.orch-rollback-{uuid.uuid4().hex}")
                tmp_path.write_bytes(original_bytes)
                os.replace(tmp_path, target)
            else:
                if target.exists() or target.is_symlink():
                    target.unlink()
            results_by_original_index[index] = dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED)
        except OSError:
            results_by_original_index[index] = dataclasses.replace(
                record, rollback_status=RollbackStatus.FAILED
            )

    return tuple(results_by_original_index[i] for i in range(len(file_changes)))

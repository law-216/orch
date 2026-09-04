"""Conservative, filesystem-only recovery from a hard-crashed `orch start`.

`orch.executor.start_run` already handles every IN-PROCESS failure mode
(a failed step, `KeyboardInterrupt`) by rolling back its own applied file
changes before returning -- see that module. What it cannot handle is a
HARD crash: the process itself killed, the terminal closed, or the
machine losing power mid-execution. This module is what makes THAT
recoverable, using exactly the durable pre-mutation journal and exact-byte
backups `orch.file_application`/`orch.run_state` already write BEFORE any
project file is touched -- see `orch.executor`'s "DURABLE PRE-MUTATION
JOURNAL". Nothing here invents a new persistence mechanism; it only reads
what is already there and reconciles it conservatively.

RECOVERY NEVER RE-EXECUTES ANYTHING: this module never calls a provider
(Claude/Codex), never generates another `ChangeSet`, never runs a
`CommandSpec`, and never resumes plan work of any kind. It is exclusively
about making the project's FILESYSTEM state safe again -- restoring an
Orch-applied file to its pre-run bytes when that is provably safe, and
otherwise refusing to touch it. See `_recover_one_file` for the one place
any project file is ever written or removed here.

CONSERVATIVE PER-FILE SAFETY (the core rule, applied uniformly to
edit/create/delete -- see `_recover_edit`/`_recover_create`/
`_recover_delete`): a file is only ever automatically restored/removed
when its CURRENT on-disk content still hashes to exactly what Orch itself
last wrote (`FileChangeRecord.after_hash`) or, for a delete, is still
absent. If the current content matches neither what Orch wrote NOR the
original (already reconciled) content, something else touched it since
the crash -- a human, an editor, another process -- and this module
refuses to overwrite it, marking that path for manual attention instead.
This is the same rule for the "already restored, just missing its journal
update" case and the "someone edited it after the crash" case: both are
just different observed current-hash outcomes of one comparison, so
idempotence and user-edit-protection fall out of the SAME logic rather
than being two separate code paths that could disagree.

IDEMPOTENCE: every decision here is re-derivable purely from the CURRENT
file content plus the already-durable `FileChangeRecord` -- never from
"what recovery did last time" tracked anywhere else. Re-running
`orch recover RUN_ID` after a crash DURING a previous recovery attempt
(some files already fixed, `RunRecord` not yet re-saved to reflect it, or
saved but the lock not yet released) reconciles cleanly: an already-
restored file is detected via the same hash comparison and left alone
(reported as already resolved, not re-written); the lock is only ever
released once every applied file for this run is resolved.

DURABLE, INCREMENTAL PERSISTENCE: exactly like `orch.executor`, this
module calls `orch.run_state.save_run` after EVERY individual file's
recovery decision, not once at the end -- a second crash during recovery
itself leaves an accurate, resumable journal, never a batch of unsaved
decisions.

LOCK RELEASE IS THE LAST STEP, ALWAYS: `orch.execution_lock`'s lock is
only released once the `RunRecord` has already been durably saved in its
final, fully-reconciled state -- see `orch.execution_lock`'s module
docstring "STALENESS". `orch.executor.start_run` follows the identical
persist-then-conditionally-release discipline for a NORMAL (in-process)
failure/cancellation, not just this module: if that run's own rollback
did not fully complete either (a `FileChangeRecord` left
`RollbackStatus.FAILED`), the executor deliberately leaves its lock held
too -- an unresolved recovery state looks the same to a subsequent `orch
start` whether it came from a hard crash or an in-process rollback
failure, and both are resolved the same way, through this module. If
recovery cannot safely resolve every applied file (a conflicting external
edit), the lock is deliberately left in place here as well: a new `orch
start` against this project must never begin while a prior execution's
recovery is unresolved. The SAME lock file already used to enforce "one
active execution per project" is reused as this blocker too -- see module
docstring below and `orch.execution_lock`; no second, parallel "is
recovery pending" flag is introduced.

WHAT THIS DOES NOT COVER: a test/build/lint command a step ran before the
crash may have already caused its OWN external side effects (writing
other files, network calls, whatever the launched process itself did) --
see `orch.command_execution`'s "SIDE-EFFECT LIMITATION". Recovery only
ever reconciles Orch's own `ChangeSet`-applied file mutations; it has no
way to know about, and does not attempt to undo, anything a command
process did on its own.

RECOVERY MUST NOT ATTACK A LIVE ORCH RUN: `RunRecord.status == RUNNING`
plus a present execution lock is also exactly what a perfectly healthy,
CURRENTLY EXECUTING `orch start` looks like -- not just a crash. Before
this module ever treats those facts as "the owner crashed", it uses
`orch.process_liveness` to check whether the lock's recorded
`process_id` (on the lock's recorded `host`, if that can be confirmed to
be THIS machine) is still alive:

    ALIVE   -> refuse recovery outright. Nothing is read from or written
               to any project file, the `RunRecord` is not touched, and
               the execution lock is not touched.
    UNKNOWN -> refuse recovery outright, identically to ALIVE (see
               `orch.process_liveness`'s "FAIL CLOSED" -- a liveness
               check that could not be confidently answered is NEVER
               treated as evidence of a crash).
    DEAD    -> only now does this module treat the run as a genuine
               crash and proceed.

This check applies whenever the current execution lock's `run_id` matches
the run being recovered -- including an already-terminal run (`SUCCEEDED`/
`FAILED`/`CANCELLED`) that still holds a lock, since the process that owns
it might simply not have reached its own `release_execution_lock` call
yet (see `orch.execution_lock`'s persist-then-release ordering) rather
than having actually crashed. AGE of the lock's `acquired_at` is never
used as crash evidence anywhere in this module.

NO MATCHING LOCK IS NOT CRASH EVIDENCE EITHER: `RunRecord.status` alone
(e.g. `RUNNING`) is never trusted as proof of a crash, in either
direction. If the run being recovered has any genuinely unresolved
`APPLIED` file change (see `_applied_paths_needing_recovery`) or still
LOOKS actively interrupted (a non-terminal status), Orch requires a
MATCHING execution lock (`lock.run_id == run_id`) with a proven-`DEAD`
owner before it will act at all -- see `recover_run`'s gating. A MISSING
lock means Orch has no owner metadata whatsoever to check liveness
against (the original process might simply still be about to acquire it,
or might already be running with it lost some other way); a lock
belonging to a DIFFERENT run means another Orch execution currently owns
this project. Neither is treated as "safe to proceed" -- both fail closed
(`NO_MATCHING_EXECUTION_LOCK` / `PROJECT_OWNED_BY_ANOTHER_EXECUTION`),
and the other run's lock, if any, is never read for more than its
identity and never written to. A `SUCCEEDED` run is the one deliberate
exception: it never has anything for this module to write regardless
(see `_reconcile_terminal_run`), so a `SUCCEEDED` run with no matching
lock needs no ownership evidence at all -- there is nothing to protect.

HOST SAFETY / DIFFERENT-HOST LOCKS: if the lock records a `host` that does
not match this machine's own hostname, a local PID check proves nothing
(PID namespaces are per-machine) -- this is always treated as `UNKNOWN`
liveness, never inferred as dead merely because the process cannot be
found locally. A lock acquired on a genuinely different machine (a
shared/networked project directory) can therefore currently only be
resolved by a human, on that machine -- a documented limitation, not an
oversight. A `host` of `None` (the recording process could not determine
its own hostname via `orch.process_liveness.current_host` at acquire
time) is treated EXACTLY the same way -- `UNKNOWN`, never "assume this
machine" -- see `_resolve_liveness`'s docstring for the concrete
shared-storage failure mode this closes: without this, a `None` host
recorded on one machine could be silently matched against an unrelated
process that happens to reuse the same PID on a DIFFERENT machine,
producing a false `DEAD` verdict.

CONCURRENT RECOVERY MUTEX: two `orch recover` invocations against the
same project must never both act at once -- see `orch.recovery_claim`,
a second, independent atomic exclusive-create primitive (like
`orch.execution_lock`, but scoped to serializing RECOVERY ITSELF). The
SAME claim file is also acquired by `orch approve`/`orch resume`/
`orch reject` (see `orch.executor`'s "CONCURRENCY") -- so a live claim
encountered here may belong to one of those operations, not necessarily
another recovery attempt; refusal messages are worded accordingly. A
recovery claim is acquired (see `_claim_recovery_or_refuse`) only AFTER
the execution lock's owner has already been proven dead (or was never
this run's own lock to begin with), and is ALWAYS released once this
call's recovery attempt concludes (fully resolved or left needing manual
attention) -- see module docstring "RECOVERY-CLAIM CRASH" for what
happens if the recovery attempt ITSELF crashes.

RECOVERY-CLAIM CRASH: if `orch recover` itself is hard-killed mid-attempt,
its own recovery claim is left behind (the execution lock, separately,
also remains -- nothing was fully resolved). A LATER `orch recover` call
applies the exact same liveness discipline to the claim's own
`process_id`: a live claim owner refuses (`RECOVERY_ALREADY_IN_PROGRESS`);
a dead one is reclaimed via `orch.recovery_claim.clear_dead_recovery_claim`
(which re-verifies the claim has not changed since it was inspected,
closing the window against clearing a legitimate new claim); an unknown
one fails closed, refusing exactly like a live one.

COMMAND-STEP HARD CRASH: a `run_tests`/`run_build`/`run_linter` step
launches a real child process via `orch.command_execution.execute_command_spec`
(see that module). If Orch's own process is hard-killed while that child
is still running, the child MAY keep running independently (OS/process-
group dependent) and could still be reading or writing project files.
This milestone does not persist a durably-checkable child-process
identity (see `_command_step_may_still_be_running`'s docstring for why),
so it cannot prove such a child has stopped -- rather than invent a fake
guarantee, `_recover_applied_files` refuses ALL automatic file recovery
for the entire run whenever its current step is a command-bearing step
that was left `RUNNING`, reporting every previously-`APPLIED` file as
needing manual attention and leaving the execution lock in place. This is
deliberately coarser than per-file recovery elsewhere in this module --
see that function's docstring.

INTENTIONAL PAUSE VS. CRASH: `RunStatus.WAITING_FOR_APPROVAL` plus a
present execution lock is ALSO exactly what a run durably, deliberately
paused for human approval looks like (see `orch.executor`'s "AUTOMATIC
STEPS BEFORE APPROVAL" and "PROJECT MUST REMAIN RESERVED WHILE WAITING")
-- not just an interrupted `RUNNING` execution. `orch start`/`orch resume`
are EXPECTED to exit normally after creating such a pause, so the
process recorded on the lock legitimately becomes `DEAD` in the
completely ordinary case, not a crashed one. `recover_run` checks for
this FIRST, before any liveness-based crash-recovery logic runs at all
(see `_is_valid_intentional_pause`): a coherent pause is reported as
"nothing to recover" without ever touching a file, the `RunRecord`, or
the execution lock -- the lock must stay held so the project remains
reserved for `orch approve`/`orch reject`/`orch resume`, exactly as if
recovery had never been invoked.

GENUINELY CORRUPTED WAITING STATES: this short-circuit is narrow on
purpose -- see `_is_valid_intentional_pause`/`_has_failed_rollback_evidence`.
Any inconsistency (a `REJECTED` approval that somehow left the run
`WAITING_FOR_APPROVAL` anyway -- see `orch.executor.reject_run`'s
docstring for how a hard crash mid-rejection produces exactly this
state -- a missing pause checkpoint, a `FileChangeRecord` already showing
`RollbackStatus.FAILED`, or an execution lock that does not match this
run) is NEVER treated as an intentional pause. It falls straight through
to the same liveness-gated crash-recovery logic used for a genuinely
interrupted `RUNNING` run, completely unweakened -- which, for the
mid-rejection case specifically, correctly finishes the interrupted
rollback and finalizes the run as `FAILED` (never `SUCCEEDED`).
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

from orch.approval_model import ApprovalStatus
from orch.change_set import FileChangeOperation
from orch.errors import RunNotFoundError, RunStateCorruptionError
from orch.execution_lock import (
    ExecutionLock,
    ExecutionLockCorruptionError,
    ExecutionLockOwnershipError,
    read_execution_lock,
    release_execution_lock,
)
from orch.file_application import run_backup_dir
from orch.permissions import is_path_within_root
from orch.process_liveness import ProcessLiveness, check_process_liveness, current_host
from orch.project_loader import LoadedProject, load_initialized_project
from orch.recovery_claim import (
    RecoveryClaim,
    RecoveryClaimCorruptionError,
    RecoveryClaimHeldError,
    RecoveryClaimOwnershipError,
    acquire_recovery_claim,
    clear_dead_recovery_claim,
    release_recovery_claim,
)
from orch.run_loader import load_run
from orch.run_model import (
    DirectoryChangeRecord,
    FileApplicationStatus,
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    StepStatus,
    transition_run,
    transition_step,
)
from orch.run_state import save_run

_TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
)

_INTERRUPTION_MESSAGE = (
    "Execution was interrupted before it could finish (no controlled shutdown occurred) "
    "and was recovered by 'orch recover'."
)

_COMMAND_INTERRUPTION_MESSAGE = (
    "Execution was interrupted during an external command. Orch cannot prove the child "
    "process has stopped, so automatic file recovery was not performed."
)

LivenessChecker = Callable[[int], ProcessLiveness]


# ---------------------------------------------------------------------------
# Recovery eligibility (read-only)
# ---------------------------------------------------------------------------


class RecoveryRefusalCode(str, Enum):
    """A stable, GUI-switchable reason `orch recover` refused before doing anything."""

    RUN_NOT_FOUND = "run_not_found"
    RUN_STATE_CORRUPT = "run_state_corrupt"
    PROJECT_IDENTITY_MISMATCH = "project_identity_mismatch"
    OWNER_PROCESS_ALIVE = "owner_process_alive"
    OWNER_LIVENESS_UNKNOWN = "owner_liveness_unknown"
    NO_MATCHING_EXECUTION_LOCK = "no_matching_execution_lock"
    PROJECT_OWNED_BY_ANOTHER_EXECUTION = "project_owned_by_another_execution"
    RECOVERY_ALREADY_IN_PROGRESS = "recovery_already_in_progress"
    RECOVERY_CLAIM_CORRUPT = "recovery_claim_corrupt"


@dataclass(frozen=True)
class RecoveryRefusal:
    code: RecoveryRefusalCode
    message: str


@dataclass(frozen=True)
class RecoveryEligibility:
    """Whether `orch recover` may act on `run_id`, without having acted yet.

    `lock` is the project's CURRENT execution lock, if any and if
    readable -- purely informational context (which run, if any, currently
    owns it); never used here to decide `eligible`. `lock_unreadable` is
    True when a lock file exists but could not be parsed -- recovery still
    proceeds for the run's own file changes in that case, but never
    attempts to touch a lock it cannot confirm ownership of (see
    `orch.execution_lock`'s "OWNERSHIP").
    """

    run: RunRecord | None
    refusals: tuple[RecoveryRefusal, ...]
    lock: ExecutionLock | None = None
    lock_unreadable: bool = False

    @property
    def eligible(self) -> bool:
        return not self.refusals


# ---------------------------------------------------------------------------
# Recovery outcome (the result of actually acting)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoveryOutcome:
    """The complete, structured result of one `recover_run` call.

    `attempted` is False exactly when `eligibility.eligible` is False --
    nothing was read from or written to any project file, and `run` is
    whatever was loaded (possibly `None`) purely for diagnostic display.

    `recovered_paths`: files this call itself just restored/removed.
    `already_resolved_paths`: files found already safely resolved --
    either a prior successful rollback/recovery (`RollbackStatus.COMPLETED`
    already), or this call's own hash comparison proving the current bytes
    already match the safe target state (see module docstring
    "IDEMPOTENCE"). `manual_attention_paths`: files this call could not
    safely resolve automatically -- a conflicting external change, a
    missing/corrupted backup, or a path that is no longer safe to operate
    on; see `orch.executor`'s `RollbackStatus.FAILED` semantics, reused
    here unchanged rather than inventing a parallel status. `lock_released`
    is True only when this call itself released the project's execution
    lock (a fresh reconciliation for a stale lock counts, exactly like
    freshly restoring a file counts as "recovered", not "already
    resolved").
    """

    attempted: bool
    eligibility: RecoveryEligibility
    run: RunRecord | None
    recovered_paths: tuple[str, ...] = ()
    already_resolved_paths: tuple[str, ...] = ()
    manual_attention_paths: tuple[str, ...] = ()
    lock_released: bool = False
    message: str = ""

    @property
    def fully_resolved(self) -> bool:
        """True when this run needs no further attention: either nothing
        ever needed recovering, or everything that did was resolved this
        call (or already had been) with nothing left requiring a human.
        """
        return self.attempted and not self.manual_attention_paths


# ---------------------------------------------------------------------------
# Per-file recovery
# ---------------------------------------------------------------------------


class _RecoveryFileOutcome(str, Enum):
    ALREADY_RESOLVED = "already_resolved"
    RECOVERED = "recovered"
    MANUAL_ATTENTION = "manual_attention"


@dataclass(frozen=True)
class _FileRecoveryResult:
    record: FileChangeRecord
    outcome: _RecoveryFileOutcome
    detail: str = ""


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _already_resolved(record: FileChangeRecord, *, detail: str) -> _FileRecoveryResult:
    return _FileRecoveryResult(
        record=dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED),
        outcome=_RecoveryFileOutcome.ALREADY_RESOLVED,
        detail=detail,
    )


def _recovered(record: FileChangeRecord) -> _FileRecoveryResult:
    return _FileRecoveryResult(
        record=dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED),
        outcome=_RecoveryFileOutcome.RECOVERED,
    )


def _manual_attention(record: FileChangeRecord, *, detail: str) -> _FileRecoveryResult:
    return _FileRecoveryResult(
        record=dataclasses.replace(record, rollback_status=RollbackStatus.FAILED),
        outcome=_RecoveryFileOutcome.MANUAL_ATTENTION,
        detail=detail,
    )


def _validate_recovery_target(project_root: Path, relative_path: str) -> Path | None:
    """Re-resolve and re-check `relative_path` from scratch -- never trust
    that a path was safe merely because it was valid during the original
    run (see module docstring and `orch.file_application._validate_target`,
    whose checks this deliberately mirrors independently rather than
    importing, exactly like every other Orch safety-critical module
    re-validates paths on its own instead of trusting an earlier check).

    Returns `None` (never raises) for anything unsafe -- callers must
    treat that as a per-file manual-attention outcome, not abort the
    entire recovery attempt.
    """
    normalized = relative_path.replace("\\", "/")
    if not normalized or normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        return None
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if parts[0] == ".orch":
        return None

    candidate = project_root / relative_path
    if not is_path_within_root(project_root, candidate):
        return None
    return candidate


def _validate_backup(orch_dir: Path, run_id: str, record: FileChangeRecord) -> Path | None:
    """Return the backup file's `Path` if it is safe to trust, else `None`.

    Requires: `backup_location`/`pre_change_hash` present, the resolved
    backup path lies inside THIS run's own backup area
    (`orch.file_application.run_backup_dir`) with no symlink/junction
    escape, the backup is a real file (not a symlink itself), and its
    bytes hash to exactly `pre_change_hash`. Never fabricates original
    content when any of this fails -- see module docstring.
    """
    if not record.backup_location or not record.pre_change_hash:
        return None

    backup_path = Path(record.backup_location)
    expected_root = run_backup_dir(orch_dir, run_id).resolve()
    try:
        resolved_backup = backup_path.resolve()
    except OSError:
        return None
    if resolved_backup != expected_root and expected_root not in resolved_backup.parents:
        return None
    if backup_path.is_symlink() or not backup_path.is_file():
        return None

    try:
        data = backup_path.read_bytes()
    except OSError:
        return None
    if _hash_bytes(data) != record.pre_change_hash:
        return None
    return backup_path


def _write_bytes_atomically(target: Path, data: bytes) -> None:
    tmp_path = target.with_name(f"{target.name}.orch-recover-{uuid.uuid4().hex}")
    tmp_path.write_bytes(data)
    os.replace(tmp_path, target)


def _recover_create(target: Path, record: FileChangeRecord) -> _FileRecoveryResult:
    """A file Orch itself created -- safe to remove only if it still exists
    with EXACTLY the content Orch wrote (`after_hash`); already-absent is
    the correct post-rollback state and is reconciled as a no-op.
    """
    if target.is_symlink():
        return _manual_attention(record, detail="a symlink now exists at this path")
    if not target.exists():
        return _already_resolved(record, detail="already absent")

    try:
        current_hash = _hash_bytes(target.read_bytes())
    except OSError as exc:
        return _manual_attention(record, detail=f"could not read current file: {exc}")

    if current_hash != record.after_hash:
        return _manual_attention(
            record, detail="current content differs from what Orch created; may have been modified"
        )

    try:
        target.unlink()
    except OSError as exc:
        return _manual_attention(record, detail=f"could not remove file: {exc}")
    return _recovered(record)


def _recover_edit(orch_dir: Path, run_id: str, target: Path, record: FileChangeRecord) -> _FileRecoveryResult:
    """A file Orch edited -- restore original bytes only if current content
    still matches exactly what Orch wrote (`after_hash`); if it already
    matches the original (`pre_change_hash`), a prior recovery attempt
    already succeeded and only the journal needs reconciling.
    """
    if target.is_symlink():
        return _manual_attention(record, detail="a symlink now exists at this path")
    if not target.is_file():
        return _manual_attention(record, detail="file is missing; cannot safely verify or restore it")

    try:
        current_hash = _hash_bytes(target.read_bytes())
    except OSError as exc:
        return _manual_attention(record, detail=f"could not read current file: {exc}")

    if current_hash == record.pre_change_hash:
        return _already_resolved(record, detail="current content already matches the original")

    if current_hash != record.after_hash:
        return _manual_attention(
            record,
            detail="current content matches neither Orch's applied version nor the original; "
            "an external change was detected",
        )

    backup_path = _validate_backup(orch_dir, run_id, record)
    if backup_path is None:
        return _manual_attention(record, detail="backup is missing or failed integrity checks")

    try:
        _write_bytes_atomically(target, backup_path.read_bytes())
        restored_hash = _hash_bytes(target.read_bytes())
    except OSError as exc:
        return _manual_attention(record, detail=f"could not restore backup: {exc}")

    if restored_hash != record.pre_change_hash:
        return _manual_attention(record, detail="restored content does not match the original backup hash")
    return _recovered(record)


def _recover_delete(orch_dir: Path, run_id: str, target: Path, record: FileChangeRecord) -> _FileRecoveryResult:
    """A file Orch deleted -- restore from backup only if the path is still
    absent; a file already present matching the original is reconciled as
    already-resolved, a DIFFERENT file present is left untouched.
    """
    if target.is_symlink():
        return _manual_attention(record, detail="a symlink now exists at this path")

    if target.exists():
        try:
            current_hash = _hash_bytes(target.read_bytes())
        except OSError as exc:
            return _manual_attention(record, detail=f"could not read current file: {exc}")
        if current_hash == record.pre_change_hash:
            return _already_resolved(record, detail="already restored")
        return _manual_attention(record, detail="a different file now exists at this path; will not overwrite it")

    backup_path = _validate_backup(orch_dir, run_id, record)
    if backup_path is None:
        return _manual_attention(record, detail="backup is missing or failed integrity checks")

    try:
        _write_bytes_atomically(target, backup_path.read_bytes())
        restored_hash = _hash_bytes(target.read_bytes())
    except OSError as exc:
        return _manual_attention(record, detail=f"could not restore backup: {exc}")

    if restored_hash != record.pre_change_hash:
        return _manual_attention(record, detail="restored content does not match the original backup hash")
    return _recovered(record)


def _recover_one_file(project_root: Path, orch_dir: Path, run_id: str, record: FileChangeRecord) -> _FileRecoveryResult:
    """Dispatch one `FileChangeRecord` to its operation-specific recovery.

    Records that never reached `APPLIED` (still `PREPARED`, or `FAILED`
    during the original run) are left exactly alone -- Orch never
    successfully changed that file, so there is nothing to recover (see
    module docstring and `orch.file_application`'s "ROLLBACK HONESTY",
    which this mirrors). A record already `RollbackStatus.COMPLETED` is
    likewise a no-op -- already resolved by an earlier in-process rollback
    or a prior recovery attempt.
    """
    if record.application_status != FileApplicationStatus.APPLIED:
        return _already_resolved(record, detail="never applied")
    if record.rollback_status == RollbackStatus.COMPLETED:
        return _already_resolved(record, detail="already completed")

    target = _validate_recovery_target(project_root, record.relative_path)
    if target is None:
        return _manual_attention(record, detail="path is no longer safe to operate on")

    try:
        operation = FileChangeOperation(record.operation)
    except ValueError:
        return _manual_attention(record, detail=f"unrecognized operation '{record.operation}'")

    if operation == FileChangeOperation.CREATE:
        return _recover_create(target, record)
    if operation == FileChangeOperation.EDIT:
        return _recover_edit(orch_dir, run_id, target, record)
    return _recover_delete(orch_dir, run_id, target, record)


# ---------------------------------------------------------------------------
# Per-directory recovery -- see `orch.directory_application` module
# docstring and this module's own "CONSERVATIVE PER-FILE SAFETY", extended
# for `create_directory` steps.
# ---------------------------------------------------------------------------


class _DirRecoveryOutcome(str, Enum):
    ALREADY_RESOLVED = "already_resolved"
    RECOVERED = "recovered"
    MANUAL_ATTENTION = "manual_attention"


@dataclass(frozen=True)
class _DirRecoveryResult:
    record: DirectoryChangeRecord
    outcome: _DirRecoveryOutcome
    detail: str = ""


def _dir_already_resolved(record: DirectoryChangeRecord, *, detail: str) -> _DirRecoveryResult:
    return _DirRecoveryResult(
        record=dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED),
        outcome=_DirRecoveryOutcome.ALREADY_RESOLVED,
        detail=detail,
    )


def _dir_recovered(record: DirectoryChangeRecord) -> _DirRecoveryResult:
    return _DirRecoveryResult(
        record=dataclasses.replace(record, rollback_status=RollbackStatus.COMPLETED),
        outcome=_DirRecoveryOutcome.RECOVERED,
    )


def _dir_manual_attention(record: DirectoryChangeRecord, *, detail: str) -> _DirRecoveryResult:
    return _DirRecoveryResult(
        record=dataclasses.replace(record, rollback_status=RollbackStatus.FAILED),
        outcome=_DirRecoveryOutcome.MANUAL_ATTENTION,
        detail=detail,
    )


def _recover_one_directory(project_root: Path, record: DirectoryChangeRecord) -> _DirRecoveryResult:
    """Reconcile one `DirectoryChangeRecord` for an interrupted run --
    mirrors `_recover_one_file`'s dispatch, but for directories.

    A record that never reached `APPLIED` (still `PREPARED` -- a crash
    happened between the durable pre-mutation journal write and the actual
    `mkdir` call) is left exactly alone: Orch never successfully created
    it, so there is nothing to undo (see `orch.directory_application`'s
    "PREPARE" phase and this module's identical rule for `FileChangeRecord`).

    `existed_before=True` is NEVER touched, unconditionally, regardless of
    `application_status` or current filesystem state -- Orch did not
    create this directory, so recovery must never remove it (see
    `orch.directory_application`'s "IDEMPOTENT, NEVER DESTRUCTIVE").

    Otherwise (Orch created it, `APPLIED`): absent -> already resolved;
    empty -> recovered (removed, undoing the creation exactly like an
    interrupted run's other mutations); non-empty -> manual attention,
    NEVER `rmtree` -- something (a later step's file not yet reconciled at
    the time this is called, or external content) is inside it. See
    `_recover_applied_files`'s two-pass ordering for why the file pass
    always runs first, so a "later step's file" case is already resolved
    by the time this executes in the normal path.
    """
    if record.application_status != FileApplicationStatus.APPLIED:
        return _dir_already_resolved(record, detail="never applied")
    if record.rollback_status == RollbackStatus.COMPLETED:
        return _dir_already_resolved(record, detail="already completed")
    if record.existed_before:
        return _dir_already_resolved(record, detail="Orch did not create this directory")

    target = _validate_recovery_target(project_root, record.relative_path)
    if target is None:
        return _dir_manual_attention(record, detail="path is no longer safe to operate on")

    if target.is_symlink():
        return _dir_manual_attention(record, detail="a symlink now exists at this path")
    if not target.exists():
        return _dir_already_resolved(record, detail="already absent")
    if not target.is_dir():
        return _dir_manual_attention(record, detail="a non-directory now exists at this path")

    try:
        if any(target.iterdir()):
            return _dir_manual_attention(record, detail="directory is not empty; will not remove its content")
        target.rmdir()
    except OSError as exc:
        return _dir_manual_attention(record, detail=f"could not remove directory: {exc}")
    return _dir_recovered(record)


# ---------------------------------------------------------------------------
# Run-level orchestration
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _replace_step_file_changes(run: RunRecord, step_id: str, file_changes: tuple[FileChangeRecord, ...]) -> RunRecord:
    new_steps = tuple(
        dataclasses.replace(s, file_changes=file_changes) if s.step_id == step_id else s for s in run.steps
    )
    return dataclasses.replace(run, steps=new_steps)


def _replace_step_directory_changes(
    run: RunRecord, step_id: str, directory_changes: tuple[DirectoryChangeRecord, ...]
) -> RunRecord:
    new_steps = tuple(
        dataclasses.replace(s, directory_changes=directory_changes) if s.step_id == step_id else s for s in run.steps
    )
    return dataclasses.replace(run, steps=new_steps)


def _command_step_may_still_be_running(run: RunRecord) -> bool:
    """True if `run`'s current step is a command-bearing step left `RUNNING`
    -- meaning a launched subprocess may still be executing project code
    with no durable proof it has stopped (see module docstring
    "COMMAND-STEP HARD CRASH"). This milestone does not persist a
    separately-checkable child-process identity (no `process_id`/
    `started_at` is captured for a launched command until
    `orch.command_execution.execute_command_spec` returns and the step
    is marked `SUCCEEDED`/`FAILED` -- see that module, unchanged by this
    hardening pass), so this check is necessarily coarse: ANY command
    step found `RUNNING` blocks automatic file recovery for the WHOLE
    run, not just that step's own targets, rather than assume anything
    about the child's current state.
    """
    current_id = run.current_step_id
    if current_id is None:
        return False
    step = next((s for s in run.steps if s.step_id == current_id), None)
    if step is None:
        return False
    return step.status == StepStatus.RUNNING and step.command_spec is not None


def _finalize_interrupted_run(run: RunRecord, *, manual_attention: bool, reason: str = _INTERRUPTION_MESSAGE) -> RunRecord:
    """Bring a non-terminal (`READY`/`RUNNING`/`WAITING_FOR_APPROVAL`) run to
    a terminal state -- see module docstring "INTERRUPTED RUN
    FINALIZATION". The current step, if still `RUNNING`, is marked `FAILED`
    first (never left falsely `RUNNING`); the run itself moves to `FAILED`
    (or `CANCELLED` if it was still `READY` -- `RunStatus.READY`'s only
    legal terminal transition, see `orch.run_model`'s transition table --
    nothing ever mutated a project file for a `READY` run in the first
    place). Never reports the original task as having succeeded. `reason`
    lets a caller (see `_refuse_due_to_possible_active_command`) supply a
    more specific interruption message than the generic default.
    """
    updated = run
    current_id = run.current_step_id
    if current_id is not None:
        current_step = next((s for s in run.steps if s.step_id == current_id), None)
        if current_step is not None and current_step.status == StepStatus.RUNNING:
            new_step = dataclasses.replace(
                current_step,
                status=transition_step(current_step.status, StepStatus.FAILED),
                completed_at=_utc_now_iso(),
                error_message=reason,
            )
            new_steps = tuple(new_step if s.step_id == current_id else s for s in run.steps)
            updated = dataclasses.replace(updated, steps=new_steps)

    target_status = RunStatus.CANCELLED if run.status == RunStatus.READY else RunStatus.FAILED
    message = reason
    if manual_attention:
        message += " One or more file changes require manual attention; see recovery output."

    return dataclasses.replace(
        updated,
        status=transition_run(updated.status, target_status),
        completed_at=_utc_now_iso(),
        error_message=message,
    )


def _release_lock_if_owned(loaded: LoadedProject, run_id: str, lock: ExecutionLock | None) -> bool:
    if lock is None or lock.run_id != run_id:
        return False
    try:
        release_execution_lock(loaded.orch_dir, run_id=run_id)
    except (ExecutionLockOwnershipError, OSError):
        return False
    return True


def _applied_paths_needing_recovery(run: RunRecord) -> tuple[str, ...]:
    file_paths = (
        record.relative_path
        for step in run.steps
        for record in step.file_changes
        if record.application_status == FileApplicationStatus.APPLIED and record.rollback_status != RollbackStatus.COMPLETED
    )
    # `existed_before=True` directory records are never recovery targets --
    # see `_recover_one_directory` -- so they never make a run "look like"
    # it needs directory recovery on their own.
    dir_paths = (
        record.relative_path
        for step in run.steps
        for record in step.directory_changes
        if record.application_status == FileApplicationStatus.APPLIED
        and not record.existed_before
        and record.rollback_status != RollbackStatus.COMPLETED
    )
    return tuple(file_paths) + tuple(dir_paths)


def _has_failed_rollback_evidence(run: RunRecord) -> bool:
    """True if ANY `FileChangeRecord` across `run` already shows
    `RollbackStatus.FAILED` -- concrete evidence of an unresolved
    mutation/recovery problem that a clean intentional pause should never
    exhibit (see `recover_run`'s "INTENTIONAL PAUSE IS NOT A CRASH": a
    `WAITING_FOR_APPROVAL` run only ever gets here having succeeded or
    paused cleanly -- nothing was ever rolled back for it). Its presence
    means something is inconsistent, so recovery must fall through to the
    normal, liveness-gated path rather than assume the pause is fine.
    """
    return any(
        record.rollback_status == RollbackStatus.FAILED for step in run.steps for record in step.file_changes
    )


def _is_valid_intentional_pause(run: RunRecord) -> bool:
    """True if `run`'s `WAITING_FOR_APPROVAL` state is internally coherent
    -- a genuine, durable pause `orch.executor` itself created, not a
    corrupted or tampered-with state.

    Requires: a current step exists and is itself `WAITING_FOR_APPROVAL`
    with an `approval_id`; that `ApprovalRequest` exists, belongs to this
    exact `run_id`/`plan_id`/`step_id`, and is `PENDING` or `APPROVED`
    (never `REJECTED` -- a rejection always finalizes the run away from
    `WAITING_FOR_APPROVAL`, so a `REJECTED` approval coexisting with this
    status is itself a sign of an interrupted/inconsistent rejection, not
    a clean pause -- see `orch.executor.reject_run`); and a durable pause
    fingerprint was captured. This intentionally does NOT re-verify the
    approval's full binding against the live `PlanStep` (targets,
    `command_spec`) -- this module has no `ProjectPlan` loaded, and that
    level of verification is `orch.executor.resume_run`'s job, not
    crash-recovery's; this check only needs to establish "is there
    coherent evidence of an intentional pause," not "is it safe to
    resume."
    """
    current_id = run.current_step_id
    if current_id is None or run.pause_fingerprint is None:
        return False
    step = next((s for s in run.steps if s.step_id == current_id), None)
    if step is None or step.status != StepStatus.WAITING_FOR_APPROVAL or step.approval_id is None:
        return False
    approval = next((a for a in run.approval_requests if a.approval_id == step.approval_id), None)
    if approval is None or approval.status == ApprovalStatus.REJECTED:
        return False
    return approval.run_id == run.run_id and approval.plan_id == run.plan_id and approval.step_id == step.step_id


def _refuse_due_to_possible_active_command(loaded: LoadedProject, run: RunRecord) -> RecoveryOutcome:
    """See module docstring "COMMAND-STEP HARD CRASH": the run's current
    step is a command-bearing step that was left `RUNNING`, so NO file is
    read, hashed, restored, or removed here -- every previously-`APPLIED`
    file across the whole run is reported as needing manual attention,
    the run is finalized (bookkeeping only -- this never touches a
    project file) with a specific reason, and the execution lock is left
    in place.
    """
    manual = _applied_paths_needing_recovery(run)
    finalized = _finalize_interrupted_run(run, manual_attention=True, reason=_COMMAND_INTERRUPTION_MESSAGE)
    save_run(loaded.orch_dir, finalized)

    eligibility = RecoveryEligibility(run=run, refusals=())
    return RecoveryOutcome(
        attempted=True,
        eligibility=eligibility,
        run=finalized,
        manual_attention_paths=manual,
        lock_released=False,
        message=_COMMAND_INTERRUPTION_MESSAGE,
    )


def _recover_applied_files(loaded: LoadedProject, run: RunRecord, lock: ExecutionLock | None, *, interrupted: bool) -> RecoveryOutcome:
    """Reconcile every `APPLIED` `FileChangeRecord` across `run`'s steps.

    Persists `run` after each step whose records actually changed (never
    batched to the end -- see module docstring "DURABLE, INCREMENTAL
    PERSISTENCE"), then -- only if `interrupted` -- finalizes the run/step
    status itself, and only THEN (last) attempts to release the execution
    lock, and only if nothing here required manual attention.

    If `interrupted` and the run's current step is a command-bearing step
    left `RUNNING`, delegates entirely to
    `_refuse_due_to_possible_active_command` instead -- see module
    docstring "COMMAND-STEP HARD CRASH".
    """
    if interrupted and _command_step_may_still_be_running(run):
        return _refuse_due_to_possible_active_command(loaded, run)

    recovered: list[str] = []
    already: list[str] = []
    manual: list[str] = []
    current_run = run

    for step in run.steps:
        if not step.file_changes:
            continue
        new_records = list(step.file_changes)
        changed = False
        for index, record in enumerate(step.file_changes):
            if record.application_status != FileApplicationStatus.APPLIED:
                continue
            result = _recover_one_file(loaded.root, loaded.orch_dir, run.run_id, record)
            if result.record != record:
                new_records[index] = result.record
                changed = True
            if result.outcome == _RecoveryFileOutcome.RECOVERED:
                recovered.append(record.relative_path)
            elif result.outcome == _RecoveryFileOutcome.ALREADY_RESOLVED:
                already.append(record.relative_path)
            else:
                manual.append(record.relative_path)
        if changed:
            current_run = _replace_step_file_changes(current_run, step.step_id, tuple(new_records))
            save_run(loaded.orch_dir, current_run)

    # DIRECTORY PASS -- deliberately AFTER every file above, and in GLOBAL
    # REVERSE creation order (steps in their recorded execution order,
    # flattened across the whole run, then reversed) -- see
    # `orch.directory_application`'s "ORDERING (creation)" and
    # `_recover_one_directory`'s docstring. This guarantees that by the
    # time a directory's emptiness is checked, any file a LATER step
    # created inside it has already been reconciled by the file pass
    # above, and any NESTED directory created after it (necessarily
    # processed earlier in this reversed pass) has already been removed
    # if it was safe to do so. Persisted after EVERY individual directory
    # decision, not batched -- mirrors this module's "DURABLE, INCREMENTAL
    # PERSISTENCE" for files, at even finer granularity (safe: a directory
    # decision is cheap and independent of its siblings once file recovery
    # already completed).
    per_step_dirs: dict[str, list[DirectoryChangeRecord]] = {
        step.step_id: list(step.directory_changes) for step in current_run.steps if step.directory_changes
    }
    flattened: list[tuple[str, int, DirectoryChangeRecord]] = [
        (step_id, i, record) for step_id, records in per_step_dirs.items() for i, record in enumerate(records)
    ]
    for step_id, i, record in reversed(flattened):
        if record.application_status != FileApplicationStatus.APPLIED:
            continue
        result = _recover_one_directory(loaded.root, record)
        if result.outcome == _DirRecoveryOutcome.RECOVERED:
            recovered.append(record.relative_path)
        elif result.outcome == _DirRecoveryOutcome.ALREADY_RESOLVED:
            already.append(record.relative_path)
        else:
            manual.append(record.relative_path)
        if result.record != record:
            per_step_dirs[step_id][i] = result.record
            current_run = _replace_step_directory_changes(current_run, step_id, tuple(per_step_dirs[step_id]))
            save_run(loaded.orch_dir, current_run)

    if interrupted:
        current_run = _finalize_interrupted_run(current_run, manual_attention=bool(manual))
        save_run(loaded.orch_dir, current_run)

    lock_released = False
    if not manual:
        lock_released = _release_lock_if_owned(loaded, current_run.run_id, lock)

    eligibility = RecoveryEligibility(run=run, refusals=())
    return RecoveryOutcome(
        attempted=True,
        eligibility=eligibility,
        run=current_run,
        recovered_paths=tuple(recovered),
        already_resolved_paths=tuple(already),
        manual_attention_paths=tuple(manual),
        lock_released=lock_released,
    )


def _reconcile_terminal_run(loaded: LoadedProject, run: RunRecord, lock: ExecutionLock | None, *, note: str) -> RecoveryOutcome:
    """A `SUCCEEDED` run needs no file recovery at all -- its changes were
    the intended outcome and must never be rolled back merely because
    `orch recover` was run (see module docstring and requirement "STALE
    LOCK + TERMINAL RUN"). The only thing that can possibly need
    reconciling is a stale execution lock left behind by a process that
    crashed after finishing but before releasing it.
    """
    lock_released = _release_lock_if_owned(loaded, run.run_id, lock)
    eligibility = RecoveryEligibility(run=run, refusals=())
    return RecoveryOutcome(
        attempted=True,
        eligibility=eligibility,
        run=run,
        lock_released=lock_released,
        message=note,
    )


def _perform_recovery(loaded: LoadedProject, run: RunRecord, lock: ExecutionLock | None) -> RecoveryOutcome:
    if run.status == RunStatus.SUCCEEDED:
        return _reconcile_terminal_run(
            loaded, run, lock, note="Run already succeeded; its changes were retained, not rolled back."
        )
    interrupted = run.status not in _TERMINAL_RUN_STATUSES
    return _recover_applied_files(loaded, run, lock, interrupted=interrupted)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _project_identity_matches(run: RunRecord, project_root: Path) -> bool:
    try:
        run_root = Path(run.project_root).resolve()
    except OSError:
        return False
    resolved = project_root.resolve()
    if os.name == "nt":
        run_root = Path(os.path.normcase(str(run_root)))
        resolved = Path(os.path.normcase(str(resolved)))
    return run_root == resolved


def _safe_peek_lock(orch_dir: Path) -> tuple[ExecutionLock | None, bool]:
    try:
        return read_execution_lock(orch_dir), False
    except ExecutionLockCorruptionError:
        return None, True


def _resolve_liveness(host: str | None, pid: int, checker: LivenessChecker) -> ProcessLiveness:
    """See module docstrings "RECOVERY MUST NOT ATTACK A LIVE ORCH RUN" and
    "DIFFERENT-HOST LOCKS". A recorded `host` that does not match this
    machine's own hostname makes local PID inspection meaningless --
    always `UNKNOWN` in that case, never inferred as dead merely because
    the process cannot be found locally.

    `host is None` (the recording process could not determine its own
    hostname at acquire time -- see `orch.process_liveness.current_host`)
    is ALSO always `UNKNOWN`, never "assume the same machine". A project
    can live on shared/removable/networked storage accessed from more
    than one machine; if a `None` host were matched against THIS
    machine's local PID namespace, a coincidentally-reused PID on a
    completely different machine could produce a false `DEAD` verdict --
    letting recovery overwrite a file some other, still-running process
    on that other machine is legitimately still writing. This trades a
    narrow inconvenience (a transient local `socket.gethostname()`
    failure at acquire time makes that one lock/claim require manual
    clearing) for closing that hole -- see module docstring "HOST
    SAFETY".
    """
    if host is None or host != current_host():
        return ProcessLiveness.UNKNOWN
    return checker(pid)


def _claim_recovery_or_refuse(
    loaded: LoadedProject, run_id: str, checker: LivenessChecker
) -> tuple[RecoveryClaim | None, RecoveryRefusal | None]:
    """Atomically acquire the project's recovery claim (`orch.recovery_claim`).

    Reclaims a claim whose owner has been PROVEN `DEAD` (never merely
    old -- see module docstring "RECOVERY-CLAIM CRASH") and retries the
    atomic acquire once. Returns `(claim, None)` on success, or
    `(None, refusal)` if a live/unknown claim owner blocks this attempt,
    or the claim is corrupt.
    """
    host = current_host()
    for _ in range(2):  # one direct attempt, one retry after a successful reclaim
        try:
            claim = acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=host)
            return claim, None
        except RecoveryClaimHeldError as exc:
            liveness = _resolve_liveness(exc.claim.host, exc.claim.process_id, checker)
            if liveness == ProcessLiveness.DEAD:
                try:
                    clear_dead_recovery_claim(loaded.orch_dir, exc.claim)
                except RecoveryClaimOwnershipError:
                    pass  # someone else already reclaimed/replaced it -- retry the acquire below
                continue
            refusal = RecoveryRefusal(
                RecoveryRefusalCode.RECOVERY_ALREADY_IN_PROGRESS,
                # This claim is shared with `orch approve`/`orch resume`/`orch reject`
                # (see `orch.executor`'s "CONCURRENCY") -- the current holder may not
                # actually be a recovery attempt, so the message must not claim it is.
                f"Another Orch recovery/approval/resume operation is already in progress for this "
                f"project (process {exc.claim.process_id}, run '{exc.claim.run_id}').",
            )
            return None, refusal
        except RecoveryClaimCorruptionError as exc:
            return None, RecoveryRefusal(RecoveryRefusalCode.RECOVERY_CLAIM_CORRUPT, str(exc))

    refusal = RecoveryRefusal(
        RecoveryRefusalCode.RECOVERY_ALREADY_IN_PROGRESS,
        "Could not determine recovery claim state after reclaiming a dead attempt; try again.",
    )
    return None, refusal


def recover_run(
    project_root: Path | str,
    run_id: str,
    *,
    process_liveness_checker: LivenessChecker = check_process_liveness,
) -> RecoveryOutcome:
    """Recover a project's filesystem state after a possible hard crash of
    a prior `orch start` for run `run_id`, and reconcile the project
    execution lock if it is safe to do so.

    Raises exactly what `orch.project_loader.load_initialized_project`
    raises for an uninitialized project -- a caller-visible setup error,
    not a recovery outcome (mirrors `orch.executor.start_run`). Every
    other condition -- an unknown/corrupt run, a project-identity
    mismatch, an owner process that is still alive or whose liveness is
    unknown, a concurrent recovery already in progress, nothing needing
    recovery, a partial/incomplete recovery, or a fully successful one --
    is reported as data via `RecoveryOutcome`, never raised.

    `process_liveness_checker`, when given, replaces
    `orch.process_liveness.check_process_liveness` -- this is how tests
    inject a scripted liveness result without ever inspecting a real OS
    process (mirrors `orch.executor.start_run`'s identical
    `change_generators` parameter).

    NEVER calls a provider, generates a `ChangeSet`, executes a
    `CommandSpec`, or resumes plan work -- see module docstring.
    """
    loaded = load_initialized_project(project_root)
    lock, lock_unreadable = _safe_peek_lock(loaded.orch_dir)

    try:
        run = load_run(loaded.orch_dir, run_id)
    except (RunNotFoundError, RunStateCorruptionError) as exc:
        code = (
            RecoveryRefusalCode.RUN_NOT_FOUND
            if isinstance(exc, RunNotFoundError)
            else RecoveryRefusalCode.RUN_STATE_CORRUPT
        )
        eligibility = RecoveryEligibility(
            run=None, refusals=(RecoveryRefusal(code, str(exc)),), lock=lock, lock_unreadable=lock_unreadable
        )
        return RecoveryOutcome(attempted=False, eligibility=eligibility, run=None)

    if not _project_identity_matches(run, loaded.root):
        refusal = RecoveryRefusal(
            RecoveryRefusalCode.PROJECT_IDENTITY_MISMATCH,
            f"Run '{run_id}' belongs to project '{run.project_root}', not '{loaded.root}'.",
        )
        eligibility = RecoveryEligibility(run=run, refusals=(refusal,), lock=lock, lock_unreadable=lock_unreadable)
        return RecoveryOutcome(attempted=False, eligibility=eligibility, run=run)

    # INTENTIONAL PAUSE IS NOT A CRASH -- see module docstring "INTENTIONAL
    # PAUSE VS. CRASH". A `WAITING_FOR_APPROVAL` run with a coherent
    # pending/approved approval, a durable pause checkpoint, and a
    # matching execution lock is `orch.executor.start_run`/`resume_run`
    # deliberately stopping and handing control back to a human -- never
    # treated as a crash merely because its process has since exited (see
    # `orch.executor`'s "PROJECT MUST REMAIN RESERVED WHILE WAITING"). This
    # short-circuit reports "nothing to recover" WITHOUT touching a single
    # file, the `RunRecord`, or the execution lock, and ONLY fires when
    # EVERY one of those conditions holds -- any inconsistency (a
    # `REJECTED` approval that somehow left the run `WAITING_FOR_APPROVAL`
    # anyway, a missing pause checkpoint, a `FileChangeRecord` already
    # showing `RollbackStatus.FAILED`, or a lock that does not match) falls
    # straight through to the SAME liveness-gated crash-recovery logic
    # below, unweakened -- see module docstring "GENUINELY CORRUPTED
    # WAITING STATES".
    if (
        run.status == RunStatus.WAITING_FOR_APPROVAL
        and not lock_unreadable
        and lock is not None
        and lock.run_id == run_id
        and _is_valid_intentional_pause(run)
        and not _has_failed_rollback_evidence(run)
    ):
        eligibility = RecoveryEligibility(run=run, refusals=())
        return RecoveryOutcome(
            attempted=True,
            eligibility=eligibility,
            run=run,
            message=(
                "This run is intentionally paused, waiting for human approval -- not a crash. "
                "Use 'orch approve'/'orch reject' and then 'orch resume' to continue."
            ),
        )

    # RECOVERY MUST NOT ATTACK A LIVE ORCH RUN -- see module docstring.
    #
    # `owns_current_lock` is True only when the CURRENT execution lock is
    # actually THIS run's own -- the ONLY situation where Orch has
    # trustworthy owner metadata (`process_id`/`host`) to check liveness
    # against. A lock that exists but cannot be parsed is treated the same
    # as "might be this run's own, might not be" -- fail closed rather
    # than assume it is safe to ignore.
    #
    # `needs_file_recovery` is True when `run` has at least one `APPLIED`
    # file change that is not yet `RollbackStatus.COMPLETED` -- i.e. there
    # is actual, consequential work this call might do (write bytes,
    # remove a file, or reconcile a stale matching lock). A run with
    # NOTHING left to resolve (a `SUCCEEDED` run with no lock, or a
    # `FAILED`/`CANCELLED` run whose rollback already fully completed) has
    # nothing for this gate to protect, and needs no ownership evidence at
    # all -- see also the "TERMINAL RUN EXCEPTION": `recover_run` still
    # reports `RecoveryOutcome` data (informational, e.g. "already
    # succeeded"), never a refusal, in that case.
    #
    # Deliberately EXCLUDES `SUCCEEDED`: `RollbackStatus.NOT_APPLICABLE` is
    # both a SUCCEEDED run's own correct, PERMANENT terminal state for
    # every applied change (intentionally never rolled back -- see
    # `orch.run_model.RollbackStatus`) AND what a FAILED/CANCELLED run
    # looks like before its rollback was ever attempted -- the SAME raw
    # field value means opposite things depending on `run.status`.
    # `_perform_recovery` never touches a project file for a `SUCCEEDED`
    # run regardless (see `_reconcile_terminal_run`), so there is nothing
    # for this gate to protect there even when that field is set.
    owns_current_lock = lock is not None and lock.run_id == run_id
    non_terminal = run.status not in _TERMINAL_RUN_STATUSES
    needs_file_recovery = run.status != RunStatus.SUCCEEDED and bool(_applied_paths_needing_recovery(run))

    if lock_unreadable:
        # An unreadable lock could be THIS run's own -- there is no way to
        # tell -- so it fails closed universally, regardless of whether
        # this run looks terminal or has anything left to resolve.
        refusal = RecoveryRefusal(
            RecoveryRefusalCode.OWNER_LIVENESS_UNKNOWN,
            "The project's execution lock could not be read, so Orch cannot confirm the "
            "original process has stopped. Refusing automatic recovery; inspect "
            ".orch/state/locks/execution.json manually.",
        )
        eligibility = RecoveryEligibility(run=run, refusals=(refusal,), lock=lock, lock_unreadable=lock_unreadable)
        return RecoveryOutcome(attempted=False, eligibility=eligibility, run=run)

    if owns_current_lock:
        # Trustworthy, matching ownership metadata exists -- this is the
        # ONLY situation in which Orch may ever conclude a crash occurred.
        liveness = _resolve_liveness(lock.host, lock.process_id, process_liveness_checker)
        if liveness != ProcessLiveness.DEAD:
            if liveness == ProcessLiveness.ALIVE:
                code = RecoveryRefusalCode.OWNER_PROCESS_ALIVE
                message = (
                    f"Run '{run_id}' is still owned by an active Orch process (process "
                    f"{lock.process_id}). Refusing recovery -- no files were changed."
                )
            else:
                code = RecoveryRefusalCode.OWNER_LIVENESS_UNKNOWN
                host_note = f" on host '{lock.host}'" if lock.host else ""
                message = (
                    f"Orch could not determine whether the process that owns run '{run_id}' "
                    f"(process {lock.process_id}{host_note}) has stopped. Refusing automatic "
                    "recovery rather than act underneath a possibly still-active execution."
                )
            eligibility = RecoveryEligibility(
                run=run, refusals=(RecoveryRefusal(code, message),), lock=lock, lock_unreadable=lock_unreadable
            )
            return RecoveryOutcome(attempted=False, eligibility=eligibility, run=run)
        # else: DEAD -- proceed to claim + perform_recovery below.

    elif non_terminal or needs_file_recovery:
        # No matching lock (either none at all, or one belonging to a
        # DIFFERENT run), yet this run either still LOOKS actively
        # interrupted (non-terminal status) or has genuinely unresolved
        # file changes -- there is no trustworthy evidence at all that no
        # live execution still owns this project. Fail closed: this is
        # NOT the same as a hard-crash signal, and RunStatus alone (e.g.
        # `RUNNING`) is never treated as proof of a crash. Never touches
        # the OTHER run's lock, if any.
        if lock is None:
            code = RecoveryRefusalCode.NO_MATCHING_EXECUTION_LOCK
            message = (
                f"Run '{run_id}' has no matching execution lock, so Orch cannot confirm the "
                "original process has stopped or that no other execution currently owns this "
                "project. Refusing automatic recovery -- no files were changed."
            )
        else:
            code = RecoveryRefusalCode.PROJECT_OWNED_BY_ANOTHER_EXECUTION
            message = (
                f"This project's execution lock is currently held by a different run "
                f"('{lock.run_id}', process {lock.process_id}), not '{run_id}'. Refusing automatic "
                "recovery -- no files were changed, and the other run's lock was not touched."
            )
        eligibility = RecoveryEligibility(
            run=run, refusals=(RecoveryRefusal(code, message),), lock=lock, lock_unreadable=lock_unreadable
        )
        return RecoveryOutcome(attempted=False, eligibility=eligibility, run=run)
    # else: terminal, nothing left needing recovery, no matching lock --
    # nothing for this call to protect; proceed straight through (e.g. a
    # SUCCEEDED run with no lock at all -- see `_reconcile_terminal_run`,
    # which reports this as nothing-to-do without touching any file).

    # CONCURRENT RECOVERY MUTEX -- acquired only once every prior gate has
    # already decided this attempt is otherwise going to act. Uses its OWN
    # independent liveness gating for a possibly-crashed PRIOR recovery
    # attempt -- see module docstring "RECOVERY-CLAIM CRASH".
    claim, claim_refusal = _claim_recovery_or_refuse(loaded, run_id, process_liveness_checker)
    if claim_refusal is not None:
        eligibility = RecoveryEligibility(
            run=run, refusals=(claim_refusal,), lock=lock, lock_unreadable=lock_unreadable
        )
        return RecoveryOutcome(attempted=False, eligibility=eligibility, run=run)

    try:
        # RE-CHECK relevant state after claim: state may have changed
        # between the initial inspection above and exclusive recovery
        # ownership -- re-read the execution lock fresh rather than reuse
        # the earlier snapshot.
        fresh_lock, fresh_lock_unreadable = _safe_peek_lock(loaded.orch_dir)
        outcome = _perform_recovery(loaded, run, fresh_lock)

        if fresh_lock_unreadable and not outcome.lock_released and not outcome.manual_attention_paths:
            note = (
                "The project's execution lock file could not be read and was left untouched; "
                "inspect .orch/state/locks/execution.json manually if 'orch start' continues to refuse."
            )
            outcome = dataclasses.replace(outcome, message=(outcome.message + " " + note).strip())
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass

    return outcome

"""Provider-independent run state machine: `RunRecord`, `RunStepState`, and
their valid status transitions.

This is pure state modeling -- creating a `RunRecord` here never causes
anything to execute (see `orch.run_creation.create_run_from_plan`, the only
place one is built, and `orch.run_state`/`orch.run_loader` for
persistence). No executor exists yet; a future one is expected to be the
only code that ever calls `transition_run`/`transition_step` to advance a
saved run.

STATE TRANSITIONS are centralized here rather than left to callers so a
future GUI's buttons can rely on `can_transition_run`/`can_transition_step`
without re-deriving the rules, and so nonsensical transitions (`succeeded
-> running`, `cancelled -> succeeded`) are structurally impossible rather
than merely discouraged by convention.

FUTURE ROLLBACK FOUNDATION: `FileChangeRecord`/`RollbackStatus` reserve the
shape a future executor will need to track what changed and how to undo
it, WITHOUT this milestone creating any actual backup or computing any
real pre-change hash -- every `RunStepState` this milestone ever builds
(see `orch.run_creation`) has an empty `file_changes` tuple, since nothing
here ever changes a file.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from enum import Enum

from orch.approval_model import ApprovalRequest, ApprovalStatus
from orch.command_spec import CommandSpec
from orch.errors import InvalidCommandSpecError, InvalidRunTransitionError, RunStateCorruptionError
from orch.snapshot_fingerprint import SnapshotFingerprint

RUN_STATE_SCHEMA_VERSION = 1


class RunStatus(str, Enum):
    """The lifecycle of one `RunRecord`."""

    READY = "ready"
    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StepStatus(str, Enum):
    """The lifecycle of one `RunStepState`."""

    PENDING = "pending"
    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


# Every status is a terminal, non-branching dead end unless explicitly
# listed here. `SUCCEEDED`/`FAILED`/`CANCELLED` map to an empty set for
# both runs and steps -- once reached, nothing (including re-cancelling or
# "succeeding" a cancelled run) may change it again.
_RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.READY: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.RUNNING: frozenset(
        {RunStatus.WAITING_FOR_APPROVAL, RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
    ),
    RunStatus.WAITING_FOR_APPROVAL: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED}),
    RunStatus.SUCCEEDED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}

_STEP_TRANSITIONS: dict[StepStatus, frozenset[StepStatus]] = {
    StepStatus.PENDING: frozenset({StepStatus.RUNNING, StepStatus.SKIPPED, StepStatus.CANCELLED}),
    StepStatus.RUNNING: frozenset(
        {StepStatus.WAITING_FOR_APPROVAL, StepStatus.SUCCEEDED, StepStatus.FAILED, StepStatus.CANCELLED}
    ),
    StepStatus.WAITING_FOR_APPROVAL: frozenset({StepStatus.RUNNING, StepStatus.SKIPPED, StepStatus.CANCELLED}),
    StepStatus.SUCCEEDED: frozenset(),
    StepStatus.FAILED: frozenset(),
    StepStatus.SKIPPED: frozenset(),
    StepStatus.CANCELLED: frozenset(),
}


def can_transition_run(current: RunStatus, target: RunStatus) -> bool:
    return target in _RUN_TRANSITIONS.get(current, frozenset())


def transition_run(current: RunStatus, target: RunStatus) -> RunStatus:
    """Return `target` if the transition is valid, else raise `InvalidRunTransitionError`."""
    if not can_transition_run(current, target):
        raise InvalidRunTransitionError(f"Run cannot transition from '{current.value}' to '{target.value}'.")
    return target


def can_transition_step(current: StepStatus, target: StepStatus) -> bool:
    return target in _STEP_TRANSITIONS.get(current, frozenset())


def transition_step(current: StepStatus, target: StepStatus) -> StepStatus:
    """Return `target` if the transition is valid, else raise `InvalidRunTransitionError`."""
    if not can_transition_step(current, target):
        raise InvalidRunTransitionError(f"Step cannot transition from '{current.value}' to '{target.value}'.")
    return target


def decide_approval(
    request: ApprovalRequest, *, approved: bool, decided_at: str, note: str | None = None
) -> ApprovalRequest:
    """Return a new `ApprovalRequest` with `status` decided.

    Raises `InvalidRunTransitionError` if `request` is not `PENDING` --
    an approval may only ever be decided once (see
    `orch.approval_model`'s "IMMUTABLE ONCE DECIDED"); a caller (see
    `orch.approval_service`) must check `status` itself first and treat a
    repeated decide as a no-op/report, never call this on an
    already-decided request expecting it to silently succeed. Nothing here
    executes anything; deciding an approval is still just state.
    """
    if request.status != ApprovalStatus.PENDING:
        raise InvalidRunTransitionError(
            f"Approval '{request.approval_id}' is already '{request.status.value}' and cannot be decided again."
        )
    new_status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
    return dataclasses.replace(request, status=new_status, decided_at=decided_at, decision_note=note)


class RollbackStatus(str, Enum):
    """Whether a file change (once a future executor makes one) has been rolled back."""

    NOT_APPLICABLE = "not_applicable"
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class FileApplicationStatus(str, Enum):
    """Where one `FileChangeRecord` sits in `orch.file_application`'s
    prepare-then-apply sequence -- independent of `RollbackStatus`, which
    only becomes meaningful once a record reaches `APPLIED` and is later
    undone.

    `PREPARED`: backed up (exact original bytes saved, `pre_change_hash`
    computed) but NOT YET written -- this is the durable state a
    `RunRecord` is saved with BEFORE any project file is touched (see
    `orch.executor`'s "DURABLE JOURNAL" and `orch.file_application`'s
    module docstring). A record can remain `PREPARED` forever if a LATER
    change in the same `ChangeSet` fails first (see `apply_prepared_change_set`)
    -- its backup still exists on disk but was never needed.

    `APPLIED`: the write/delete actually completed -- `after_hash` is set
    (except for a `delete`, which has none).

    `FAILED`: the final immediate-pre-write safety check (see
    `orch.file_application`'s "FINAL FILE-WRITE RACE") or the write/delete
    itself failed -- this file was NEVER mutated.
    """

    PREPARED = "prepared"
    APPLIED = "applied"
    FAILED = "failed"


_FILE_CHANGE_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "relative_path",
        "operation",
        "existed_before",
        "pre_change_hash",
        "backup_location",
        "after_hash",
        "application_status",
        "rollback_status",
        "content_changed",
    }
)


@dataclass(frozen=True)
class FileChangeRecord:
    """A record of one file `orch.file_application` changed, for rollback.

    `existed_before` distinguishes a file that already existed (an
    `edit`/`delete`, with `pre_change_hash`/`backup_location` set from an
    exact-byte backup) from one Orch itself created (a `create`, where
    `pre_change_hash`/`backup_location` are `None` -- there is nothing to
    back up, and rollback is simply removing the file). `after_hash` is
    set once the change has actually been written to disk (`None` for a
    `delete`, and `None` for any record still `PREPARED`/`FAILED` -- see
    `FileApplicationStatus`). `application_status` and `rollback_status`
    are deliberately separate fields: a record only ever becomes eligible
    for a MEANINGFUL `rollback_status` once it reaches `APPLIED` --
    rolling back a `PREPARED` (never written) or `FAILED` (never written)
    record would be a no-op that could misleadingly look like recovery
    action was taken.
    """

    relative_path: str
    operation: str
    existed_before: bool = False
    pre_change_hash: str | None = None
    backup_location: str | None = None
    after_hash: str | None = None
    application_status: FileApplicationStatus = FileApplicationStatus.PREPARED
    rollback_status: RollbackStatus = RollbackStatus.NOT_APPLICABLE
    # Only meaningful once `application_status == APPLIED` (like
    # `rollback_status`) -- set by `orch.file_application._apply_one`:
    # `True` for create/delete (existence itself changed), or
    # `pre_change_hash != after_hash` for an edit. Defaults `True` for a
    # still-`PREPARED`/`FAILED` record, where it is not yet meaningful --
    # see this milestone's "NO-CONTENT-CHANGE REPRESENTATION". Distinct
    # from a new `FileApplicationStatus` member on purpose: several call
    # sites already branch on `application_status == APPLIED` for
    # rollback-eligibility, and a boolean flag cannot change any of that
    # existing behavior by construction.
    content_changed: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "relative_path": self.relative_path,
            "operation": self.operation,
            "existed_before": self.existed_before,
            "pre_change_hash": self.pre_change_hash,
            "backup_location": self.backup_location,
            "after_hash": self.after_hash,
            "application_status": self.application_status.value,
            "rollback_status": self.rollback_status.value,
            "content_changed": self.content_changed,
        }

    @staticmethod
    def from_dict(data: object) -> "FileChangeRecord":
        if not isinstance(data, dict):
            raise RunStateCorruptionError(f"Malformed file change record: {data!r}")
        unexpected = sorted(set(data.keys()) - _FILE_CHANGE_RECORD_KEYS)
        if unexpected:
            raise RunStateCorruptionError(f"Unexpected field(s) in file change record: {', '.join(unexpected)}.")
        relative_path = data.get("relative_path")
        if not isinstance(relative_path, str) or not relative_path:
            raise RunStateCorruptionError("File change record is missing a non-empty 'relative_path'.")
        operation = data.get("operation")
        if not isinstance(operation, str) or not operation:
            raise RunStateCorruptionError("File change record is missing a non-empty 'operation'.")
        existed_before = data.get("existed_before", False)
        if not isinstance(existed_before, bool):
            raise RunStateCorruptionError("File change record field 'existed_before' must be a boolean.")
        pre_change_hash = data.get("pre_change_hash")
        if pre_change_hash is not None and not isinstance(pre_change_hash, str):
            raise RunStateCorruptionError("File change record field 'pre_change_hash' must be a string or null.")
        backup_location = data.get("backup_location")
        if backup_location is not None and not isinstance(backup_location, str):
            raise RunStateCorruptionError("File change record field 'backup_location' must be a string or null.")
        after_hash = data.get("after_hash")
        if after_hash is not None and not isinstance(after_hash, str):
            raise RunStateCorruptionError("File change record field 'after_hash' must be a string or null.")
        raw_application_status = data.get("application_status", FileApplicationStatus.PREPARED.value)
        if raw_application_status not in {s.value for s in FileApplicationStatus}:
            raise RunStateCorruptionError(
                f"File change record has an unrecognized application_status {raw_application_status!r}."
            )
        raw_rollback_status = data.get("rollback_status", RollbackStatus.NOT_APPLICABLE.value)
        if raw_rollback_status not in {s.value for s in RollbackStatus}:
            raise RunStateCorruptionError(f"File change record has an unrecognized rollback_status {raw_rollback_status!r}.")

        raw_content_changed = data.get("content_changed")
        if raw_content_changed is None:
            # Pre-dates this milestone's "content_changed" field -- derive
            # conservatively rather than fail closed (purely additive,
            # informational data): a create/delete always changed
            # existence; an edit changed content iff its hash actually
            # differs; anything not yet APPLIED defaults True (never
            # meaningful yet).
            if operation in ("create", "delete") or pre_change_hash is None or after_hash is None:
                content_changed = True
            else:
                content_changed = pre_change_hash != after_hash
        elif isinstance(raw_content_changed, bool):
            content_changed = raw_content_changed
        else:
            raise RunStateCorruptionError("File change record field 'content_changed' must be a boolean.")

        return FileChangeRecord(
            relative_path=relative_path,
            operation=operation,
            existed_before=existed_before,
            pre_change_hash=pre_change_hash,
            backup_location=backup_location,
            after_hash=after_hash,
            application_status=FileApplicationStatus(raw_application_status),
            rollback_status=RollbackStatus(raw_rollback_status),
            content_changed=content_changed,
        )


_DIRECTORY_CHANGE_RECORD_KEYS: frozenset[str] = frozenset(
    {"relative_path", "existed_before", "application_status", "rollback_status"}
)


@dataclass(frozen=True)
class DirectoryChangeRecord:
    """A record of one directory `orch.directory_application` created (or
    found already present) for rollback/crash-recovery purposes -- the
    directory analogue of `FileChangeRecord`, deliberately simpler: a
    directory has no content/hash to capture, only whether it existed
    before this run touched it.

    `existed_before=True` means Orch found this directory already present
    (idempotent no-op, `create_directory`'s "mkdir -p" semantics) --
    recovery/rollback must NEVER remove such a record's directory
    regardless of its later state, since Orch never created it (see
    `orch.directory_application`/`orch.crash_recovery`'s "ROLLBACK
    HONESTY" analogue). `existed_before=False` means Orch itself created
    it this run; only THOSE records are ever eligible for removal, and
    only when the directory is empty at removal time -- see
    `orch.directory_application.rollback_directory_changes`.
    """

    relative_path: str
    existed_before: bool = False
    application_status: FileApplicationStatus = FileApplicationStatus.PREPARED
    rollback_status: RollbackStatus = RollbackStatus.NOT_APPLICABLE

    def to_dict(self) -> dict[str, object]:
        return {
            "relative_path": self.relative_path,
            "existed_before": self.existed_before,
            "application_status": self.application_status.value,
            "rollback_status": self.rollback_status.value,
        }

    @staticmethod
    def from_dict(data: object) -> "DirectoryChangeRecord":
        if not isinstance(data, dict):
            raise RunStateCorruptionError(f"Malformed directory change record: {data!r}")
        unexpected = sorted(set(data.keys()) - _DIRECTORY_CHANGE_RECORD_KEYS)
        if unexpected:
            raise RunStateCorruptionError(f"Unexpected field(s) in directory change record: {', '.join(unexpected)}.")
        relative_path = data.get("relative_path")
        if not isinstance(relative_path, str) or not relative_path:
            raise RunStateCorruptionError("Directory change record is missing a non-empty 'relative_path'.")
        existed_before = data.get("existed_before", False)
        if not isinstance(existed_before, bool):
            raise RunStateCorruptionError("Directory change record field 'existed_before' must be a boolean.")
        raw_application_status = data.get("application_status", FileApplicationStatus.PREPARED.value)
        if raw_application_status not in {s.value for s in FileApplicationStatus}:
            raise RunStateCorruptionError(
                f"Directory change record has an unrecognized application_status {raw_application_status!r}."
            )
        raw_rollback_status = data.get("rollback_status", RollbackStatus.NOT_APPLICABLE.value)
        if raw_rollback_status not in {s.value for s in RollbackStatus}:
            raise RunStateCorruptionError(
                f"Directory change record has an unrecognized rollback_status {raw_rollback_status!r}."
            )
        return DirectoryChangeRecord(
            relative_path=relative_path,
            existed_before=existed_before,
            application_status=FileApplicationStatus(raw_application_status),
            rollback_status=RollbackStatus(raw_rollback_status),
        )


_MAX_CAPTURED_COMMAND_OUTPUT_CHARS = 200_000

_COMMAND_RESULT_KEYS: frozenset[str] = frozenset(
    {
        "argv",
        "cwd",
        "return_code",
        "started_at",
        "completed_at",
        "stdout",
        "stderr",
        "timed_out",
        "stdout_truncated",
        "stderr_truncated",
    }
)


@dataclass(frozen=True)
class CommandResult:
    """The structured, bounded result of one `orch.command_execution.execute_command_spec`
    call -- durable enough for a future GUI to show test/build output.

    `stdout`/`stderr` are bounded to `_MAX_CAPTURED_COMMAND_OUTPUT_CHARS`;
    `stdout_truncated`/`stderr_truncated` record when that bound was hit,
    so a truncated capture is never mistaken for the process's complete
    output. `return_code` is `None` exactly when `timed_out` is True (the
    process was killed rather than exiting normally).
    """

    argv: tuple[str, ...]
    cwd: str
    return_code: int | None
    started_at: str
    completed_at: str
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "argv": list(self.argv),
            "cwd": self.cwd,
            "return_code": self.return_code,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
        }

    @staticmethod
    def from_dict(data: object) -> "CommandResult":
        if not isinstance(data, dict):
            raise RunStateCorruptionError(f"Malformed command result: {data!r}")
        unexpected = sorted(set(data.keys()) - _COMMAND_RESULT_KEYS)
        if unexpected:
            raise RunStateCorruptionError(f"Unexpected field(s) in command result: {', '.join(unexpected)}.")

        raw_argv = data.get("argv")
        if not isinstance(raw_argv, list) or not raw_argv or not all(isinstance(a, str) for a in raw_argv):
            raise RunStateCorruptionError("Command result field 'argv' must be a non-empty list of strings.")
        cwd = data.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            raise RunStateCorruptionError("Command result is missing a non-empty 'cwd'.")
        return_code = data.get("return_code")
        if return_code is not None and not isinstance(return_code, int):
            raise RunStateCorruptionError("Command result field 'return_code' must be an integer or null.")
        started_at = data.get("started_at")
        if not isinstance(started_at, str) or not started_at:
            raise RunStateCorruptionError("Command result is missing a non-empty 'started_at'.")
        completed_at = data.get("completed_at")
        if not isinstance(completed_at, str) or not completed_at:
            raise RunStateCorruptionError("Command result is missing a non-empty 'completed_at'.")
        stdout = data.get("stdout", "")
        if not isinstance(stdout, str):
            raise RunStateCorruptionError("Command result field 'stdout' must be a string.")
        stderr = data.get("stderr", "")
        if not isinstance(stderr, str):
            raise RunStateCorruptionError("Command result field 'stderr' must be a string.")
        timed_out = data.get("timed_out", False)
        if not isinstance(timed_out, bool):
            raise RunStateCorruptionError("Command result field 'timed_out' must be a boolean.")
        stdout_truncated = data.get("stdout_truncated", False)
        if not isinstance(stdout_truncated, bool):
            raise RunStateCorruptionError("Command result field 'stdout_truncated' must be a boolean.")
        stderr_truncated = data.get("stderr_truncated", False)
        if not isinstance(stderr_truncated, bool):
            raise RunStateCorruptionError("Command result field 'stderr_truncated' must be a boolean.")

        return CommandResult(
            argv=tuple(raw_argv),
            cwd=cwd,
            return_code=return_code,
            started_at=started_at,
            completed_at=completed_at,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )


_RUN_STEP_STATE_KEYS: frozenset[str] = frozenset(
    {
        "step_id",
        "status",
        "started_at",
        "completed_at",
        "error_message",
        "approval_id",
        "command_spec",
        "command_requires_replan",
        "command_result",
        "file_changes",
        "directory_changes",
    }
)


@dataclass(frozen=True)
class RunStepState:
    """One `PlanStep`'s execution state within a `RunRecord`.

    References its `PlanStep` only by `step_id` -- the plan content itself
    always stays on the `PersistedPlan` a `RunRecord.plan_id` points back
    to, never duplicated here. `command_spec` is always `None` for any
    `RunStepState` built by `orch.run_creation.create_run_from_plan` in
    this milestone -- nothing converts a v1 `PlanStep.proposed_command`
    into a `CommandSpec` (see `orch.command_spec`'s "SCHEMA-VERSION
    DECISION"). `command_requires_replan` mirrors whether the step has a
    `proposed_command` at all; the actual safety gate is
    `orch.execution_preflight.ExecutionPreflight`, which already refuses
    eligibility for a plan with any command-bearing step, so a `RunRecord`
    that exists at all has `command_requires_replan=False` on every step.
    """

    step_id: str
    status: StepStatus = StepStatus.PENDING
    started_at: str | None = None
    completed_at: str | None = None
    error_message: str = ""
    approval_id: str | None = None
    command_spec: CommandSpec | None = None
    command_requires_replan: bool = False
    command_result: CommandResult | None = None
    file_changes: tuple[FileChangeRecord, ...] = ()
    directory_changes: tuple[DirectoryChangeRecord, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "status": self.status.value,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "error_message": self.error_message,
            "approval_id": self.approval_id,
            "command_spec": self.command_spec.to_dict() if self.command_spec is not None else None,
            "command_requires_replan": self.command_requires_replan,
            "command_result": self.command_result.to_dict() if self.command_result is not None else None,
            "file_changes": [f.to_dict() for f in self.file_changes],
            "directory_changes": [d.to_dict() for d in self.directory_changes],
        }

    @staticmethod
    def from_dict(data: object) -> "RunStepState":
        if not isinstance(data, dict):
            raise RunStateCorruptionError(f"Malformed run step state: {data!r}")
        unexpected = sorted(set(data.keys()) - _RUN_STEP_STATE_KEYS)
        if unexpected:
            raise RunStateCorruptionError(f"Unexpected field(s) in run step state: {', '.join(unexpected)}.")

        step_id = data.get("step_id")
        if not isinstance(step_id, str) or not step_id:
            raise RunStateCorruptionError("Run step state is missing a non-empty 'step_id'.")
        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in StepStatus}:
            raise RunStateCorruptionError(f"Run step state '{step_id}' has an unrecognized status {raw_status!r}.")

        def _optional_string(key: str) -> str | None:
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                raise RunStateCorruptionError(f"Run step state '{step_id}' field '{key}' must be a string or null.")
            return value

        error_message = data.get("error_message", "")
        if not isinstance(error_message, str):
            raise RunStateCorruptionError(f"Run step state '{step_id}' field 'error_message' must be a string.")

        raw_command_spec = data.get("command_spec")
        command_spec: CommandSpec | None = None
        if raw_command_spec is not None:
            try:
                command_spec = CommandSpec.from_dict(raw_command_spec)
            except InvalidCommandSpecError as exc:
                raise RunStateCorruptionError(f"Run step state '{step_id}' has a malformed command_spec: {exc}") from exc

        command_requires_replan = data.get("command_requires_replan", False)
        if not isinstance(command_requires_replan, bool):
            raise RunStateCorruptionError(
                f"Run step state '{step_id}' field 'command_requires_replan' must be a boolean."
            )

        raw_command_result = data.get("command_result")
        command_result: CommandResult | None = None
        if raw_command_result is not None:
            try:
                command_result = CommandResult.from_dict(raw_command_result)
            except RunStateCorruptionError as exc:
                raise RunStateCorruptionError(
                    f"Run step state '{step_id}' has a malformed command_result: {exc}"
                ) from exc

        raw_file_changes = data.get("file_changes", [])
        if not isinstance(raw_file_changes, list):
            raise RunStateCorruptionError(f"Run step state '{step_id}' field 'file_changes' must be a list.")
        file_changes = tuple(FileChangeRecord.from_dict(item) for item in raw_file_changes)

        raw_directory_changes = data.get("directory_changes", [])
        if not isinstance(raw_directory_changes, list):
            raise RunStateCorruptionError(f"Run step state '{step_id}' field 'directory_changes' must be a list.")
        directory_changes = tuple(DirectoryChangeRecord.from_dict(item) for item in raw_directory_changes)

        return RunStepState(
            step_id=step_id,
            status=StepStatus(raw_status),
            started_at=_optional_string("started_at"),
            completed_at=_optional_string("completed_at"),
            error_message=error_message,
            approval_id=_optional_string("approval_id"),
            command_spec=command_spec,
            command_requires_replan=command_requires_replan,
            command_result=command_result,
            file_changes=file_changes,
            directory_changes=directory_changes,
        )


_RUN_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "run_id",
        "schema_version",
        "plan_id",
        "project_name",
        "project_root",
        "goal",
        "created_at",
        "started_at",
        "completed_at",
        "status",
        "steps",
        "current_step_id",
        "fingerprint_at_start",
        "pause_fingerprint",
        "approval_requests",
        "error_message",
    }
)


@dataclass(frozen=True)
class RunRecord:
    """A durable record of one attempt (past, present, or not-yet-started) to
    execute a `PersistedPlan`.

    `project_root` is this run's own machine-local reference, exactly like
    `orch.state.PersistedPlan.project_root` -- see that class's docstring.
    `fingerprint_at_start` is the CURRENT project fingerprint computed at
    the moment `orch.run_creation.create_run_from_plan` decided this run
    was eligible (see `orch.execution_preflight.ExecutionPreflight`), not
    the plan's original planning-time fingerprint -- it is what a future
    executor re-checks against as execution proceeds, to detect the
    project changing mid-run.

    `pause_fingerprint` is a SEPARATE, later checkpoint: set only when this
    run enters `WAITING_FOR_APPROVAL` (see `orch.executor._finish_with_pause`),
    captured AFTER every already-completed predecessor step's mutations
    and BEFORE control returns to the human. It is deliberately distinct
    from `fingerprint_at_start` -- comparing a resume attempt against the
    ORIGINAL pre-execution fingerprint would incorrectly flag Orch's own
    already-applied predecessor changes as an external modification (see
    `orch.executor.resume_run`, which compares fresh state against THIS
    field, never `fingerprint_at_start`). Always `None` for a run that has
    never paused; once set, it is never cleared even after a successful
    resume moves the run back to `RUNNING` -- it simply becomes stale
    history, since only the CURRENT `status`/step state (not this field
    alone) determines whether a fresh pause fingerprint will be captured
    again for a LATER approval gate.
    """

    run_id: str
    schema_version: int
    plan_id: str
    project_name: str
    project_root: str
    goal: str
    created_at: str
    started_at: str | None
    completed_at: str | None
    status: RunStatus
    steps: tuple[RunStepState, ...]
    current_step_id: str | None
    fingerprint_at_start: SnapshotFingerprint
    pause_fingerprint: SnapshotFingerprint | None = None
    approval_requests: tuple[ApprovalRequest, ...] = ()
    error_message: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "project_name": self.project_name,
            "project_root": self.project_root,
            "goal": self.goal,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "status": self.status.value,
            "steps": [s.to_dict() for s in self.steps],
            "current_step_id": self.current_step_id,
            "fingerprint_at_start": self.fingerprint_at_start.to_dict(),
            "pause_fingerprint": self.pause_fingerprint.to_dict() if self.pause_fingerprint is not None else None,
            "approval_requests": [a.to_dict() for a in self.approval_requests],
            "error_message": self.error_message,
        }

    @staticmethod
    def from_dict(data: object) -> "RunRecord":
        """Strictly parse a saved `RunRecord`. See `orch.run_loader`.

        Raises `RunStateCorruptionError` for anything missing, mistyped,
        of an unsupported `schema_version`, or outside the closed schema.
        Never guessed around -- a corrupt run must never be resumed or
        displayed as if it were valid.
        """
        if not isinstance(data, dict):
            raise RunStateCorruptionError(f"Run record must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _RUN_RECORD_KEYS)
        if unexpected:
            raise RunStateCorruptionError(f"Unexpected field(s) in run record: {', '.join(unexpected)}.")

        schema_version = data.get("schema_version")
        if schema_version != RUN_STATE_SCHEMA_VERSION:
            raise RunStateCorruptionError(
                f"Run record has schema_version {schema_version!r}, but this version of Orch only "
                f"understands run-state schema_version {RUN_STATE_SCHEMA_VERSION}."
            )

        def _required_string(key: str) -> str:
            value = data.get(key)
            if not isinstance(value, str) or not value:
                raise RunStateCorruptionError(f"Run record is missing a non-empty '{key}'.")
            return value

        def _optional_string(key: str) -> str | None:
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                raise RunStateCorruptionError(f"Run record field '{key}' must be a string or null.")
            return value

        run_id = _required_string("run_id")
        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in RunStatus}:
            raise RunStateCorruptionError(f"Run record '{run_id}' has an unrecognized status {raw_status!r}.")

        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            raise RunStateCorruptionError(f"Run record '{run_id}' field 'steps' must be a list.")
        steps = tuple(RunStepState.from_dict(item) for item in raw_steps)

        try:
            fingerprint_at_start = SnapshotFingerprint.from_dict(data.get("fingerprint_at_start"))
        except (ValueError, KeyError, TypeError) as exc:
            raise RunStateCorruptionError(f"Run record '{run_id}' field 'fingerprint_at_start' is malformed: {exc}") from exc

        raw_pause_fingerprint = data.get("pause_fingerprint")
        pause_fingerprint: SnapshotFingerprint | None = None
        if raw_pause_fingerprint is not None:
            try:
                pause_fingerprint = SnapshotFingerprint.from_dict(raw_pause_fingerprint)
            except (ValueError, KeyError, TypeError) as exc:
                raise RunStateCorruptionError(
                    f"Run record '{run_id}' field 'pause_fingerprint' is malformed: {exc}"
                ) from exc

        raw_approvals = data.get("approval_requests", [])
        if not isinstance(raw_approvals, list):
            raise RunStateCorruptionError(f"Run record '{run_id}' field 'approval_requests' must be a list.")
        approval_requests = tuple(ApprovalRequest.from_dict(item) for item in raw_approvals)

        error_message = data.get("error_message", "")
        if not isinstance(error_message, str):
            raise RunStateCorruptionError(f"Run record '{run_id}' field 'error_message' must be a string.")

        return RunRecord(
            run_id=run_id,
            schema_version=schema_version,
            plan_id=_required_string("plan_id"),
            project_name=_required_string("project_name"),
            project_root=_required_string("project_root"),
            goal=_required_string("goal"),
            created_at=_required_string("created_at"),
            started_at=_optional_string("started_at"),
            completed_at=_optional_string("completed_at"),
            status=RunStatus(raw_status),
            steps=steps,
            current_step_id=_optional_string("current_step_id"),
            fingerprint_at_start=fingerprint_at_start,
            pause_fingerprint=pause_fingerprint,
            approval_requests=approval_requests,
            error_message=error_message,
        )

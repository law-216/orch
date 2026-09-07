"""Orch's first controlled `orch start` execution engine.

This is the ONLY place a saved `orch.state.PersistedPlan` is ever actually
acted on: everything under `orch.plan_model`/`orch.execution_preflight`/
`orch.run_creation` up to this milestone was read-only or in-memory-only.
`start_run` is deliberately narrow -- see `EXECUTOR_SUPPORTED_ACTION_TYPES`
-- and refuses, before any project mutation, anything outside that scope.

ARCHITECTURE (see this milestone's design notes):

    PersistedPlan v2
        -> check_start_eligibility (self-repo, schema, preflight,
           executor-capability, approval-required refusal)
        -> create + persist RunRecord (READY), then RUNNING, BEFORE any
           project mutation
        -> execute plan steps sequentially, in DEPENDENCY-RESPECTING order
           (see `orch.execution_order.compute_execution_order` -- a
           dependency always runs before its dependent, never merely in
           the order steps happened to appear in the AI's JSON response):
             read_file            -> deterministic Orch read, no AI call
             create/edit/delete   -> AI proposes a ChangeSet (never writes
                                     directly) -> Orch validates -> Orch
                                     backs up -> Orch atomically applies
             run_tests/build/lint -> Orch executes the step's validated
                                     CommandSpec directly (never the AI)
        -> on any failure/cancellation: stop, roll back every Orch-applied
           file change from THIS run (reverse order), persist the failure/
           cancellation, never touch a later step

THE AI PROVIDER NEVER WRITES A FILE OR RUNS A COMMAND. It only returns a
`orch.change_set.ChangeSet` (validated by `orch.change_set_validator`
before anything is written -- see `orch.providers.change_generation`) or,
for command-bearing steps, nothing at all: the `CommandSpec` was already
produced and structurally validated at PLANNING time
(`orch.plan_model.parse_project_plan_v2`), and this module executes it
directly via `orch.command_execution`. Orch is the sole execution
authority throughout.

SCOPE (deliberately narrow for this first milestone -- see
`EXECUTOR_SUPPORTED_ACTION_TYPES`): `run_command`/`install_dependency`
(broader, less predictable side effects than a fixed test/build/lint
invocation) and every action type requiring human approval or a future
structured execution contract of its own (`git_commit`/`git_push`/
`deploy`/`cloud_infrastructure_change`/`financial_transaction`/etc. -- see
`orch.plan_model.COMMAND_BEARING_ACTION_TYPES`'s docstring) are refused
BEFORE any mutation, never silently skipped or reinterpreted as a shell
command. Interactive human-approval/resume is a separate, not-yet-built
capability: a plan containing any step that would need it is refused
outright by this milestone's CLI path, never auto-approved.

TIME-OF-CHECK/TIME-OF-USE SAFETY: `ExecutionPreflight`'s fingerprint MATCH
at start is only a snapshot of that one instant. `_check_fingerprint` is
called again immediately before every mutating or command-bearing step,
comparing against `_RunExecutionContext.expected_fingerprint` -- which
Orch's OWN successful mutations advance (recomputed right after a
successful apply), so only an EXTERNAL change between steps is ever
detected as drift. See `orch.snapshot_fingerprint`'s fail-closed
`UNKNOWN`/`CHANGED` semantics, both of which stop execution here exactly
like a confirmed change would.

For a mutating step specifically, ONE fingerprint check before calling the
provider is NOT enough: change generation itself can take seconds to
minutes, during which the project can change again. `_execute_mutation_step`
therefore checks the fingerprint a SECOND time immediately after the
provider returns (and BEFORE validating/preparing/applying anything) --
see `_check_fingerprint`'s second call site. A `ChangeSet` the provider
generated against now-stale content is discarded entirely: nothing is
validated, nothing is backed up, nothing is written, and -- critically --
nothing is rolled back, because Orch never touched anything for this step
in the first place; the human's/external process's own concurrent change
is left exactly as they made it. `_apply_one`'s own final immediate-
pre-write hash/existence re-check (see `orch.file_application`'s "FINAL
FILE-WRITE RACE") narrows the remaining window even further, per file,
immediately before the actual write/delete.

ROLLBACK SCOPE: rollback ever only restores files THIS module successfully
applied through `orch.file_application` during the run being rolled back
-- see that module's "ROLLBACK HONESTY". A step that never got past
validation/permission/fingerprint checks has nothing to roll back. Rolling
back never touches a file that was never Orch's own successful mutation,
so an external change made *after* Orch's own edits is never silently
overwritten by a stale backup.

DURABLE PRE-MUTATION JOURNAL: for a mutating step, `_execute_mutation_step`
NEVER calls `orch.file_application.apply_prepared_change_set` until AFTER
`orch.file_application.prepare_change_set`'s resulting `FileChangeRecord`s
(backup location, `pre_change_hash`, `existed_before`, all with
`application_status = PREPARED`) have already been attached to the step
and durably saved via `orch.run_state.save_run`. A crash between that save
and the actual first byte written leaves a `RunRecord` that already knows
exactly what Orch was about to do and where the exact-byte backup lives --
see `orch.file_application`'s "TWO-PHASE ARCHITECTURE". `RunRecord` is
saved AGAIN after each individual file is actually applied (via
`apply_prepared_change_set`'s `on_file_applied` callback), not batched to
the end -- every step transition, backup, and applied/rolled-back file
change is persisted immediately. This milestone does NOT implement
automatic startup recovery for a run left `RUNNING` by a hard process kill
or power loss -- only in-process failure/cancellation triggers automatic
rollback (see `start_run`'s `except` handling). A `RunRecord` found still
`RUNNING` on a later `orch` invocation is a known, documented gap, not
silently treated as either safe or automatically recovered; the durable
journal described above is what makes a FUTURE recovery command possible,
not a claim that one exists yet.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from typing import Callable

from orch.approval_model import ApprovalRequest, ApprovalStatus, new_approval_id
from orch.change_set_validator import validate_change_set
from orch.command_execution import DEFAULT_COMMAND_TIMEOUT_SECONDS, execute_command_spec
from orch.config import OrchConfig, load_config
from orch import executor_capabilities as _executor_capabilities
from orch.directory_application import (
    apply_prepared_directory_creation,
    prepare_directory_creation,
    rollback_directory_changes,
)
from orch.errors import (
    InvalidChangeSetError,
    InvalidCommandSpecError,
    PlanNotFoundError,
    PlanStateCorruptionError,
    RunNotFoundError,
    RunStateCorruptionError,
)
from orch.execution_lock import (
    ExecutionLock,
    ExecutionLockCorruptionError,
    ExecutionLockHeldError,
    ExecutionLockOwnershipError,
    acquire_execution_lock,
    reacquire_execution_lock_for_resume,
    read_execution_lock,
    release_execution_lock,
)
from orch.execution_order import PlanDependencyCycleError, compute_execution_order
from orch.execution_preflight import ExecutionPreflight, compute_execution_preflight
from orch.file_application import apply_prepared_change_set, prepare_change_set, rollback_file_changes
from orch.permissions import ActionType, PermissionEngine, PermissionOutcome, is_path_within_root
from orch.plan_loader import load_plan
from orch.plan_model import PLAN_SCHEMA_VERSION_V2, PLAN_SCHEMA_VERSION_V3, PlanStep, ProjectPlan
from orch.plan_permissions import PlanStepPermission, classify_plan_step
from orch.process_liveness import ProcessLiveness, check_process_liveness, current_host
from orch.project_command import validate_project_command_spec, validate_test_command_spec
from orch.runtime_env import reference_python_executable
from orch.project_init import build_provider_chain
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_snapshot import build_project_snapshot
from orch.providers.change_generation import ChangeGenerationRequest, FileContext
from orch.providers.router import AnalyzerRouter
from orch.recovery_claim import (
    RecoveryClaim,
    RecoveryClaimCorruptionError,
    RecoveryClaimHeldError,
    RecoveryClaimOwnershipError,
    acquire_recovery_claim,
    clear_dead_recovery_claim,
    release_recovery_claim,
)
from orch.run_creation import create_run_from_plan, new_run_id
from orch.run_loader import load_run
from orch.run_model import (
    DirectoryChangeRecord,
    FileApplicationStatus,
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    RunStepState,
    StepStatus,
    decide_approval,
    transition_run,
    transition_step,
)
from orch.run_state import save_run
from orch.run_summary import FileChangeOutcome, summarize_file_changes
from orch.self_repository import is_orch_source_repository
from orch.snapshot_fingerprint import (
    FingerprintComparison,
    SnapshotFingerprint,
    compare_snapshot_fingerprints,
    compute_snapshot_fingerprint,
)
from orch.state import PersistedPlan

LivenessChecker = Callable[[int], ProcessLiveness]

# The ONLY action types THIS executor may run automatically -- deliberately
# a strict SUBSET of `orch.plan_model.COMMAND_BEARING_ACTION_TYPES` (which
# only describes which action types carry a `CommandSpec` in the plan
# SCHEMA, not which ones any particular executor version is willing to
# RUN). `run_command`/`install_dependency` are schema-legal but refused
# here on purpose -- see module docstring "SCOPE". Every other
# non-command-bearing consequential action type (`git_push`, `deploy`,
# `financial_transaction`, etc.) has no execution contract at all yet and
# is refused the same way. Enabling a currently-excluded action type is a
# deliberate, future, reviewed change to this one set -- never an
# incidental side effect of a change elsewhere. Now defined in
# `orch.executor_capabilities` (re-exported here unchanged) so it can be
# imported by prompt-building code without pulling in this module's full
# execution/crash-recovery dependency graph -- see that module's docstring.
EXECUTOR_SUPPORTED_ACTION_TYPES = _executor_capabilities.EXECUTOR_SUPPORTED_ACTION_TYPES

_MUTATION_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {ActionType.CREATE_FILE, ActionType.EDIT_FILE, ActionType.DELETE_FILE}
)
_DIRECTORY_ACTION_TYPES: frozenset[ActionType] = frozenset({ActionType.CREATE_DIRECTORY})
_COMMAND_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {ActionType.RUN_TESTS, ActionType.RUN_BUILD, ActionType.RUN_LINTER, ActionType.RUN_PROJECT_COMMAND}
)

DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_CONTEXT_FILE_BYTES = 200_000


class StartRefusalCode(str, Enum):
    """A stable, GUI-switchable reason `orch start` refused BEFORE any mutation."""

    SELF_REPOSITORY_BLOCKED = "self_repository_blocked"
    PLAN_SCHEMA_NOT_V2 = "plan_schema_not_v2"
    DEPENDENCY_CYCLE = "dependency_cycle"
    PLAN_NOT_ELIGIBLE = "plan_not_eligible"
    UNSUPPORTED_ACTION_TYPE = "unsupported_action_type"
    PROJECT_EXECUTION_LOCKED = "project_execution_locked"
    RUN_ID_ALREADY_EXISTS = "run_id_already_exists"
    RUN_ID_INVALID = "run_id_invalid"


@dataclass(frozen=True)
class StartRefusal:
    """`unsupported_action_types` is populated ONLY for
    `StartRefusalCode.UNSUPPORTED_ACTION_TYPE` -- the exact, structured
    `ActionType` values a step proposed that this executor does not
    support, never just their step ids. This is what lets
    `orch.orchestrator` feed a manager EXACT capability-gap data (see
    `orch.orchestration_session.ExecutionSummary.unsupported_action_types`)
    instead of a free-text sentence it would otherwise have to parse.
    """

    code: StartRefusalCode
    message: str
    unsupported_action_types: tuple[ActionType, ...] = ()


@dataclass(frozen=True)
class StartEligibility:
    """Whether `orch start` may create and execute a `RunRecord` for a plan.

    Distinct from `ExecutionPreflight.eligible`: a plan can be
    structurally execution-eligible (fingerprint matches, no denied steps,
    command schema safe) while still containing a
    `HUMAN_APPROVAL_REQUIRED` step or an action type this narrow first
    executor does not support -- see module docstring "SCOPE". Those are
    additional, EXECUTOR-level refusals layered on top of
    `ExecutionPreflight`, never a weakening of it.

    `execution_order` is the dependency-respecting order (see
    `orch.execution_order.compute_execution_order`) `start_run` actually
    executes in -- `None` when ineligible, or when the order itself could
    not be computed (a `DEPENDENCY_CYCLE` refusal). Computed once here and
    reused by `start_run` rather than recomputed, so the eligibility
    check and the actual run are guaranteed to agree on the exact order.
    """

    preflight: ExecutionPreflight | None
    refusals: tuple[StartRefusal, ...]
    execution_order: tuple[PlanStep, ...] | None = None

    @property
    def eligible(self) -> bool:
        return not self.refusals


def check_start_eligibility(
    persisted: PersistedPlan, project_root: Path | str, *, engine: PermissionEngine | None = None
) -> StartEligibility:
    """Decide whether `persisted` may be started, without mutating anything.

    Order matters for a clean refusal message: self-repository safety and
    schema version are checked first (cheap, and `ExecutionPreflight`
    already handles v1 command-bearing plans via its own
    `REPLAN_REQUIRED_COMMAND_SCHEMA` blocker, but a v1 plan with NO
    command-bearing step would otherwise pass preflight -- this executor
    still requires v2 outright, since a future v3 might change shape
    again and this executor is only proven against v2). Every other
    refusal (preflight blockers, unsupported action types) is collected
    together so a caller sees the complete picture in one refusal, not
    just the first problem found.

    A step whose CURRENT permission classification is
    `HUMAN_APPROVAL_REQUIRED` is deliberately NOT a refusal here -- see
    `orch.executor`'s module docstring "AUTOMATIC STEPS BEFORE APPROVAL":
    `start_run` executes automatic predecessors and pauses (durably, via
    `WAITING_FOR_APPROVAL`) at the first such step instead. Only a step
    that is `DENIED`, or whose action type this executor does not support
    AT ALL (see `EXECUTOR_SUPPORTED_ACTION_TYPES` -- unrelated to
    permission classification), blocks start outright; approval is never
    a substitute for either of those.
    """
    root = Path(project_root)

    if is_orch_source_repository(root):
        return StartEligibility(
            preflight=None,
            refusals=(
                StartRefusal(
                    StartRefusalCode.SELF_REPOSITORY_BLOCKED,
                    "This target was detected as Orch's own source repository. Orch will not "
                    "execute a plan against its own checkout.",
                ),
            ),
        )

    if persisted.plan.schema_version not in (PLAN_SCHEMA_VERSION_V2, PLAN_SCHEMA_VERSION_V3):
        # v2 and v3 share the identical execution-safe step schema
        # (structured `command_spec`, never a raw `proposed_command`) --
        # see `orch.plan_model`'s "SCHEMA VERSIONING". Only a v1 plan (or
        # any future schema this Orch version predates) is refused here.
        return StartEligibility(
            preflight=None,
            refusals=(
                StartRefusal(
                    StartRefusalCode.PLAN_SCHEMA_NOT_V2,
                    "This plan was created under an older ProjectPlan schema. Re-create the plan "
                    "before it can be executed.",
                ),
            ),
        )

    try:
        execution_order = compute_execution_order(persisted.plan)
    except PlanDependencyCycleError as exc:
        return StartEligibility(
            preflight=None,
            refusals=(StartRefusal(StartRefusalCode.DEPENDENCY_CYCLE, str(exc)),),
        )

    preflight = compute_execution_preflight(persisted, root, engine=engine)
    refusals: list[StartRefusal] = []

    if not preflight.eligible:
        refusals.append(
            StartRefusal(
                StartRefusalCode.PLAN_NOT_ELIGIBLE,
                "; ".join(preflight.blocking_reasons) or "This plan is not execution-eligible.",
            )
        )

    unsupported_step_ids = tuple(
        step.step_id for step in persisted.plan.steps if step.proposed_action_type not in EXECUTOR_SUPPORTED_ACTION_TYPES
    )
    if unsupported_step_ids:
        unsupported_action_types = tuple(
            sorted(
                {
                    step.proposed_action_type
                    for step in persisted.plan.steps
                    if step.proposed_action_type not in EXECUTOR_SUPPORTED_ACTION_TYPES
                },
                key=lambda a: a.value,
            )
        )
        refusals.append(
            StartRefusal(
                StartRefusalCode.UNSUPPORTED_ACTION_TYPE,
                "Step(s) use action types this first executor does not support yet: "
                f"{', '.join(unsupported_step_ids)} "
                f"(unsupported action type(s): {', '.join(a.value for a in unsupported_action_types)}).",
                unsupported_action_types=unsupported_action_types,
            )
        )

    return StartEligibility(
        preflight=preflight, refusals=tuple(refusals), execution_order=execution_order if not refusals else None
    )


@dataclass(frozen=True)
class StartOutcome:
    """The complete, structured result of one `start_run` call.

    `started` is False exactly when `eligibility.eligible` is False -- no
    `RunRecord` was ever created, and `run` is `None`. When `started` is
    True, `run` is the run's FINAL persisted state (`SUCCEEDED`/`FAILED`/
    `CANCELLED`); its `steps`/`error_message` describe exactly what
    happened.
    """

    started: bool
    eligibility: StartEligibility
    run: RunRecord | None


class _StepExecutionFailed(Exception):
    """Internal control-flow exception: the current step failed; stop, roll back."""


class _StaleFingerprintDetected(Exception):
    """Internal control-flow exception: the project changed unexpectedly; stop, roll back."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mark_step(run: RunRecord, step_id: str, *, status: StepStatus | None = None, set_current: bool = False, **fields: object) -> RunRecord:
    """Return a NEW `RunRecord` with one step's fields updated.

    `status`, when given, is applied via `orch.run_model.transition_step`
    (never a raw replace) so an invalid transition raises loudly rather
    than silently corrupting run state. `current_step_id` is only touched
    when `set_current` is True -- attaching diagnostic data (a
    `command_result`, rolled-back `file_changes`) to a step that is NOT
    the one currently executing (e.g. an earlier step, during whole-run
    rollback) must never make it look like execution jumped back to it.
    """

    def _update(step) -> object:
        if step.step_id != step_id:
            return step
        updates = dict(fields)
        if status is not None:
            updates["status"] = transition_step(step.status, status)
        return dataclasses.replace(step, **updates)

    new_steps = tuple(_update(s) for s in run.steps)
    new_current = step_id if set_current else run.current_step_id
    return dataclasses.replace(run, steps=new_steps, current_step_id=new_current)


def _check_fingerprint(loaded: LoadedProject, expected: SnapshotFingerprint) -> None:
    fresh_snapshot = build_project_snapshot(loaded.root)
    fresh_fingerprint = compute_snapshot_fingerprint(fresh_snapshot, loaded.profile)
    comparison = compare_snapshot_fingerprints(expected, fresh_fingerprint)
    if comparison != FingerprintComparison.MATCH:
        raise _StaleFingerprintDetected(
            "The project changed unexpectedly during execution (external modification detected "
            f"-- fingerprint comparison: {comparison.value}); refusing to proceed with this step."
        )


def _execute_read_step(project_root: Path, step: PlanStep) -> None:
    """Deterministic, Orch-only verification read -- no AI call.

    Confirms every target exists, is a safe in-project non-symlink path,
    and is actually readable. Content is never persisted to `RunRecord`
    (see `orch.executor`'s module docstring and this milestone's design
    notes) -- a later mutation step re-reads whatever context it needs
    fresh, directly from disk (see `_build_file_contexts`).
    """
    for relative_path in step.target_paths:
        candidate = project_root / relative_path
        if not is_path_within_root(project_root, candidate):
            raise _StepExecutionFailed(f"Target path '{relative_path}' resolves outside the project root.")
        if candidate.is_symlink():
            raise _StepExecutionFailed(f"Target path '{relative_path}' is a symlink; refusing to read through it.")
        if not candidate.is_file():
            raise _StepExecutionFailed(f"Target path '{relative_path}' does not exist or is not a regular file.")
        try:
            candidate.read_bytes()
        except OSError as exc:
            raise _StepExecutionFailed(f"Could not read '{relative_path}': {exc}") from exc


def _build_file_contexts(project_root: Path, paths: tuple[str, ...], max_bytes: int) -> tuple[FileContext, ...]:
    """Bounded, read-only context for change generation -- see
    `orch.providers.change_generation`'s module docstring. Never includes
    a path outside the project root, a symlink, or (implicitly, since
    `.orch/` is never a plan `target_paths` entry to begin with) Orch's
    own state.
    """
    contexts: list[FileContext] = []
    for relative_path in paths:
        candidate = project_root / relative_path
        if not is_path_within_root(project_root, candidate) or candidate.is_symlink():
            continue
        if not candidate.is_file():
            contexts.append(FileContext(relative_path=relative_path, content="", truncated=False, existed=False))
            continue
        try:
            data = candidate.read_bytes()
        except OSError:
            continue
        truncated = len(data) > max_bytes
        text = data[:max_bytes].decode("utf-8", errors="replace")
        contexts.append(FileContext(relative_path=relative_path, content=text, truncated=truncated, existed=True))
    return tuple(contexts)


@dataclass
class _RunExecutionContext:
    """Mutable, in-process bookkeeping threaded through one `start_run` call.

    Not persisted itself -- `run` (reassigned after every durable state
    change) is what actually gets saved via `orch.run_state.save_run`.
    `applied_file_changes` tracks (step_id, FileChangeRecord) pairs for
    every file successfully mutated so far THIS run, in application order
    -- exactly, and only, what a whole-run rollback is allowed to touch
    (see `orch.file_application`'s "ROLLBACK HONESTY").
    """

    loaded: LoadedProject
    run: RunRecord
    engine: PermissionEngine
    expected_fingerprint: SnapshotFingerprint
    change_generators: list
    config: OrchConfig
    command_timeout_seconds: float
    change_generation_timeout_seconds: float
    max_context_bytes: int
    applied_file_changes: list = dataclasses.field(default_factory=list)
    # (step_id, DirectoryChangeRecord) pairs for every directory this run
    # has journaled (created OR found already existing) so far, in
    # creation/preparation order -- mirrors `applied_file_changes` exactly,
    # see `_rollback_and_merge`.
    applied_directory_changes: list = dataclasses.field(default_factory=list)

    def save(self) -> None:
        save_run(self.loaded.orch_dir, self.run)


def _generate_change_set(context: _RunExecutionContext, plan: ProjectPlan, step: PlanStep):
    loaded = context.loaded
    dependency_paths: list[str] = []
    for dep_id in step.depends_on:
        dep_step = next((s for s in plan.steps if s.step_id == dep_id), None)
        if dep_step is not None:
            dependency_paths.extend(dep_step.target_paths)

    dependency_context = _build_file_contexts(
        loaded.root, tuple(dict.fromkeys(dependency_paths)), context.max_context_bytes
    )
    target_context = _build_file_contexts(loaded.root, step.target_paths, context.max_context_bytes)

    request = ChangeGenerationRequest(
        goal=plan.goal,
        plan=plan,
        step=step,
        dependency_context=dependency_context,
        target_context=target_context,
        project_rules=loaded.profile.project_rules,
        timeout_seconds=context.change_generation_timeout_seconds,
    )
    router = AnalyzerRouter(context.change_generators, on_usage_limit_policy=context.config.billing.on_usage_limit)
    result = router.run_change_generation(request)
    if not result.success or result.change_set is None:
        raise _StepExecutionFailed(result.message or f"Change generation failed for step '{step.step_id}'.")
    return result.change_set


def _execute_mutation_step(context: _RunExecutionContext, plan: ProjectPlan, step: PlanStep) -> None:
    """Caller (`_run_step_loop`) has ALREADY frozen this step's permission
    decision for the current attempt -- fresh-classified it, failed the
    whole run if `DENIED`, and required (and found) a valid, exactly-bound
    `APPROVED` approval if `HUMAN_APPROVAL_REQUIRED` -- before ever
    dispatching here. This function does not re-classify permission
    itself: doing so would incorrectly re-reject a step the loop just
    confirmed an approval covers (an approved `HUMAN_APPROVAL_REQUIRED`
    step is never `AUTOMATIC`, so a naive "still AUTOMATIC?" re-check here
    would wrongly fail it every time).
    """
    loaded = context.loaded
    _check_fingerprint(loaded, context.expected_fingerprint)

    change_set = _generate_change_set(context, plan, step)

    # POST-PROVIDER TOCTOU CHECK: change generation itself can take
    # seconds to minutes, during which the project may have changed again.
    # Recompute and require MATCH a SECOND time -- before trusting
    # anything about the returned ChangeSet -- see module docstring
    # "TIME-OF-CHECK/TIME-OF-USE SAFETY". If this raises, the ChangeSet is
    # discarded entirely: nothing below this point has touched the
    # project, so there is nothing to roll back and the external change
    # itself is never disturbed.
    _check_fingerprint(loaded, context.expected_fingerprint)

    validation = validate_change_set(step, change_set, loaded.root)
    if not validation.valid:
        raise _StepExecutionFailed(
            f"Provider-proposed change set for step '{step.step_id}' failed validation: "
            f"{'; '.join(validation.violations)}"
        )

    prepare_result = prepare_change_set(loaded.root, loaded.orch_dir, context.run.run_id, step.step_id, change_set)
    if not prepare_result.success:
        raise _StepExecutionFailed(prepare_result.error_message)

    # DURABLE JOURNAL: persist the PREPARED records (backup location,
    # pre_change_hash, existed_before) BEFORE writing a single byte to any
    # project file -- see module docstring "DURABLE PRE-MUTATION JOURNAL".
    context.run = _mark_step(context.run, step.step_id, file_changes=prepare_result.file_changes)
    context.save()

    applied_so_far: dict[int, FileChangeRecord] = {}

    def _on_file_applied(index: int, record: FileChangeRecord) -> None:
        # Persist after EACH individually-applied file, not batched to
        # the end -- see module docstring.
        applied_so_far[index] = record
        current = tuple(
            applied_so_far.get(i, prepare_result.file_changes[i]) for i in range(len(prepare_result.file_changes))
        )
        context.run = _mark_step(context.run, step.step_id, file_changes=current)
        context.save()

    apply_result = apply_prepared_change_set(
        loaded.root, change_set, prepare_result.file_changes, on_file_applied=_on_file_applied
    )

    if not apply_result.success:
        context.run = _mark_step(context.run, step.step_id, file_changes=apply_result.file_changes)
        context.save()
        raise _StepExecutionFailed(apply_result.error_message)

    context.applied_file_changes.extend((step.step_id, record) for record in apply_result.file_changes)
    context.run = _mark_step(
        context.run, step.step_id, status=StepStatus.SUCCEEDED, completed_at=_utc_now_iso(), file_changes=apply_result.file_changes
    )
    context.save()

    fresh_snapshot = build_project_snapshot(loaded.root)
    context.expected_fingerprint = compute_snapshot_fingerprint(fresh_snapshot, loaded.profile)


def _execute_directory_step(context: _RunExecutionContext, step: PlanStep) -> None:
    """`create_directory` -- deterministic, Orch-only, exactly like
    `_execute_read_step`: no AI call, no `ChangeSet`. Uses
    `orch.directory_application`'s prepare-then-durably-persist-then-apply
    discipline, mirroring `_execute_mutation_step`'s journal ordering
    exactly (see module docstring "DURABLE PRE-MUTATION JOURNAL"): the
    `PREPARED` `DirectoryChangeRecord`s are saved via `context.save()`
    BEFORE any `mkdir` call.
    """
    loaded = context.loaded
    _check_fingerprint(loaded, context.expected_fingerprint)

    prepare_result = prepare_directory_creation(loaded.root, step.target_paths)
    if not prepare_result.success:
        raise _StepExecutionFailed(prepare_result.error_message)

    context.run = _mark_step(context.run, step.step_id, directory_changes=prepare_result.directory_changes)
    context.save()

    apply_result = apply_prepared_directory_creation(loaded.root, prepare_result.directory_changes)
    context.run = _mark_step(context.run, step.step_id, directory_changes=apply_result.directory_changes)
    context.save()

    if not apply_result.success:
        raise _StepExecutionFailed(apply_result.error_message)

    context.applied_directory_changes.extend((step.step_id, record) for record in apply_result.directory_changes)
    context.run = _mark_step(context.run, step.step_id, status=StepStatus.SUCCEEDED, completed_at=_utc_now_iso())
    context.save()

    fresh_snapshot = build_project_snapshot(loaded.root)
    context.expected_fingerprint = compute_snapshot_fingerprint(fresh_snapshot, loaded.profile)


def _execute_command_step(context: _RunExecutionContext, step: PlanStep) -> None:
    loaded = context.loaded
    _check_fingerprint(loaded, context.expected_fingerprint)

    assert step.command_spec is not None  # guaranteed: v2 schema + EXECUTOR_SUPPORTED_ACTION_TYPES

    if step.proposed_action_type == ActionType.RUN_PROJECT_COMMAND:
        # TOCTOU re-check immediately before launch -- mirrors every other
        # command-bearing step's fingerprint re-check above, and
        # `orch.command_execution`'s own cwd re-validation. A meaningful
        # amount of time (a full AI planning round-trip) may have passed
        # since `orch.plan_permissions.classify_plan_step` first validated
        # this proposal; never trust that earlier check alone.
        validation = validate_project_command_spec(step.command_spec, loaded.root, reference_python_executable())
        if not validation.ok:
            raise _StepExecutionFailed(f"run_project_command re-validation failed: {validation.reason}")

    if step.proposed_action_type == ActionType.RUN_TESTS:
        # Same TOCTOU re-check as run_project_command above, immediately
        # before launch -- see `orch.plan_permissions._classify_run_tests_step`'s
        # docstring: `run_tests` previously had NO argv validation at all.
        validation = validate_test_command_spec(step.command_spec, loaded.root, reference_python_executable())
        if not validation.ok:
            raise _StepExecutionFailed(f"run_tests re-validation failed: {validation.reason}")

    try:
        result = execute_command_spec(step.command_spec, loaded.root, timeout_seconds=context.command_timeout_seconds)
    except InvalidCommandSpecError as exc:
        raise _StepExecutionFailed(str(exc)) from exc

    if result.timed_out or result.return_code != 0:
        context.run = _mark_step(context.run, step.step_id, command_result=result)
        context.save()
        reason = "timed out" if result.timed_out else f"exited with code {result.return_code}"
        raise _StepExecutionFailed(f"Command {list(step.command_spec.argv)!r} {reason}.")

    context.run = _mark_step(
        context.run, step.step_id, status=StepStatus.SUCCEEDED, completed_at=_utc_now_iso(), command_result=result
    )
    context.save()


def _rollback_and_merge(context: _RunExecutionContext) -> bool:
    """Roll back every file this run successfully applied, THEN every
    directory this run journaled, merge the updated records back onto
    their owning steps, and return whether any individual rollback FAILED
    (never claim success if one did).

    ORDER MATTERS: files are rolled back FIRST, directories SECOND -- see
    `orch.directory_application`'s module docstring "ORDERING (creation)".
    `rollback_directory_changes` itself processes `context.applied_directory_changes`
    in reverse (leaf-to-root) order internally, so by the time a directory
    this run created is checked for emptiness, any file this run created
    inside it (necessarily a LATER step, and therefore already undone by
    the file pass above) is already gone -- a directory left non-empty at
    that point genuinely has content Orch did not itself create, and is
    correctly left alone (`RollbackStatus.FAILED`, never `rmtree`).
    """
    any_failed = False

    if context.applied_file_changes:
        file_records = tuple(record for _, record in context.applied_file_changes)
        rolled_back_files = rollback_file_changes(context.loaded.root, file_records)

        by_step: dict[str, list[FileChangeRecord]] = {}
        for (step_id, _), updated in zip(context.applied_file_changes, rolled_back_files):
            by_step.setdefault(step_id, []).append(updated)

        run = context.run
        for step_id, step_records in by_step.items():
            run = _mark_step(run, step_id, file_changes=tuple(step_records))
        context.run = run

        any_failed = any_failed or any(r.rollback_status == RollbackStatus.FAILED for r in rolled_back_files)

    if context.applied_directory_changes:
        directory_records = tuple(record for _, record in context.applied_directory_changes)
        rolled_back_dirs = rollback_directory_changes(context.loaded.root, directory_records)

        by_step_dirs: dict[str, list[DirectoryChangeRecord]] = {}
        for (step_id, _), updated in zip(context.applied_directory_changes, rolled_back_dirs):
            by_step_dirs.setdefault(step_id, []).append(updated)

        run = context.run
        for step_id, step_records in by_step_dirs.items():
            run = _mark_step(run, step_id, directory_changes=tuple(step_records))
        context.run = run

        any_failed = any_failed or any(r.rollback_status == RollbackStatus.FAILED for r in rolled_back_dirs)

    return any_failed


def _finish_with_failure(context: _RunExecutionContext, message: str) -> RunRecord:
    current_id = context.run.current_step_id
    if current_id is not None:
        current_step = next((s for s in context.run.steps if s.step_id == current_id), None)
        if current_step is not None and current_step.status == StepStatus.RUNNING:
            context.run = _mark_step(context.run, current_id, status=StepStatus.FAILED, completed_at=_utc_now_iso())

    rollback_failed = _rollback_and_merge(context)
    final_message = message
    if rollback_failed:
        final_message = (
            f"{message} ROLLBACK INCOMPLETE for one or more files -- manual review required; see "
            "affected steps' file_changes for paths and backup locations."
        )

    context.run = dataclasses.replace(
        context.run,
        status=transition_run(context.run.status, RunStatus.FAILED),
        completed_at=_utc_now_iso(),
        error_message=final_message,
    )
    context.save()
    return context.run


def _finish_with_cancellation(context: _RunExecutionContext) -> RunRecord:
    current_id = context.run.current_step_id
    if current_id is not None:
        current_step = next((s for s in context.run.steps if s.step_id == current_id), None)
        if current_step is not None and current_step.status == StepStatus.RUNNING:
            context.run = _mark_step(context.run, current_id, status=StepStatus.CANCELLED, completed_at=_utc_now_iso())

    rollback_failed = _rollback_and_merge(context)
    message = "Run cancelled by user."
    if rollback_failed:
        message += " ROLLBACK INCOMPLETE for one or more files -- manual review required."

    context.run = dataclasses.replace(
        context.run,
        status=transition_run(context.run.status, RunStatus.CANCELLED),
        completed_at=_utc_now_iso(),
        error_message=message,
    )
    context.save()
    return context.run


def _find_valid_approval(run: RunRecord, step: PlanStep) -> ApprovalRequest | None:
    """Return the `APPROVED` `ApprovalRequest` that exactly binds to `step`
    within `run`, or `None` if none exists -- see `orch.approval_model`'s
    "EXACT BINDING ONLY". Every binding field must match precisely:
    `run_id`, `plan_id`, `step_id`, `action_type`, `targets` (in the
    step's own declared order), and `command_spec` (dataclass equality,
    including both being `None`). A `PENDING`/`REJECTED` approval never
    satisfies this, and neither does an approval for a different step or
    a step whose targets/command have since changed.
    """
    for approval in run.approval_requests:
        if approval.status != ApprovalStatus.APPROVED:
            continue
        if (
            approval.run_id == run.run_id
            and approval.plan_id == run.plan_id
            and approval.step_id == step.step_id
            and approval.action_type == step.proposed_action_type.value
            and approval.targets == step.target_paths
            and approval.command_spec == step.command_spec
        ):
            return approval
    return None


class _PauseForApproval(Exception):
    """Internal control-flow exception: a fresh `HUMAN_APPROVAL_REQUIRED`
    step was reached with no existing valid approval; stop and durably
    pause -- never a failure, never a crash.
    """

    def __init__(self, step: PlanStep, permission: PlanStepPermission) -> None:
        self.step = step
        self.permission = permission


def _finish_with_pause(context: _RunExecutionContext, step: PlanStep, permission: PlanStepPermission) -> RunRecord:
    """A fresh `HUMAN_APPROVAL_REQUIRED` step was reached with no existing
    valid approval -- see module docstring "AUTOMATIC STEPS BEFORE
    APPROVAL". Creates a new `ApprovalRequest`, captures a durable PAUSE
    checkpoint of the CURRENT project state (after every already-completed
    predecessor step's mutations, before control returns to the human --
    see `RunRecord.pause_fingerprint`'s docstring for why this is NEVER
    the same as `fingerprint_at_start`), marks the current step
    `WAITING_FOR_APPROVAL`, and transitions the run itself the same way.

    Deliberately NEVER touches the execution lock -- it remains held,
    still associated with this run, for as long as the project is waiting
    (see module docstring "PROJECT MUST REMAIN RESERVED WHILE WAITING");
    the caller's own `finally` block is what enforces this by checking
    `run.status == WAITING_FOR_APPROVAL` before ever considering a
    release (see `start_run`/`resume_run`).
    """
    approval = ApprovalRequest(
        approval_id=new_approval_id(),
        run_id=context.run.run_id,
        plan_id=context.run.plan_id,
        step_id=step.step_id,
        action_type=step.proposed_action_type.value,
        targets=step.target_paths,
        command_spec=step.command_spec,
        reason=permission.reason,
        requested_at=_utc_now_iso(),
    )
    context.run = dataclasses.replace(context.run, approval_requests=context.run.approval_requests + (approval,))
    context.run = _mark_step(
        context.run, step.step_id, status=StepStatus.WAITING_FOR_APPROVAL, approval_id=approval.approval_id
    )

    fresh_snapshot = build_project_snapshot(context.loaded.root)
    pause_fingerprint = compute_snapshot_fingerprint(fresh_snapshot, context.loaded.profile)

    context.run = dataclasses.replace(
        context.run,
        status=transition_run(context.run.status, RunStatus.WAITING_FOR_APPROVAL),
        pause_fingerprint=pause_fingerprint,
    )
    context.save()
    return context.run


def _run_step_loop(context: _RunExecutionContext, plan: ProjectPlan, execution_order: tuple[PlanStep, ...]) -> RunRecord:
    """Execute `execution_order` starting from `context.run`'s CURRENT step
    states, skipping any step already `SUCCEEDED` -- see module docstring
    "EXACTLY-ONCE STEP SAFETY". Returns the run's new FINAL state:
    `SUCCEEDED`, `FAILED`, `CANCELLED`, or `WAITING_FOR_APPROVAL` again (a
    step -- possibly a LATER one -- required approval and none valid
    existed). Shared by `start_run` (first entry, nothing yet SUCCEEDED)
    and `resume_run` (continuing after an approval decision) so pause/
    resume semantics are IDENTICAL regardless of which one is currently
    driving execution -- see module docstring "MULTIPLE APPROVALS".
    """
    try:
        for step in execution_order:
            step_state = next((s for s in context.run.steps if s.step_id == step.step_id), None)
            if step_state is not None and step_state.status == StepStatus.SUCCEEDED:
                continue

            # DEPENDENCY-CORRECTNESS SAFETY NET: `execution_order` is
            # already a stable topological order (see
            # `orch.execution_order.compute_execution_order`), so every
            # dependency of `step` necessarily appears earlier in this
            # same iteration and has therefore already been skipped
            # (SUCCEEDED from a prior attempt) or freshly executed just
            # above in THIS pass -- this loop structurally can never reach
            # a step whose dependency has not succeeded. Asserted
            # explicitly anyway rather than trusted implicitly -- a safety
            # invariant this important is never "trust the structure
            # alone" (see module docstring "DEPENDENCY ORDER AFTER
            # RESUME").
            for dep_id in step.depends_on:
                dep_step = next((s for s in context.run.steps if s.step_id == dep_id), None)
                if dep_step is None or dep_step.status != StepStatus.SUCCEEDED:
                    raise _StepExecutionFailed(
                        f"Step '{step.step_id}' cannot execute: dependency '{dep_id}' has not succeeded."
                    )

            context.run = _mark_step(context.run, step.step_id, status=StepStatus.RUNNING, started_at=_utc_now_iso(), set_current=True)
            context.save()

            fresh_permission = classify_plan_step(step, context.engine)
            if fresh_permission.outcome == PermissionOutcome.DENIED:
                raise _StepExecutionFailed(
                    f"Step '{step.step_id}' is no longer permitted ({fresh_permission.reason})."
                )
            if fresh_permission.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED:
                approval = _find_valid_approval(context.run, step)
                if approval is None:
                    raise _PauseForApproval(step, fresh_permission)
                # else: an exact, APPROVED approval already covers this
                # EXACT step -- proceed to execute it below, exactly like
                # an AUTOMATIC step. Never re-approved, never re-asked.

            action = step.proposed_action_type
            if action == ActionType.READ_FILE:
                _execute_read_step(context.loaded.root, step)
                context.run = _mark_step(context.run, step.step_id, status=StepStatus.SUCCEEDED, completed_at=_utc_now_iso())
                context.save()
            elif action in _MUTATION_ACTION_TYPES:
                _execute_mutation_step(context, plan, step)
            elif action in _DIRECTORY_ACTION_TYPES:
                _execute_directory_step(context, step)
            elif action in _COMMAND_ACTION_TYPES:
                _execute_command_step(context, step)
            else:  # pragma: no cover -- excluded by check_start_eligibility before a run ever starts
                raise _StepExecutionFailed(f"Unsupported action type reached the executor: {action.value}")
    except KeyboardInterrupt:
        return _finish_with_cancellation(context)
    except _PauseForApproval as pause:
        return _finish_with_pause(context, pause.step, pause.permission)
    except (_StepExecutionFailed, _StaleFingerprintDetected) as exc:
        return _finish_with_failure(context, str(exc))

    context.run = dataclasses.replace(
        context.run, status=transition_run(context.run.status, RunStatus.SUCCEEDED), completed_at=_utc_now_iso()
    )
    context.save()
    return context.run


def _lock_release_is_safe(run: RunRecord) -> bool:
    """Whether it is safe to release this project's execution lock now
    that `run` has reached a new state, from `start_run`/`resume_run`'s
    own in-process perspective (a hard-crashed run is handled entirely
    separately, by `orch.crash_recovery`).

    `WAITING_FOR_APPROVAL` is the CRITICAL case: `orch.run_summary.summarize_file_changes`
    would happily report `RETAINED`/`NO_CHANGES` for a durably-paused run
    (its predecessor mutations, if any, are intentionally kept, not
    rolled back) -- but retained changes are NOT the same as "nothing left
    to protect": the project must stay reserved for exactly this run
    until a human resolves the pause (approve+resume, or reject) -- see
    module docstring "PROJECT MUST REMAIN RESERVED WHILE WAITING". This
    check MUST run before ever consulting `summarize_file_changes` for the
    release decision, never after.

    For every other terminal status, `RESTORATION_INCOMPLETE` is the ONLY
    file-outcome that blocks release; `NO_CHANGES`/`RESTORED`/`RETAINED`
    (a successful run's INTENDED changes, never rolled back) all mean
    nothing is left unresolved.
    """
    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        return False
    return summarize_file_changes(run).outcome != FileChangeOutcome.RESTORATION_INCOMPLETE


def start_run(
    project_root: Path | str,
    plan_id: str,
    *,
    run_id: str | None = None,
    change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    change_generation_timeout_seconds: float = DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_FILE_BYTES,
) -> StartOutcome:
    """Load, check, and (if eligible) execute the saved plan `plan_id`.

    Raises exactly what `orch.project_loader.load_initialized_project` /
    `orch.plan_loader.load_plan` raise for an uninitialized project or a
    missing/corrupt saved plan -- those are caller-visible setup errors,
    not run-execution outcomes, and are never folded into `StartOutcome`.
    Every other condition -- ineligibility, a failed/invalid step, an
    externally-detected project change, or a `KeyboardInterrupt` -- is
    reported as data via the returned `StartOutcome`.

    `change_generators`, when given, replaces the config-driven Claude/
    Codex provider chain -- this is how tests inject a scripted change
    generator without ever invoking a real provider (mirrors
    `orch.project_planning.run_planning_with_fallback`'s identical
    `analyzers` parameter).

    `run_id`, when given, is used VERBATIM instead of generating a fresh
    one via `orch.run_creation.new_run_id` -- this is how a caller (see
    `orch.orchestrator`'s "DURABLY RESERVE RUN ID BEFORE EXECUTION") can
    durably persist the exact ID it is about to execute with BEFORE
    calling this function, so a crash between "ID reserved" and "RunRecord
    created" is unambiguously resumable rather than silently double-
    executed. `orch start` never passes this -- it always generates its
    own ID exactly as before. The supplied ID is validated with the SAME
    safe-ID convention `orch.run_loader.load_run` already uses (rejects
    empty/`.`/`..`/path-separator-containing values), and -- CRITICALLY --
    if a `RunRecord` already exists under that exact ID (valid or
    corrupt), this refuses (`RUN_ID_ALREADY_EXISTS`) rather than ever
    overwriting/reinitializing it; a caller-supplied ID is a RESERVATION,
    never permission to replace whatever might already be there.
    """
    loaded = load_initialized_project(project_root)
    persisted = load_plan(loaded.orch_dir, plan_id)
    resolved_engine = engine if engine is not None else PermissionEngine(loaded.root)

    eligibility = check_start_eligibility(persisted, loaded.root, engine=resolved_engine)
    if not eligibility.eligible:
        return StartOutcome(started=False, eligibility=eligibility, run=None)

    preflight = eligibility.preflight
    assert preflight is not None  # eligible implies preflight was computed
    execution_order = eligibility.execution_order
    assert execution_order is not None  # eligible implies the execution order was computed

    if run_id is not None:
        # Same bare-identifier rule as `orch.run_loader`'s own `_validate_id`
        # (a caller-supplied ID must never be able to turn `<run_id>.json`
        # into a path outside `.orch/state/runs/` -- `save_run` builds that
        # path with zero validation of its own, so this check is the only
        # thing standing between an unsafe caller-supplied ID and a path-
        # traversal write). Checked explicitly, BEFORE `load_run`, because
        # `load_run` conflates "invalid" with "not found" -- exactly right
        # for its own read-only, external-lookup use case, but wrong here:
        # this call site must never treat an unsafe ID as merely "free to
        # use".
        if not run_id or run_id in (".", "..") or "/" in run_id or "\\" in run_id:
            refusal = StartRefusal(
                StartRefusalCode.RUN_ID_INVALID,
                f"'{run_id}' is not a valid run ID.",
            )
            blocked_eligibility = dataclasses.replace(eligibility, refusals=(refusal,), execution_order=None)
            return StartOutcome(started=False, eligibility=blocked_eligibility, run=None)
        try:
            load_run(loaded.orch_dir, run_id)
        except RunNotFoundError:
            pass  # the ID is free to use -- the expected, normal case
        else:
            # Either a valid RunRecord already exists, or `load_run` raised
            # `RunStateCorruptionError` for a malformed one -- either way,
            # this ID is already spoken for. Refuse rather than overwrite.
            refusal = StartRefusal(
                StartRefusalCode.RUN_ID_ALREADY_EXISTS,
                f"A run already exists with ID '{run_id}'; refusing to create or overwrite it.",
            )
            blocked_eligibility = dataclasses.replace(eligibility, refusals=(refusal,), execution_order=None)
            return StartOutcome(started=False, eligibility=blocked_eligibility, run=None)
        resolved_run_id = run_id
    else:
        resolved_run_id = new_run_id()

    resolved_config = config if config is not None else load_config()
    resolved_generators = (
        change_generators if change_generators is not None else build_provider_chain(resolved_config)
    )

    # ONE ACTIVE EXECUTION PER PROJECT: `resolved_run_id` is settled BEFORE
    # the lock is acquired, and reused for both the lock and the RunRecord
    # itself -- see `orch.execution_lock`'s "ATOMICITY" for why acquisition
    # itself (not a separate "is it locked" check) is the authoritative
    # refusal point. A second, concurrent `orch start` against this project
    # fails here -- BEFORE any RunRecord exists, before the provider is ever
    # called, and before any project mutation -- never a silently stolen or
    # "this looks stale" lock (see that module's "STALENESS").
    run_id = resolved_run_id
    try:
        acquire_execution_lock(loaded.orch_dir, run_id=run_id, plan_id=persisted.plan_id)
    except ExecutionLockHeldError as exc:
        refusal = StartRefusal(
            StartRefusalCode.PROJECT_EXECUTION_LOCKED,
            f"Another Orch execution already holds this project's execution lock (run "
            f"'{exc.lock.run_id}', acquired {exc.lock.acquired_at}). If a previous 'orch start' crashed "
            f"without cleaning up, run 'orch recover {exc.lock.run_id}' first.",
        )
        blocked_eligibility = dataclasses.replace(eligibility, refusals=(refusal,), execution_order=None)
        return StartOutcome(started=False, eligibility=blocked_eligibility, run=None)

    # `final_run` is set to the run's LAST persisted state on every normal
    # (in-process) exit path below -- success, a handled failure, a
    # handled cancellation, or a durable pause -- and is what `finally`
    # inspects to decide whether the project is actually safe to unlock.
    # It stays `None` only if an UNEXPECTED exception escapes all of the
    # handling below (a bug, not a modeled outcome).
    #
    # `execution_started` distinguishes two very different reasons
    # `final_run` might still be `None`: PRE-EXECUTION LOCK-RELEASE WINDOW
    # -- if `create_run_from_plan`/the first two `save_run` calls
    # themselves raise (e.g. `RunStateWriteError` from a disk-full/
    # permission failure), NOTHING has mutated the project and NO durable
    # `RunRecord` for this `run_id` was ever fully persisted -- the step
    # loop below never even started. Leaving the lock held in that case
    # would be worse than useless: `orch recover <run_id>` could never
    # find a `RunRecord` to act on, permanently blocking this project with
    # no path to resolution at all. So `finally` releases the lock THIS
    # run itself just acquired when `execution_started` is still `False`
    # -- there is no unresolved project mutation to protect. Once
    # `execution_started` becomes `True` (a durable `RUNNING` `RunRecord`
    # now exists and the step loop is about to begin), any further
    # unmodeled exception instead fails closed exactly as before: it is no
    # longer provable that nothing was mutated, and `orch recover` can now
    # actually find this run's `RunRecord`.
    final_run: RunRecord | None = None
    execution_started = False
    try:
        run = create_run_from_plan(persisted, preflight, run_id=run_id)
        save_run(loaded.orch_dir, run)
        run = dataclasses.replace(run, status=transition_run(run.status, RunStatus.RUNNING), started_at=_utc_now_iso())
        save_run(loaded.orch_dir, run)
        execution_started = True

        context = _RunExecutionContext(
            loaded=loaded,
            run=run,
            engine=resolved_engine,
            expected_fingerprint=preflight.current_fingerprint,
            change_generators=resolved_generators,
            config=resolved_config,
            command_timeout_seconds=command_timeout_seconds,
            change_generation_timeout_seconds=change_generation_timeout_seconds,
            max_context_bytes=max_context_bytes,
        )
        final_run = _run_step_loop(context, persisted.plan, execution_order)
        return StartOutcome(started=True, eligibility=eligibility, run=final_run)
    finally:
        # A HARD process kill bypasses this `finally` entirely and leaves
        # the lock in place on purpose -- that is the durable signal `orch
        # recover` looks for (see `orch.execution_lock`'s module
        # docstring). `execution_started` covers the PRE-EXECUTION window
        # (see above); `_lock_release_is_safe` covers every modeled
        # in-process outcome, including -- critically -- refusing to
        # release while durably PAUSED (see that function).
        if final_run is not None:
            safe_to_release = _lock_release_is_safe(final_run)
        else:
            safe_to_release = not execution_started
        if safe_to_release:
            try:
                release_execution_lock(loaded.orch_dir, run_id=run_id)
            except (ExecutionLockOwnershipError, OSError):
                pass


# ---------------------------------------------------------------------------
# Human approval + durable pause/resume
#
# `orch.executor` above executes automatic work and durably PAUSES (never
# refuses eligibility outright -- see `check_start_eligibility`'s updated
# docstring) at the first step whose CURRENT permission classification is
# `HUMAN_APPROVAL_REQUIRED` and has no existing valid approval. Everything
# below is what turns that pause into a resumable, explicitly human-decided
# continuation:
#
#     orch approve RUN_ID / orch reject RUN_ID  -- record the human's
#         decision durably. NEITHER executes anything -- see
#         `approve_run`/`reject_run`'s "APPROVE DOES NOT EXECUTE".
#         Rejection additionally rolls back this run's own prior
#         Orch-applied mutations (see `reject_run`).
#     orch resume RUN_ID -- re-validates EVERYTHING (project identity,
#         self-repository safety, approval binding, current permission,
#         pause-fingerprint match, execution-lock ownership) before ever
#         reclaiming execution and re-entering `_run_step_loop` -- see
#         `resume_run`.
#
# CONCURRENCY: `orch.recovery_claim`'s project-wide exclusive claim
# (originally built for crash recovery) is reused, unchanged, as this
# module's OWN "one project-management operation at a time" mutex for
# resume/reject (see `_claim_project_operation_or_refuse`) -- the SAME
# claim file is what makes "recovery active -> resume/reject refuse" and
# "resume/reject active -> recovery refuses" true for free, without a
# second, parallel lock file to keep in sync with the first (see
# `orch.recovery_claim`'s module docstring).
# ---------------------------------------------------------------------------


def _run_project_identity_matches(run: RunRecord, project_root: Path) -> bool:
    """Mirrors `orch.crash_recovery._project_identity_matches` exactly --
    kept as an independent, small duplication rather than a shared import,
    consistent with this codebase's convention of each safety-critical
    module re-deriving its own identity/path checks (see
    `orch.file_application`'s module docstring for why).
    """
    try:
        run_root = Path(run.project_root).resolve()
    except OSError:
        return False
    resolved = Path(project_root).resolve()
    if os.name == "nt":
        run_root = Path(os.path.normcase(str(run_root)))
        resolved = Path(os.path.normcase(str(resolved)))
    return run_root == resolved


def _safe_peek_execution_lock(orch_dir: Path) -> tuple[ExecutionLock | None, bool]:
    try:
        return read_execution_lock(orch_dir), False
    except ExecutionLockCorruptionError:
        return None, True


def _resolve_claim_liveness(host: str | None, pid: int, checker: LivenessChecker) -> ProcessLiveness:
    """Mirrors `orch.crash_recovery._resolve_liveness` exactly -- see that
    function's docstring for why `host is None` is ALSO always `UNKNOWN`
    (never "assume this machine").
    """
    if host is None or host != current_host():
        return ProcessLiveness.UNKNOWN
    return checker(pid)


class _ClaimFailureKind(Enum):
    ALREADY_IN_PROGRESS = "already_in_progress"
    CORRUPT = "corrupt"


def _claim_project_operation_or_refuse(
    loaded: LoadedProject, run_id: str, checker: LivenessChecker
) -> tuple[RecoveryClaim | None, tuple[_ClaimFailureKind, str] | None]:
    """Atomically acquire this project's shared operation claim (see
    module docstring "CONCURRENCY"). Reclaims a claim whose owner has been
    PROVEN dead (never merely old), exactly like
    `orch.crash_recovery._claim_recovery_or_refuse`. Returns `(claim,
    None)` on success, or `(None, (kind, message))` describing why not --
    the caller wraps `(kind, message)` into its own specific refusal code.
    """
    host = current_host()
    for _ in range(2):  # one direct attempt, one retry after a successful reclaim
        try:
            claim = acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=host)
            return claim, None
        except RecoveryClaimHeldError as exc:
            liveness = _resolve_claim_liveness(exc.claim.host, exc.claim.process_id, checker)
            if liveness == ProcessLiveness.DEAD:
                try:
                    clear_dead_recovery_claim(loaded.orch_dir, exc.claim)
                except RecoveryClaimOwnershipError:
                    pass  # someone else already reclaimed/replaced it -- retry the acquire below
                continue
            message = (
                f"Another Orch recovery/approval/resume operation is already in progress for this "
                f"project (process {exc.claim.process_id}, run '{exc.claim.run_id}')."
            )
            return None, (_ClaimFailureKind.ALREADY_IN_PROGRESS, message)
        except RecoveryClaimCorruptionError as exc:
            return None, (_ClaimFailureKind.CORRUPT, str(exc))

    return None, (
        _ClaimFailureKind.ALREADY_IN_PROGRESS,
        "Could not determine claim state after reclaiming a dead attempt; try again.",
    )


# ---------------------------------------------------------------------------
# orch approve / orch reject
# ---------------------------------------------------------------------------


class ApprovalDecisionRefusalCode(str, Enum):
    """A stable, GUI-switchable reason `orch approve`/`orch reject` refused."""

    RUN_NOT_FOUND = "run_not_found"
    RUN_STATE_CORRUPT = "run_state_corrupt"
    PROJECT_IDENTITY_MISMATCH = "project_identity_mismatch"
    NOT_WAITING_FOR_APPROVAL = "not_waiting_for_approval"
    APPROVAL_STATE_INVALID = "approval_state_invalid"
    DECISION_ALREADY_FINAL = "decision_already_final"
    OPERATION_ALREADY_IN_PROGRESS = "operation_already_in_progress"
    OPERATION_CLAIM_CORRUPT = "operation_claim_corrupt"
    NO_MATCHING_EXECUTION_LOCK = "no_matching_execution_lock"


@dataclass(frozen=True)
class ApprovalDecisionRefusal:
    code: ApprovalDecisionRefusalCode
    message: str


@dataclass(frozen=True)
class ApprovalDecisionOutcome:
    """Structured result of `approve_run` (and the non-rollback part of
    `reject_run`) -- see module docstring "APPROVE DOES NOT EXECUTE".

    `decided` is True exactly when THIS call itself recorded a NEW
    decision. `already_decided` is True when the approval was already in
    the EXACT requested terminal state -- a harmless, idempotent no-op
    (see module docstring "REPEATED APPROVE"), never an error. Exactly one
    of `decided`/`already_decided`/`refusals` is meaningful for any given
    outcome. `run` carries the (possibly just-updated) `ApprovalRequest`
    for display; `approval` is that same request directly, for
    convenience.
    """

    decided: bool
    already_decided: bool
    refusals: tuple[ApprovalDecisionRefusal, ...]
    run: RunRecord | None
    approval: ApprovalRequest | None


@dataclass(frozen=True)
class RejectionOutcome:
    """Structured result of `reject_run` -- see module docstring "REJECTION".

    `rejected` is True once the approval reaches `REJECTED` (this call, or
    already). `rolled_back_paths`/`manual_attention_paths`/`lock_released`
    describe what happened to this run's own prior Orch-applied file
    changes -- the SAME concepts as `orch.crash_recovery.RecoveryOutcome`,
    deliberately mirrored rather than renamed, since a future GUI already
    knows how to render them.
    """

    rejected: bool
    already_decided: bool
    refusals: tuple[ApprovalDecisionRefusal, ...]
    run: RunRecord | None
    approval: ApprovalRequest | None
    rolled_back_paths: tuple[str, ...] = ()
    manual_attention_paths: tuple[str, ...] = ()
    lock_released: bool = False


@dataclass(frozen=True)
class _PendingApprovalLookup:
    run: RunRecord | None
    step_state: RunStepState | None
    approval: ApprovalRequest | None
    refusal: ApprovalDecisionRefusal | None


def _load_run_for_decision(loaded: LoadedProject, run_id: str) -> _PendingApprovalLookup:
    """Load `run_id` and locate its single coherent pending-approval step
    state -- the shared preamble for `approve_run`/`reject_run`. Never
    raises; every failure mode becomes a structured `refusal`.
    """
    try:
        run = load_run(loaded.orch_dir, run_id)
    except (RunNotFoundError, RunStateCorruptionError) as exc:
        code = (
            ApprovalDecisionRefusalCode.RUN_NOT_FOUND
            if isinstance(exc, RunNotFoundError)
            else ApprovalDecisionRefusalCode.RUN_STATE_CORRUPT
        )
        return _PendingApprovalLookup(run=None, step_state=None, approval=None, refusal=ApprovalDecisionRefusal(code, str(exc)))

    if not _run_project_identity_matches(run, loaded.root):
        refusal = ApprovalDecisionRefusal(
            ApprovalDecisionRefusalCode.PROJECT_IDENTITY_MISMATCH,
            f"Run '{run_id}' belongs to project '{run.project_root}', not '{loaded.root}'.",
        )
        return _PendingApprovalLookup(run=run, step_state=None, approval=None, refusal=refusal)

    if run.status != RunStatus.WAITING_FOR_APPROVAL:
        refusal = ApprovalDecisionRefusal(
            ApprovalDecisionRefusalCode.NOT_WAITING_FOR_APPROVAL,
            f"Run '{run_id}' is not waiting for approval (current status: '{run.status.value}').",
        )
        return _PendingApprovalLookup(run=run, step_state=None, approval=None, refusal=refusal)

    current_id = run.current_step_id
    step_state = next((s for s in run.steps if s.step_id == current_id), None) if current_id is not None else None
    if step_state is None or step_state.status != StepStatus.WAITING_FOR_APPROVAL or step_state.approval_id is None:
        refusal = ApprovalDecisionRefusal(
            ApprovalDecisionRefusalCode.APPROVAL_STATE_INVALID,
            f"Run '{run_id}' has no coherent pending-approval step state.",
        )
        return _PendingApprovalLookup(run=run, step_state=None, approval=None, refusal=refusal)

    approval = next((a for a in run.approval_requests if a.approval_id == step_state.approval_id), None)
    if approval is None:
        refusal = ApprovalDecisionRefusal(
            ApprovalDecisionRefusalCode.APPROVAL_STATE_INVALID,
            f"Run '{run_id}' references approval '{step_state.approval_id}', which does not exist.",
        )
        return _PendingApprovalLookup(run=run, step_state=step_state, approval=None, refusal=refusal)

    return _PendingApprovalLookup(run=run, step_state=step_state, approval=approval, refusal=None)


def _replace_approval(run: RunRecord, decided: ApprovalRequest) -> RunRecord:
    new_approvals = tuple(decided if a.approval_id == decided.approval_id else a for a in run.approval_requests)
    return dataclasses.replace(run, approval_requests=new_approvals)


def approve_run(
    project_root: Path | str,
    run_id: str,
    *,
    note: str | None = None,
    process_liveness_checker: LivenessChecker = check_process_liveness,
) -> ApprovalDecisionOutcome:
    """Durably record human APPROVAL of `run_id`'s current pending step.

    NEVER executes anything -- see module docstring "APPROVE DOES NOT
    EXECUTE"; only `orch.executor.resume_run` ever acts on an approved
    decision. Idempotent: calling this again after the SAME approval was
    already approved is a harmless no-op (`already_decided=True`);
    calling it on an already-REJECTED approval is refused
    (`DECISION_ALREADY_FINAL`) -- a decision, once final, never flips (see
    `orch.approval_model`'s "IMMUTABLE ONCE DECIDED").

    CONCURRENCY: reading the approval's current status and durably saving
    a new decision is NOT atomic on its own -- `orch.run_state.save_run`
    is a plain last-writer-wins file replace, with no compare-and-swap.
    Without serialization, a concurrent `orch reject` could read the same
    PENDING approval this call just read, and whichever of the two
    `save_run` calls lands second would silently discard the other's
    decision -- an approval must NEVER end up both `APPROVED` and
    `REJECTED` depending on write order. This function therefore acquires
    this project's shared operation claim (see module docstring
    "CONCURRENCY") BEFORE reading the state its decision is actually based
    on, and re-loads the run fresh after acquiring it (mirroring
    `resume_run`'s "RE-CHECK") -- an initial lookup done before the claim
    is used only for diagnostics on an early refusal, never as the basis
    for the decision itself. `orch.executor.reject_run` acquires the same
    claim the same way, so the two can never race each other.
    """
    loaded = load_initialized_project(project_root)
    lookup = _load_run_for_decision(loaded, run_id)
    if lookup.refusal is not None:
        return ApprovalDecisionOutcome(decided=False, already_decided=False, refusals=(lookup.refusal,), run=lookup.run, approval=None)

    claim, claim_failure = _claim_project_operation_or_refuse(loaded, run_id, process_liveness_checker)
    if claim_failure is not None:
        kind, message = claim_failure
        code = (
            ApprovalDecisionRefusalCode.OPERATION_CLAIM_CORRUPT
            if kind is _ClaimFailureKind.CORRUPT
            else ApprovalDecisionRefusalCode.OPERATION_ALREADY_IN_PROGRESS
        )
        return ApprovalDecisionOutcome(
            decided=False, already_decided=False, refusals=(ApprovalDecisionRefusal(code, message),), run=lookup.run, approval=None
        )

    try:
        fresh_lookup = _load_run_for_decision(loaded, run_id)
        if fresh_lookup.refusal is not None:
            return ApprovalDecisionOutcome(decided=False, already_decided=False, refusals=(fresh_lookup.refusal,), run=fresh_lookup.run, approval=None)

        run = fresh_lookup.run
        approval = fresh_lookup.approval
        assert run is not None and approval is not None

        if approval.status == ApprovalStatus.APPROVED:
            return ApprovalDecisionOutcome(decided=False, already_decided=True, refusals=(), run=run, approval=approval)
        if approval.status == ApprovalStatus.REJECTED:
            refusal = ApprovalDecisionRefusal(
                ApprovalDecisionRefusalCode.DECISION_ALREADY_FINAL,
                f"Approval '{approval.approval_id}' was already rejected and cannot be approved.",
            )
            return ApprovalDecisionOutcome(decided=False, already_decided=False, refusals=(refusal,), run=run, approval=approval)

        decided_approval = decide_approval(approval, approved=True, decided_at=_utc_now_iso(), note=note)
        updated_run = _replace_approval(run, decided_approval)
        save_run(loaded.orch_dir, updated_run)
        return ApprovalDecisionOutcome(decided=True, already_decided=False, refusals=(), run=updated_run, approval=decided_approval)
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass


def _rollback_run_for_rejection(loaded: LoadedProject, run: RunRecord, rejected_step_id: str) -> tuple[tuple[str, ...], tuple[str, ...], RunRecord]:
    """Roll back every Orch-applied file change across ALL of `run`'s
    steps (reverse order), mark the rejected step and the run itself
    `CANCELLED`, and persist -- mirrors `orch.executor._rollback_and_merge`
    + `_finish_with_cancellation`'s file-rollback logic exactly, for a run
    being finalized via explicit human rejection rather than an
    in-process failure/cancellation.
    """
    applied: list[tuple[str, FileChangeRecord]] = [
        (step.step_id, record)
        for step in run.steps
        for record in step.file_changes
        if record.application_status == FileApplicationStatus.APPLIED
    ]
    rolled_back_paths: list[str] = []
    manual_attention_paths: list[str] = []
    updated_run = run

    if applied:
        records = tuple(record for _, record in applied)
        rolled_back = rollback_file_changes(loaded.root, records)
        by_step: dict[str, list[FileChangeRecord]] = {}
        for (step_id, _), updated in zip(applied, rolled_back):
            by_step.setdefault(step_id, []).append(updated)
        for step_id, step_records in by_step.items():
            updated_run = _mark_step(updated_run, step_id, file_changes=tuple(step_records))
        for record in rolled_back:
            if record.rollback_status == RollbackStatus.COMPLETED:
                rolled_back_paths.append(record.relative_path)
            elif record.rollback_status == RollbackStatus.FAILED:
                manual_attention_paths.append(record.relative_path)

    # Directories are rolled back SECOND, after every file -- see
    # `orch.executor._rollback_and_merge`'s identical ordering rationale.
    applied_dirs: list[tuple[str, DirectoryChangeRecord]] = [
        (step.step_id, record)
        for step in updated_run.steps
        for record in step.directory_changes
        if record.application_status == FileApplicationStatus.APPLIED and not record.existed_before
    ]
    if applied_dirs:
        dir_records = tuple(record for _, record in applied_dirs)
        rolled_back_dirs = rollback_directory_changes(loaded.root, dir_records)
        by_step_dirs: dict[str, list[DirectoryChangeRecord]] = {}
        for (step_id, _), updated in zip(applied_dirs, rolled_back_dirs):
            by_step_dirs.setdefault(step_id, []).append(updated)
        for step_id, step_records in by_step_dirs.items():
            updated_run = _mark_step(updated_run, step_id, directory_changes=tuple(step_records))
        for record in rolled_back_dirs:
            if record.rollback_status == RollbackStatus.COMPLETED:
                rolled_back_paths.append(record.relative_path)
            elif record.rollback_status == RollbackStatus.FAILED:
                manual_attention_paths.append(record.relative_path)

    updated_run = _mark_step(updated_run, rejected_step_id, status=StepStatus.CANCELLED, completed_at=_utc_now_iso())

    message = "Approval was rejected by the user; the task was cancelled."
    if manual_attention_paths:
        message += " ROLLBACK INCOMPLETE for one or more files -- manual review required."

    updated_run = dataclasses.replace(
        updated_run,
        status=transition_run(updated_run.status, RunStatus.CANCELLED),
        completed_at=_utc_now_iso(),
        error_message=message,
    )
    save_run(loaded.orch_dir, updated_run)
    return tuple(rolled_back_paths), tuple(manual_attention_paths), updated_run


def reject_run(
    project_root: Path | str,
    run_id: str,
    *,
    note: str | None = None,
    process_liveness_checker: LivenessChecker = check_process_liveness,
) -> RejectionOutcome:
    """Durably record human REJECTION of `run_id`'s current pending step,
    then roll back this run's own prior Orch-applied file changes and
    finalize it as `CANCELLED` -- see module docstring "REJECTION".

    Idempotent exactly like `approve_run`: already-`REJECTED` is a no-op;
    already-`APPROVED` is refused (`DECISION_ALREADY_FINAL`).

    CONCURRENCY: the decision itself, not just the rollback, is protected
    by this project's shared operation claim -- see `approve_run`'s
    "CONCURRENCY" for why an unprotected read-decide-`save_run` sequence
    would race a concurrent `orch approve` and could silently lose one
    decision to a last-writer-wins file replace. The claim is acquired
    BEFORE the approval's status is read, and the run is RE-LOADED after
    acquiring it (mirroring `resume_run`'s "RE-CHECK"); the decision is
    then saved durably WHILE STILL HOLDING the claim, before rollback is
    attempted. A hard crash between recording `REJECTED` and finishing the
    rollback therefore still leaves the claim held by this (now-dead)
    process -- exactly what `orch.crash_recovery`'s liveness-checked
    reclaim logic already expects (see that module's
    `_is_valid_intentional_pause`, which never treats a
    REJECTED-but-still-WAITING_FOR_APPROVAL run as an intentional pause).
    """
    loaded = load_initialized_project(project_root)
    lookup = _load_run_for_decision(loaded, run_id)
    if lookup.refusal is not None:
        return RejectionOutcome(rejected=False, already_decided=False, refusals=(lookup.refusal,), run=lookup.run, approval=None)

    claim, claim_failure = _claim_project_operation_or_refuse(loaded, run_id, process_liveness_checker)
    if claim_failure is not None:
        kind, message = claim_failure
        code = (
            ApprovalDecisionRefusalCode.OPERATION_CLAIM_CORRUPT
            if kind is _ClaimFailureKind.CORRUPT
            else ApprovalDecisionRefusalCode.OPERATION_ALREADY_IN_PROGRESS
        )
        return RejectionOutcome(
            rejected=False, already_decided=False, refusals=(ApprovalDecisionRefusal(code, message),), run=lookup.run, approval=None
        )

    try:
        fresh_lookup = _load_run_for_decision(loaded, run_id)
        if fresh_lookup.refusal is not None:
            return RejectionOutcome(rejected=False, already_decided=False, refusals=(fresh_lookup.refusal,), run=fresh_lookup.run, approval=None)

        run = fresh_lookup.run
        step_state = fresh_lookup.step_state
        approval = fresh_lookup.approval
        assert run is not None and step_state is not None and approval is not None

        if approval.status == ApprovalStatus.REJECTED:
            return RejectionOutcome(rejected=False, already_decided=True, refusals=(), run=run, approval=approval)
        if approval.status == ApprovalStatus.APPROVED:
            refusal = ApprovalDecisionRefusal(
                ApprovalDecisionRefusalCode.DECISION_ALREADY_FINAL,
                f"Approval '{approval.approval_id}' was already approved and cannot be rejected.",
            )
            return RejectionOutcome(rejected=False, already_decided=False, refusals=(refusal,), run=run, approval=approval)

        decided_approval = decide_approval(approval, approved=False, decided_at=_utc_now_iso(), note=note)
        run = _replace_approval(run, decided_approval)
        save_run(loaded.orch_dir, run)  # the DECISION is durable before rollback is attempted

        lock, lock_unreadable = _safe_peek_execution_lock(loaded.orch_dir)
        if lock_unreadable or lock is None or lock.run_id != run.run_id or lock.plan_id != run.plan_id:
            refusal = ApprovalDecisionRefusal(
                ApprovalDecisionRefusalCode.NO_MATCHING_EXECUTION_LOCK,
                f"Rejection was recorded, but this project's execution lock no longer matches run "
                f"'{run_id}'; rollback was not attempted. Use 'orch recover {run_id}' to resolve this.",
            )
            return RejectionOutcome(rejected=True, already_decided=False, refusals=(refusal,), run=run, approval=decided_approval)

        rolled_back_paths, manual_attention_paths, final_run = _rollback_run_for_rejection(loaded, run, step_state.step_id)
        lock_released = False
        if not manual_attention_paths:
            try:
                release_execution_lock(loaded.orch_dir, run_id=run.run_id)
                lock_released = True
            except (ExecutionLockOwnershipError, OSError):
                lock_released = False
        return RejectionOutcome(
            rejected=True,
            already_decided=False,
            refusals=(),
            run=final_run,
            approval=decided_approval,
            rolled_back_paths=rolled_back_paths,
            manual_attention_paths=manual_attention_paths,
            lock_released=lock_released,
        )
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass


# ---------------------------------------------------------------------------
# orch resume
# ---------------------------------------------------------------------------


class ResumeRefusalCode(str, Enum):
    """A stable, GUI-switchable reason `orch resume` refused BEFORE
    reclaiming execution -- see module docstring "RESUME ARCHITECTURE" and
    `resume_run`'s docstring for the full, ordered validation sequence.
    """

    RUN_NOT_FOUND = "run_not_found"
    RUN_STATE_CORRUPT = "run_state_corrupt"
    PROJECT_IDENTITY_MISMATCH = "project_identity_mismatch"
    SELF_REPOSITORY_BLOCKED = "self_repository_blocked"
    NOT_WAITING_FOR_APPROVAL = "not_waiting_for_approval"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_STATE_INVALID = "approval_state_invalid"
    PLAN_STATE_UNAVAILABLE = "plan_state_unavailable"
    PROJECT_RULES_PRESENT = "project_rules_present"
    PERMISSION_NOW_DENIED = "permission_now_denied"
    ACTION_NO_LONGER_SUPPORTED = "action_no_longer_supported"
    PAUSE_FINGERPRINT_CHANGED = "pause_fingerprint_changed"
    PAUSE_FINGERPRINT_UNKNOWN = "pause_fingerprint_unknown"
    NO_MATCHING_EXECUTION_LOCK = "no_matching_execution_lock"
    PROJECT_OWNED_BY_ANOTHER_EXECUTION = "project_owned_by_another_execution"
    RESUME_ALREADY_IN_PROGRESS = "resume_already_in_progress"
    RESUME_CLAIM_CORRUPT = "resume_claim_corrupt"


@dataclass(frozen=True)
class ResumeRefusal:
    code: ResumeRefusalCode
    message: str


@dataclass(frozen=True)
class ResumeOutcome:
    """The complete, structured result of one `resume_run` call.

    `resumed` is False exactly when execution was refused BEFORE
    reclaiming the execution lock or touching anything -- `refusals`
    explains why, and `run` is whatever was loaded purely for diagnostic
    display (never mutated). When `resumed` is True, `run` is the run's
    NEW final state: `SUCCEEDED`, `FAILED`, `CANCELLED`, or
    `WAITING_FOR_APPROVAL` again (a LATER approval-required step was
    reached -- see module docstring "MULTIPLE APPROVALS").
    """

    resumed: bool
    refusals: tuple[ResumeRefusal, ...]
    run: RunRecord | None


def resume_run(
    project_root: Path | str,
    run_id: str,
    *,
    change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    change_generation_timeout_seconds: float = DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS,
    max_context_bytes: int = DEFAULT_MAX_CONTEXT_FILE_BYTES,
    process_liveness_checker: LivenessChecker = check_process_liveness,
) -> ResumeOutcome:
    """Resume `run_id` after its current step's approval was APPROVED.

    Validates, IN ORDER, before ever reclaiming execution (see module
    docstring "RESUME" and this milestone's "APPROVAL VALIDATION ON
    RESUME"): the run exists and parses; project identity; self-repository
    safety; `run.status == WAITING_FOR_APPROVAL`; a coherent pending-step/
    approval state exists and is `APPROVED` (never `PENDING` --
    `APPROVAL_REQUIRED` -- and never `REJECTED`, which can never coexist
    with a valid wait); the approval's EXACT binding (step_id, action_type,
    targets, command_spec) still matches the live plan step; the plan
    still supports that action type; no project rules are in effect; the
    step's CURRENT permission is not `DENIED`; the durable pause
    fingerprint MATCHES the project's current state (never a stale or
    unknown comparison); and the execution lock still matches this exact
    run/plan. Only THEN is the shared project operation claim acquired,
    execution-lock ownership atomically handed off to this process (see
    `orch.execution_lock.reacquire_execution_lock_for_resume`), and
    `_run_step_loop` re-entered -- continuing from exactly the persisted
    step states (see that function's "EXACTLY-ONCE STEP SAFETY").

    Any failed check fails closed: no project file is read for content,
    no `RunRecord` field is mutated, and the execution lock is never
    touched, before every single one of these has passed.
    """
    loaded = load_initialized_project(project_root)

    try:
        run = load_run(loaded.orch_dir, run_id)
    except (RunNotFoundError, RunStateCorruptionError) as exc:
        code = ResumeRefusalCode.RUN_NOT_FOUND if isinstance(exc, RunNotFoundError) else ResumeRefusalCode.RUN_STATE_CORRUPT
        return ResumeOutcome(resumed=False, refusals=(ResumeRefusal(code, str(exc)),), run=None)

    if not _run_project_identity_matches(run, loaded.root):
        refusal = ResumeRefusal(
            ResumeRefusalCode.PROJECT_IDENTITY_MISMATCH,
            f"Run '{run_id}' belongs to project '{run.project_root}', not '{loaded.root}'.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    if is_orch_source_repository(loaded.root):
        refusal = ResumeRefusal(
            ResumeRefusalCode.SELF_REPOSITORY_BLOCKED,
            "This target was detected as Orch's own source repository. Orch will not resume "
            "execution against its own checkout.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    if run.status != RunStatus.WAITING_FOR_APPROVAL:
        refusal = ResumeRefusal(
            ResumeRefusalCode.NOT_WAITING_FOR_APPROVAL,
            f"Run '{run_id}' is not waiting for approval (current status: '{run.status.value}').",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    current_id = run.current_step_id
    step_state = next((s for s in run.steps if s.step_id == current_id), None) if current_id is not None else None
    if step_state is None or step_state.status != StepStatus.WAITING_FOR_APPROVAL or step_state.approval_id is None:
        refusal = ResumeRefusal(
            ResumeRefusalCode.APPROVAL_STATE_INVALID, f"Run '{run_id}' has no coherent pending-approval step state."
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    approval = next((a for a in run.approval_requests if a.approval_id == step_state.approval_id), None)
    if approval is None or approval.status == ApprovalStatus.REJECTED:
        refusal = ResumeRefusal(
            ResumeRefusalCode.APPROVAL_STATE_INVALID,
            f"Run '{run_id}' has no valid resumable approval (missing, or already rejected).",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)
    if approval.status == ApprovalStatus.PENDING:
        refusal = ResumeRefusal(
            ResumeRefusalCode.APPROVAL_REQUIRED,
            f"Step '{step_state.step_id}' is still awaiting a decision. Run 'orch approve {run_id}' first.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    try:
        persisted_plan = load_plan(loaded.orch_dir, run.plan_id)
    except (PlanNotFoundError, PlanStateCorruptionError) as exc:
        refusal = ResumeRefusal(ResumeRefusalCode.PLAN_STATE_UNAVAILABLE, str(exc))
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    step = next((s for s in persisted_plan.plan.steps if s.step_id == current_id), None)
    if step is None:
        refusal = ResumeRefusal(
            ResumeRefusalCode.APPROVAL_STATE_INVALID, f"Step '{current_id}' no longer exists in plan '{run.plan_id}'."
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    binding_matches = (
        approval.run_id == run.run_id
        and approval.plan_id == run.plan_id
        and approval.step_id == step.step_id
        and approval.action_type == step.proposed_action_type.value
        and approval.targets == step.target_paths
        and approval.command_spec == step.command_spec
    )
    if not binding_matches:
        refusal = ResumeRefusal(
            ResumeRefusalCode.APPROVAL_STATE_INVALID,
            f"Approval '{approval.approval_id}' no longer matches step '{step.step_id}' exactly; refusing "
            "to trust it.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    if step.proposed_action_type not in EXECUTOR_SUPPORTED_ACTION_TYPES:
        refusal = ResumeRefusal(
            ResumeRefusalCode.ACTION_NO_LONGER_SUPPORTED,
            f"Step '{step.step_id}' uses an action type this executor does not support.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    if loaded.profile.project_rules:
        refusal = ResumeRefusal(
            ResumeRefusalCode.PROJECT_RULES_PRESENT,
            f"This project has {len(loaded.profile.project_rules)} human-defined rule(s) in effect; "
            "resume is blocked until they are reviewed.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    resolved_engine = engine if engine is not None else PermissionEngine(loaded.root)
    fresh_permission = classify_plan_step(step, resolved_engine)
    if fresh_permission.outcome == PermissionOutcome.DENIED:
        refusal = ResumeRefusal(
            ResumeRefusalCode.PERMISSION_NOW_DENIED,
            f"Step '{step.step_id}' is now denied by current policy ({fresh_permission.reason}); a prior "
            "approval can never override a newer denial.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    if run.pause_fingerprint is None:
        refusal = ResumeRefusal(
            ResumeRefusalCode.PAUSE_FINGERPRINT_UNKNOWN,
            f"Run '{run_id}' has no recorded pause checkpoint to verify against.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    fresh_snapshot = build_project_snapshot(loaded.root)
    fresh_fingerprint = compute_snapshot_fingerprint(fresh_snapshot, loaded.profile)
    comparison = compare_snapshot_fingerprints(run.pause_fingerprint, fresh_fingerprint)
    if comparison == FingerprintComparison.CHANGED:
        refusal = ResumeRefusal(
            ResumeRefusalCode.PAUSE_FINGERPRINT_CHANGED,
            "The project changed while this run was waiting for approval. Refusing to resume -- no "
            "file was touched, and the external change was not overwritten.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)
    if comparison == FingerprintComparison.UNKNOWN:
        refusal = ResumeRefusal(
            ResumeRefusalCode.PAUSE_FINGERPRINT_UNKNOWN,
            "Whether the project changed while this run was waiting for approval could not be fully "
            "verified. Refusing to resume.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    lock, lock_unreadable = _safe_peek_execution_lock(loaded.orch_dir)
    if lock_unreadable or lock is None:
        refusal = ResumeRefusal(
            ResumeRefusalCode.NO_MATCHING_EXECUTION_LOCK,
            f"Run '{run_id}' has no matching execution lock; refusing to resume.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)
    if lock.run_id != run.run_id or lock.plan_id != run.plan_id:
        refusal = ResumeRefusal(
            ResumeRefusalCode.PROJECT_OWNED_BY_ANOTHER_EXECUTION,
            f"This project's execution lock is currently held by a different run ('{lock.run_id}'), "
            f"not '{run_id}'.",
        )
        return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

    claim, claim_failure = _claim_project_operation_or_refuse(loaded, run_id, process_liveness_checker)
    if claim_failure is not None:
        kind, message = claim_failure
        code = ResumeRefusalCode.RESUME_CLAIM_CORRUPT if kind is _ClaimFailureKind.CORRUPT else ResumeRefusalCode.RESUME_ALREADY_IN_PROGRESS
        return ResumeOutcome(resumed=False, refusals=(ResumeRefusal(code, message),), run=run)

    try:
        # RE-CHECK relevant state after claim: state may have changed
        # between the initial inspection above and exclusive resume
        # ownership -- re-read the execution lock fresh (mirrors
        # `orch.crash_recovery`'s identical "RE-CHECK" step).
        fresh_lock, fresh_lock_unreadable = _safe_peek_execution_lock(loaded.orch_dir)
        if fresh_lock_unreadable or fresh_lock is None or fresh_lock.run_id != run.run_id or fresh_lock.plan_id != run.plan_id:
            refusal = ResumeRefusal(
                ResumeRefusalCode.NO_MATCHING_EXECUTION_LOCK,
                f"Run '{run_id}''s execution lock changed just before resume could reclaim it; refusing "
                "to proceed.",
            )
            return ResumeOutcome(resumed=False, refusals=(refusal,), run=run)

        # EXECUTION LOCK HANDOFF: refresh process ownership to THIS
        # process -- safe here specifically because the exclusive claim
        # above serializes this against any other concurrent resume.
        reacquire_execution_lock_for_resume(loaded.orch_dir, run_id=run.run_id, plan_id=run.plan_id)

        resumed_run = dataclasses.replace(run, status=transition_run(run.status, RunStatus.RUNNING))
        save_run(loaded.orch_dir, resumed_run)

        resolved_config = config if config is not None else load_config()
        resolved_generators = (
            change_generators if change_generators is not None else build_provider_chain(resolved_config)
        )
        execution_order = compute_execution_order(persisted_plan.plan)

        context = _RunExecutionContext(
            loaded=loaded,
            run=resumed_run,
            engine=resolved_engine,
            expected_fingerprint=fresh_fingerprint,
            change_generators=resolved_generators,
            config=resolved_config,
            command_timeout_seconds=command_timeout_seconds,
            change_generation_timeout_seconds=change_generation_timeout_seconds,
            max_context_bytes=max_context_bytes,
        )
        final_run = _run_step_loop(context, persisted_plan.plan, execution_order)

        if _lock_release_is_safe(final_run):
            try:
                release_execution_lock(loaded.orch_dir, run_id=run.run_id)
            except (ExecutionLockOwnershipError, OSError):
                pass

        outcome = ResumeOutcome(resumed=True, refusals=(), run=final_run)
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass

    return outcome

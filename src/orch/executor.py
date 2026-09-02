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
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from orch.change_set_validator import validate_change_set
from orch.command_execution import DEFAULT_COMMAND_TIMEOUT_SECONDS, execute_command_spec
from orch.config import OrchConfig, load_config
from orch.errors import InvalidCommandSpecError
from orch.execution_lock import (
    ExecutionLockHeldError,
    ExecutionLockOwnershipError,
    acquire_execution_lock,
    release_execution_lock,
)
from orch.execution_order import PlanDependencyCycleError, compute_execution_order
from orch.execution_preflight import ExecutionPreflight, compute_execution_preflight
from orch.file_application import apply_prepared_change_set, prepare_change_set, rollback_file_changes
from orch.permissions import ActionType, PermissionEngine, PermissionOutcome, is_path_within_root
from orch.plan_loader import load_plan
from orch.plan_model import PLAN_SCHEMA_VERSION_V2, PlanStep, ProjectPlan
from orch.plan_permissions import classify_plan_step
from orch.project_init import build_provider_chain
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_snapshot import build_project_snapshot
from orch.providers.change_generation import ChangeGenerationRequest, FileContext
from orch.providers.router import AnalyzerRouter
from orch.run_creation import create_run_from_plan, new_run_id
from orch.run_model import (
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    StepStatus,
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
# incidental side effect of a change elsewhere.
EXECUTOR_SUPPORTED_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.READ_FILE,
        ActionType.CREATE_FILE,
        ActionType.EDIT_FILE,
        ActionType.DELETE_FILE,
        ActionType.RUN_TESTS,
        ActionType.RUN_BUILD,
        ActionType.RUN_LINTER,
    }
)

_MUTATION_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {ActionType.CREATE_FILE, ActionType.EDIT_FILE, ActionType.DELETE_FILE}
)
_COMMAND_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {ActionType.RUN_TESTS, ActionType.RUN_BUILD, ActionType.RUN_LINTER}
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
    APPROVAL_FLOW_NOT_IMPLEMENTED = "approval_flow_not_implemented"
    PROJECT_EXECUTION_LOCKED = "project_execution_locked"


@dataclass(frozen=True)
class StartRefusal:
    code: StartRefusalCode
    message: str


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
    refusal (preflight blockers, unsupported action types, approval-
    required steps) is collected together so a caller sees the complete
    picture in one refusal, not just the first problem found.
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

    if persisted.plan.schema_version != PLAN_SCHEMA_VERSION_V2:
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
        refusals.append(
            StartRefusal(
                StartRefusalCode.UNSUPPORTED_ACTION_TYPE,
                "Step(s) use action types this first executor does not support yet: "
                f"{', '.join(unsupported_step_ids)}.",
            )
        )

    approval_required_step_ids = tuple(
        p.step_id for p in preflight.current_permissions if p.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED
    )
    if approval_required_step_ids:
        refusals.append(
            StartRefusal(
                StartRefusalCode.APPROVAL_FLOW_NOT_IMPLEMENTED,
                "Step(s) require human approval, and interactive approval/resume is not "
                f"implemented yet: {', '.join(approval_required_step_ids)}.",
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
    eligibility: StartEligibility
    expected_fingerprint: SnapshotFingerprint
    change_generators: list
    config: OrchConfig
    command_timeout_seconds: float
    change_generation_timeout_seconds: float
    max_context_bytes: int
    applied_file_changes: list = dataclasses.field(default_factory=list)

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
    loaded = context.loaded
    _check_fingerprint(loaded, context.expected_fingerprint)

    fresh_permission = classify_plan_step(step, PermissionEngine(loaded.root))
    if fresh_permission.outcome != PermissionOutcome.AUTOMATIC:
        raise _StepExecutionFailed(
            f"Step '{step.step_id}' is no longer automatically permitted ({fresh_permission.reason})."
        )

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


def _execute_command_step(context: _RunExecutionContext, step: PlanStep) -> None:
    loaded = context.loaded
    _check_fingerprint(loaded, context.expected_fingerprint)

    assert step.command_spec is not None  # guaranteed: v2 schema + EXECUTOR_SUPPORTED_ACTION_TYPES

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
    """Roll back every file this run successfully applied, merge the updated
    `FileChangeRecord`s back onto their owning steps, and return whether
    any individual rollback FAILED (never claim success if one did).
    """
    if not context.applied_file_changes:
        return False

    records = tuple(record for _, record in context.applied_file_changes)
    rolled_back = rollback_file_changes(context.loaded.root, records)

    by_step: dict[str, list[FileChangeRecord]] = {}
    for (step_id, _), updated in zip(context.applied_file_changes, rolled_back):
        by_step.setdefault(step_id, []).append(updated)

    run = context.run
    for step_id, step_records in by_step.items():
        run = _mark_step(run, step_id, file_changes=tuple(step_records))
    context.run = run

    return any(record.rollback_status == RollbackStatus.FAILED for record in rolled_back)


def _finish_with_failure(context: _RunExecutionContext, message: str) -> StartOutcome:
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
    return StartOutcome(started=True, eligibility=context.eligibility, run=context.run)


def _finish_with_cancellation(context: _RunExecutionContext) -> StartOutcome:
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
    return StartOutcome(started=True, eligibility=context.eligibility, run=context.run)


def start_run(
    project_root: Path | str,
    plan_id: str,
    *,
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
    """
    loaded = load_initialized_project(project_root)
    persisted = load_plan(loaded.orch_dir, plan_id)

    eligibility = check_start_eligibility(persisted, loaded.root, engine=engine)
    if not eligibility.eligible:
        return StartOutcome(started=False, eligibility=eligibility, run=None)

    preflight = eligibility.preflight
    assert preflight is not None  # eligible implies preflight was computed
    execution_order = eligibility.execution_order
    assert execution_order is not None  # eligible implies the execution order was computed

    resolved_config = config if config is not None else load_config()
    resolved_generators = (
        change_generators if change_generators is not None else build_provider_chain(resolved_config)
    )

    # ONE ACTIVE EXECUTION PER PROJECT: the run_id is generated here, BEFORE
    # the lock is acquired, and reused for both the lock and the RunRecord
    # itself -- see `orch.execution_lock`'s "ATOMICITY" for why acquisition
    # itself (not a separate "is it locked" check) is the authoritative
    # refusal point. A second, concurrent `orch start` against this project
    # fails here -- BEFORE any RunRecord exists, before the provider is ever
    # called, and before any project mutation -- never a silently stolen or
    # "this looks stale" lock (see that module's "STALENESS").
    run_id = new_run_id()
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
    # (in-process) exit path below -- success, a handled failure, or a
    # handled cancellation -- and is what `finally` inspects to decide
    # whether the project is actually safe to unlock. It stays `None` only
    # if an UNEXPECTED exception escapes all of the handling below (a bug,
    # not a modeled outcome).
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
            eligibility=eligibility,
            expected_fingerprint=preflight.current_fingerprint,
            change_generators=resolved_generators,
            config=resolved_config,
            command_timeout_seconds=command_timeout_seconds,
            change_generation_timeout_seconds=change_generation_timeout_seconds,
            max_context_bytes=max_context_bytes,
        )

        try:
            for step in execution_order:
                context.run = _mark_step(context.run, step.step_id, status=StepStatus.RUNNING, started_at=_utc_now_iso(), set_current=True)
                context.save()

                action = step.proposed_action_type
                if action == ActionType.READ_FILE:
                    _execute_read_step(loaded.root, step)
                    context.run = _mark_step(context.run, step.step_id, status=StepStatus.SUCCEEDED, completed_at=_utc_now_iso())
                    context.save()
                elif action in _MUTATION_ACTION_TYPES:
                    _execute_mutation_step(context, persisted.plan, step)
                elif action in _COMMAND_ACTION_TYPES:
                    _execute_command_step(context, step)
                else:  # pragma: no cover -- excluded by check_start_eligibility before a run ever starts
                    raise _StepExecutionFailed(f"Unsupported action type reached the executor: {action.value}")
        except KeyboardInterrupt:
            outcome = _finish_with_cancellation(context)
            final_run = outcome.run
            return outcome
        except (_StepExecutionFailed, _StaleFingerprintDetected) as exc:
            outcome = _finish_with_failure(context, str(exc))
            final_run = outcome.run
            return outcome

        context.run = dataclasses.replace(
            context.run, status=transition_run(context.run.status, RunStatus.SUCCEEDED), completed_at=_utc_now_iso()
        )
        context.save()
        final_run = context.run
        return StartOutcome(started=True, eligibility=eligibility, run=context.run)
    finally:
        # NEVER an unconditional release: a NORMAL (in-process) failure or
        # cancellation whose own rollback did NOT fully complete (some
        # Orch-applied file's `rollback_status` is still `FAILED`) leaves
        # the project in exactly the same unresolved state a hard crash
        # would -- the lock must stay held so a subsequent `orch start`
        # still refuses (`PROJECT_EXECUTION_LOCKED`) until `orch recover`
        # resolves it, exactly like the hard-crash case. `final_run` is
        # `None` only for an unexpected exception this function did not
        # model -- fail closed there too (leave it locked) rather than
        # guess it is safe to release. See `orch.run_summary.summarize_file_changes`:
        # `RESTORATION_INCOMPLETE` is the ONLY outcome that blocks release;
        # `NO_CHANGES`/`RESTORED`/`RETAINED` (a successful run's INTENDED
        # changes, never rolled back) all mean nothing is left unresolved.
        #
        # A HARD process kill bypasses this `finally` entirely and leaves
        # the lock in place on purpose -- that is the durable signal `orch
        # recover` looks for (see `orch.execution_lock`'s module
        # docstring). A failure to remove our own lock file here (e.g. a
        # transient OSError) is deliberately swallowed rather than masking
        # the run's real outcome -- it just leaves the project locked,
        # which is the safe (fails-closed) direction.
        if final_run is not None:
            safe_to_release = summarize_file_changes(final_run).outcome != FileChangeOutcome.RESTORATION_INCOMPLETE
        else:
            # No modeled outcome was ever produced -- see "PRE-EXECUTION
            # LOCK-RELEASE WINDOW" above. Safe to release ONLY if the
            # unexpected exception happened before the step loop could
            # possibly have mutated anything; otherwise fail closed.
            safe_to_release = not execution_started
        if safe_to_release:
            try:
                release_execution_lock(loaded.orch_dir, run_id=run_id)
            except (ExecutionLockOwnershipError, OSError):
                pass

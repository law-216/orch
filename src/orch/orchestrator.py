"""Manager <-> Worker orchestration foundation: ONE controlled cycle.

    user gives one high-level goal
        -> manager decides the next bounded worker task (or that the goal
           is already complete, or that a human must clarify something,
           or that it cannot proceed)
        -> Orch derives a structured WorkerTask from that decision
        -> Claude (the worker) proposes a ProjectPlan for that task, via
           Orch's EXISTING task-planning pipeline
        -> Orch validates/persists/executes that plan through the EXISTING
           executor -- permissions, ChangeSet validation, execution lock,
           approval gates, rollback, all unchanged
        -> Orch packages the REAL, OBSERVED execution result
        -> manager evaluates that result and returns a second decision
        -> Orch persists everything and STOPS

`run_orchestration_cycle` is the ONLY entry point. It runs EXACTLY one
cycle and returns -- see "NO AUTOMATIC ITERATION #2" below. This module
knows nothing about OpenAI/ChatGPT or Claude specifically: it only depends
on `orch.providers.manager_base.ManagerProvider` and the EXISTING,
provider-agnostic `orch.providers.base.ProjectAnalyzer` planning/change-
generation machinery `orch.project_planning`/`orch.executor` already use
for `orch plan`/`orch start`.

===========================================================================
SEPARATE ROLES
===========================================================================

MANAGER (`orch.providers.manager_base.ManagerProvider`): interprets the
goal, decides the next bounded task, evaluates a completed result, decides
whether the goal is complete, whether another task is needed, or whether a
human must clarify something. The manager NEVER mutates a project file,
runs a command, grants a permission, approves a `HUMAN_APPROVAL_REQUIRED`
action, bypasses Orch safety, or controls billing policy -- there is no
method on `ManagerProvider` that could do any of those things, and
`orch.manager_decision.ManagerDecision`'s closed schema has no field for
one either.

WORKER (Claude, via the EXISTING `orch.providers.base.ProjectAnalyzer.plan`/
`generate_change_set` machinery): technical implementation reasoning,
proposing structured work through EXISTING contracts (`ProjectPlan`,
`ChangeSet`) -- never a new, parallel mutation format.

ORCH remains the sole authority for project state, permissions, execution,
commands, approval, rollback, recovery, and billing restrictions -- see
"WORKER REUSES EXISTING PLANNING/EXECUTION" and "EXECUTION INTEGRATION"
below.

===========================================================================
MANAGER DECISION IS ADVISORY
===========================================================================

A `ManagerDecision` is NOT an `orch.plan_model.ProjectPlan` and is NEVER
executable authority. `DELEGATE_TASK` only ever becomes a
`orch.worker_task.WorkerTask` (see `orch.worker_task.build_worker_task_from_decision`
-- a narrow, whitelisted field copy, never the manager's raw JSON response
concatenated into a prompt). There is no code path anywhere in this module
that takes anything a manager said and passes it directly to a subprocess,
a file write, or a permission decision.

===========================================================================
WORKER REUSES EXISTING PLANNING/EXECUTION -- NO SECOND EXECUTOR
===========================================================================

The worker step is a REUSE, not a reimplementation, of
`orch.project_planning`'s existing `prepare_planning_session` /
`run_planning_with_fallback` / `finalize_plan` pipeline -- the SAME
functions `orch plan` already calls. The TRUE original human goal is
passed to `goal` UNCHANGED; the manager's task decomposition is passed
SEPARATELY as `advisory_decomposition` (see
`orch.worker_task.compose_advisory_decomposition_text` and that module's
"HUMAN GOAL MUST REMAIN AUTHORITATIVE") -- never blended into `goal`
itself. A successful worker result is a `ProjectPlan`,
persisted exactly like `orch plan` persists one
(`orch.state.build_persisted_plan`/`orch.state.save_plan`), then executed
through the EXISTING `orch.executor.start_run` -- the SAME function `orch
start` calls. Every existing safety layer therefore applies unchanged and
automatically: permission classification, path validation, `ChangeSet`
validation, the durable journal, the execution lock, approval gates,
rollback, and crash recovery. This module adds ZERO new mutation/execution
code of its own.

===========================================================================
EXECUTION INTEGRATION -- REQUIRED INVARIANT
===========================================================================

The manager/worker layer can NEVER bypass the permission engine, path
validation, ChangeSet validation, the durable journal, the execution lock,
approval gates, rollback, or recovery -- because it never touches any of
those directly. It only ever calls `orch.project_planning`'s existing
functions and `orch.executor.start_run`, exactly as `orch plan`/`orch
start` already do.

===========================================================================
APPROVAL INTERACTION
===========================================================================

If the delegated work reaches `RunStatus.WAITING_FOR_APPROVAL`, this
module STOPS immediately -- `session.status` becomes `WAITING_FOR_APPROVAL`,
carrying `pending_run_id`/`pending_approval_id` -- and never calls the
manager for evaluation. Nothing here approves anything automatically. A
human resolves it via the EXISTING `orch approve`/`orch reject`/`orch
resume` commands; a future orchestration-resume capability can continue
from here, but does not exist yet (see "NO AUTOMATIC ITERATION #2").

===========================================================================
NO AUTOMATIC ITERATION #2
===========================================================================

This module NEVER calls the manager a third time, NEVER re-delegates a
second worker task, and NEVER loops. `OrchestrationSession.max_iterations`/
`current_iteration` exist so a FUTURE bounded-loop milestone has somewhere
to enforce a limit -- this milestone deliberately proves the transport and
contracts for ONE cycle first, exactly as instructed.

===========================================================================
ORCH'S OBSERVED STATE IS AUTHORITATIVE
===========================================================================

The final `session.status` is derived from Orch's OWN observation of what
actually happened (the run's real `RunStatus`, whether rollback actually
completed), never from what the manager merely claims. See
`_final_status_after_evaluation` for the exact, ordered rule. A manager
saying `GOAL_COMPLETE` is always recorded faithfully as data in
`manager_decisions`, but never by itself turns `status` into a value that
would misrepresent an unresolved failure, incomplete rollback, or pending
approval as done.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.command_execution import DEFAULT_COMMAND_TIMEOUT_SECONDS
from orch.config import OrchConfig, load_config
from orch.executor import DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS, StartOutcome, start_run
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import (
    DEFAULT_MAX_ITERATIONS,
    ExecutionSummary,
    OrchestrationEventType,
    OrchestrationSession,
    OrchestrationStatus,
    ProviderUsageRecord,
    new_event,
    new_orchestration_session,
)
from orch.orchestration_state import save_orchestration
from orch.permissions import PermissionEngine
from orch.project_init import build_provider_chain
from orch.project_loader import load_initialized_project
from orch.project_planning import PlanningSession, finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_snapshot import build_project_snapshot
from orch.providers.base import ProjectAnalyzer, ProviderStatus
from orch.providers.manager_base import ManagerEvaluationRequest, ManagerGoalRequest, ManagerProvider, ManagerResponse
from orch.run_model import RunStatus
from orch.run_summary import FileChangeOutcome, summarize_file_changes
from orch.state import PlanStateWriteError, save_plan
from orch.worker_result import WorkerResult, worker_result_from_plan_response
from orch.worker_task import WorkerTask, build_worker_task_from_decision, compose_advisory_decomposition_text

DEFAULT_MANAGER_TIMEOUT_SECONDS = 120.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_manager() -> ManagerProvider:
    """Orch's default manager provider -- OpenAI/ChatGPT via the Codex CLI
    transport (see `orch.providers.openai_manager`). A local import avoids
    an unconditional dependency on the Codex-CLI-backed adapter for every
    caller of this module (mirrors `orch.project_init.build_provider_chain`'s
    lazy provider construction).
    """
    from orch.providers.openai_manager import OpenAIManagerProvider

    return OpenAIManagerProvider()


@dataclass
class _Ctx:
    """Mutable, in-process bookkeeping for one `run_orchestration_cycle`
    call -- mirrors `orch.executor._RunExecutionContext`'s role. `session`
    is reassigned after every durable state change; `save()` is the only
    place this module ever writes `.orch/state/orchestrations/*.json`.
    """

    orch_dir: Path
    session: OrchestrationSession

    def save(self) -> None:
        save_orchestration(self.orch_dir, self.session)

    def add_event(self, event_type: OrchestrationEventType, summary: str, **detail: str) -> None:
        self.session = dataclasses.replace(self.session, events=self.session.events + (new_event(event_type, summary, **detail),))


def _record_usage(ctx: _Ctx, *, provider: str, role: str, invocation_type: str, outcome: ProviderStatus) -> None:
    record = ProviderUsageRecord(
        provider=provider, role=role, invocation_type=invocation_type, at=_utc_now_iso(), outcome=outcome.value
    )
    ctx.session = dataclasses.replace(ctx.session, provider_usage=ctx.session.provider_usage + (record,))


def _replace(session: OrchestrationSession, **changes: object) -> OrchestrationSession:
    return dataclasses.replace(session, **changes)


def _touch(ctx: _Ctx, **changes: object) -> None:
    ctx.session = dataclasses.replace(ctx.session, updated_at=_utc_now_iso(), **changes)


def _finish(ctx: _Ctx, *, status: OrchestrationStatus, error_message: str = "", **changes: object) -> OrchestrationSession:
    _touch(ctx, status=status, error_message=error_message, **changes)
    ctx.add_event(OrchestrationEventType.ORCHESTRATION_STOPPED, f"Orchestration stopped: {status.value}.")
    ctx.save()
    return ctx.session


def run_orchestration_cycle(
    project_root: Path | str,
    goal: str,
    *,
    manager: ManagerProvider | None = None,
    worker_plan_analyzers: list[ProjectAnalyzer] | None = None,
    worker_change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    manager_timeout_seconds: float = DEFAULT_MANAGER_TIMEOUT_SECONDS,
    planning_timeout_seconds: float = 120.0,
    command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    change_generation_timeout_seconds: float = DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS,
) -> OrchestrationSession:
    """Run ONE controlled manager -> worker -> execution -> manager cycle.

    Raises exactly what `orch.project_loader.load_initialized_project`
    raises for an uninitialized project -- a caller-visible setup error,
    not a cycle outcome. Every other condition (manager/worker provider
    failure, invalid schema, execution failure/refusal, an approval pause,
    a human-input request) is reported as data via the returned
    `OrchestrationSession.status` -- never raised.

    `manager` defaults to `orch.providers.openai_manager.OpenAIManagerProvider()`.
    `worker_plan_analyzers`/`worker_change_generators`, when given, replace
    the config-driven Claude/Codex provider chain(s) for the worker's
    planning/change-generation calls respectively -- this is how tests
    inject scripted providers without ever invoking a real one (mirrors
    `orch.executor.start_run`'s identical `change_generators` parameter).
    """
    loaded = load_initialized_project(project_root)
    resolved_config = config if config is not None else load_config()
    resolved_manager = manager if manager is not None else _default_manager()
    resolved_engine = engine if engine is not None else PermissionEngine(loaded.root)

    session = new_orchestration_session(
        project_name=loaded.profile.project_name,
        project_root=str(loaded.root),
        original_goal=goal,
        max_iterations=max_iterations,
    )
    ctx = _Ctx(orch_dir=loaded.orch_dir, session=session)
    ctx.add_event(OrchestrationEventType.MANAGER_REQUESTED, "Asking the manager to interpret the goal.")
    ctx.save()

    # -----------------------------------------------------------------
    # 1. FIRST manager decision: interpret the high-level goal.
    # -----------------------------------------------------------------
    snapshot = build_project_snapshot(loaded.root)
    goal_response = resolved_manager.analyze_goal(
        ManagerGoalRequest(goal=goal, project=loaded.profile, snapshot=snapshot, timeout_seconds=manager_timeout_seconds)
    )
    _record_usage(ctx, provider=goal_response.provider_name or resolved_manager.name, role="manager", invocation_type="analyze_goal", outcome=goal_response.status)

    if not goal_response.is_success or goal_response.decision is None:
        return _fail_on_manager_response(ctx, goal_response, stage="interpret the goal")

    first_decision = goal_response.decision
    ctx.session = _replace(ctx.session, manager_decisions=ctx.session.manager_decisions + (first_decision,), current_iteration=1)
    ctx.add_event(
        OrchestrationEventType.MANAGER_DECISION_RECEIVED,
        f"Manager decided: {first_decision.decision_type.value}.",
        decision_type=first_decision.decision_type.value,
    )
    ctx.save()

    if first_decision.decision_type == ManagerDecisionType.GOAL_COMPLETE:
        return _finish(ctx, status=OrchestrationStatus.GOAL_ALREADY_COMPLETE)
    if first_decision.decision_type == ManagerDecisionType.NEEDS_HUMAN_INPUT:
        return _finish(ctx, status=OrchestrationStatus.AWAITING_HUMAN_INPUT, human_questions=first_decision.questions)
    if first_decision.decision_type == ManagerDecisionType.CANNOT_PROCEED:
        return _finish(ctx, status=OrchestrationStatus.CANNOT_PROCEED, error_message=first_decision.reason)

    # -----------------------------------------------------------------
    # 2. DELEGATE_TASK -> Orch derives a WorkerTask (never raw manager prose).
    # -----------------------------------------------------------------
    task = build_worker_task_from_decision(
        first_decision, orchestration_id=ctx.session.orchestration_id, project_name=loaded.profile.project_name, project_root=str(loaded.root)
    )
    ctx.session = _replace(ctx.session, worker_tasks=ctx.session.worker_tasks + (task,))
    ctx.add_event(OrchestrationEventType.WORKER_TASK_CREATED, f"Worker task created: {task.objective}", task_id=task.task_id)
    ctx.save()

    # -----------------------------------------------------------------
    # 3. Worker: reuse the EXISTING planning pipeline (see module docstring
    #    "WORKER REUSES EXISTING PLANNING/EXECUTION"). The TRUE original
    #    human goal is passed to `goal` UNCHANGED -- the manager's
    #    decomposition goes through the SEPARATE, explicitly-lower-trust
    #    `advisory_decomposition` channel, never blended into `goal` (see
    #    `orch.worker_task`'s "HUMAN GOAL MUST REMAIN AUTHORITATIVE").
    # -----------------------------------------------------------------
    advisory_text = compose_advisory_decomposition_text(task)
    planning_session: PlanningSession = prepare_planning_session(loaded.root, goal, advisory_decomposition=advisory_text)

    ctx.add_event(OrchestrationEventType.WORKER_REQUESTED, "Asking the worker to propose an implementation.", task_id=task.task_id)
    ctx.save()

    resolved_worker_analyzers = worker_plan_analyzers if worker_plan_analyzers is not None else build_provider_chain(resolved_config)
    routed = run_planning_with_fallback(
        planning_session, analyzers=resolved_worker_analyzers, config=resolved_config, timeout_seconds=planning_timeout_seconds
    )
    worker_provider_name = routed.provider_name or (resolved_worker_analyzers[0].name if resolved_worker_analyzers else "")
    _record_usage(ctx, provider=worker_provider_name, role="worker", invocation_type="plan", outcome=routed.status)

    if not routed.success or routed.plan is None:
        worker_result = worker_result_from_plan_response(task.task_id, routed, plan_id=None)
        ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
        ctx.add_event(OrchestrationEventType.WORKER_RESULT_RECEIVED, "Worker could not produce a plan.", kind=worker_result.kind.value)
        return _finish(ctx, status=OrchestrationStatus.WORKER_PROVIDER_FAILED, error_message=worker_result.message)

    decisions, persisted_plan = finalize_plan(planning_session, routed)
    try:
        save_plan(loaded.orch_dir, persisted_plan)
    except PlanStateWriteError as exc:
        worker_result = WorkerResult(
            task_id=task.task_id, kind=worker_result_from_plan_response(task.task_id, routed, plan_id=None).kind,
            provider_name=routed.provider_name or "", message=f"Worker plan could not be saved: {exc}",
        )
        ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
        return _finish(ctx, status=OrchestrationStatus.WORKER_PROVIDER_FAILED, error_message=worker_result.message)

    ctx.session = _replace(ctx.session, plan_ids=ctx.session.plan_ids + (persisted_plan.plan_id,))
    ctx.add_event(OrchestrationEventType.PLAN_PERSISTED, "Worker's plan saved.", plan_id=persisted_plan.plan_id)

    worker_result = worker_result_from_plan_response(task.task_id, routed, plan_id=persisted_plan.plan_id)
    ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
    ctx.add_event(OrchestrationEventType.WORKER_RESULT_RECEIVED, "Worker proposed a plan.", plan_id=persisted_plan.plan_id)
    ctx.save()

    # -----------------------------------------------------------------
    # 4. Execute through the EXISTING executor -- see module docstring
    #    "EXECUTION INTEGRATION".
    # -----------------------------------------------------------------
    ctx.add_event(OrchestrationEventType.RUN_STARTED, "Starting execution of the worker's plan.", plan_id=persisted_plan.plan_id)
    ctx.save()

    start_outcome: StartOutcome = start_run(
        loaded.root, persisted_plan.plan_id, change_generators=worker_change_generators, config=resolved_config,
        engine=resolved_engine, command_timeout_seconds=command_timeout_seconds, change_generation_timeout_seconds=change_generation_timeout_seconds,
    )

    if not start_outcome.started:
        refusal_reasons = tuple(r.message for r in start_outcome.eligibility.refusals)
        summary = ExecutionSummary(run_id=None, status="refused", refusal_reasons=refusal_reasons)
        ctx.add_event(OrchestrationEventType.RUN_REFUSED, "Orch refused to start the worker's plan.", reasons="; ".join(refusal_reasons))
        ctx.save()
        return _evaluate_and_finish(ctx, resolved_manager, task, worker_result, summary, loaded.profile, manager_timeout_seconds, goal)

    run = start_outcome.run
    assert run is not None
    ctx.session = _replace(ctx.session, run_ids=ctx.session.run_ids + (run.run_id,))

    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        current_id = run.current_step_id
        step_state = next((s for s in run.steps if s.step_id == current_id), None) if current_id is not None else None
        approval_id = step_state.approval_id if step_state is not None else None
        ctx.add_event(OrchestrationEventType.RUN_WAITING_FOR_APPROVAL, "Execution paused for human approval.", run_id=run.run_id, approval_id=approval_id or "")
        return _finish(
            ctx, status=OrchestrationStatus.WAITING_FOR_APPROVAL, pending_run_id=run.run_id, pending_approval_id=approval_id
        )

    summary = _build_execution_summary(run)
    event_type = OrchestrationEventType.RUN_SUCCEEDED if run.status == RunStatus.SUCCEEDED else OrchestrationEventType.RUN_FAILED
    ctx.add_event(event_type, f"Run finished: {run.status.value}.", run_id=run.run_id)
    ctx.save()

    return _evaluate_and_finish(ctx, resolved_manager, task, worker_result, summary, loaded.profile, manager_timeout_seconds, goal)


def _build_execution_summary(run) -> ExecutionSummary:
    file_summary = summarize_file_changes(run)
    command_outcomes = []
    for step in run.steps:
        result = step.command_result
        if result is None:
            continue
        verdict = "passed" if (not result.timed_out and result.return_code == 0) else "failed"
        command_outcomes.append(f"{' '.join(result.argv)} -- {verdict}")

    rollback_status = ""
    unresolved: list[str] = []
    if file_summary.outcome == FileChangeOutcome.RESTORATION_INCOMPLETE:
        rollback_status = "incomplete"
        unresolved.append("File rollback did not fully complete; manual review required.")
    elif file_summary.outcome == FileChangeOutcome.RESTORED:
        rollback_status = "completed"
    elif file_summary.outcome == FileChangeOutcome.RETAINED:
        rollback_status = "not_applicable"
    else:
        rollback_status = "no_changes"

    if run.error_message:
        unresolved.append(run.error_message)

    approvals = tuple(a.approval_id for a in run.approval_requests)

    return ExecutionSummary(
        run_id=run.run_id,
        status=run.status.value,
        changed_paths=file_summary.changed_paths,
        command_outcomes=tuple(command_outcomes),
        rollback_status=rollback_status,
        approvals_encountered=approvals,
        unresolved_issues=tuple(unresolved),
    )


def _fail_on_manager_response(ctx: _Ctx, response: ManagerResponse, *, stage: str) -> OrchestrationSession:
    status = (
        OrchestrationStatus.MANAGER_DECISION_INVALID
        if response.status == ProviderStatus.INVALID_RESPONSE
        else OrchestrationStatus.MANAGER_PROVIDER_FAILED
    )
    event_type = (
        OrchestrationEventType.MANAGER_DECISION_INVALID
        if status == OrchestrationStatus.MANAGER_DECISION_INVALID
        else OrchestrationEventType.MANAGER_PROVIDER_FAILED
    )
    ctx.add_event(event_type, f"Manager could not {stage}: {response.status.value}.", status=response.status.value)
    return _finish(ctx, status=status, error_message=response.message or f"Manager failed to {stage}.")


def _evaluate_and_finish(
    ctx: _Ctx,
    manager: ManagerProvider,
    task: WorkerTask,
    worker_result: WorkerResult,
    summary: ExecutionSummary,
    project,
    manager_timeout_seconds: float,
    original_goal: str,
) -> OrchestrationSession:
    """Manager post-result evaluation -- see module docstring "MANAGER
    RESULT EVALUATION" -- then compute the session's FINAL status from
    Orch's own observed execution outcome (see "ORCH'S OBSERVED STATE IS
    AUTHORITATIVE"), regardless of what the manager's second decision says.
    """
    ctx.add_event(OrchestrationEventType.MANAGER_EVALUATION_REQUESTED, "Asking the manager to evaluate the result.")
    ctx.save()

    eval_response = manager.evaluate_result(
        ManagerEvaluationRequest(
            original_goal=original_goal, delegated_task=task, worker_result=worker_result, execution_summary=summary,
            project=project, timeout_seconds=manager_timeout_seconds,
        )
    )
    _record_usage(ctx, provider=eval_response.provider_name or manager.name, role="manager", invocation_type="evaluate_result", outcome=eval_response.status)

    execution_ok = summary.status == RunStatus.SUCCEEDED.value and summary.rollback_status != "incomplete"

    if not eval_response.is_success or eval_response.decision is None:
        # Worker/execution evidence remains fully persisted above -- only
        # the FINAL status/error reflects the evaluation call's own failure.
        return _fail_on_manager_response(ctx, eval_response, stage="evaluate the result")

    eval_decision: ManagerDecision = eval_response.decision
    ctx.session = _replace(ctx.session, manager_decisions=ctx.session.manager_decisions + (eval_decision,))
    ctx.add_event(
        OrchestrationEventType.MANAGER_EVALUATION_RECEIVED, f"Manager evaluation: {eval_decision.decision_type.value}.",
        decision_type=eval_decision.decision_type.value,
    )

    if summary.rollback_status == "incomplete":
        return _finish(ctx, status=OrchestrationStatus.ROLLBACK_INCOMPLETE, error_message="File rollback did not fully complete.")
    if eval_decision.decision_type == ManagerDecisionType.NEEDS_HUMAN_INPUT:
        return _finish(ctx, status=OrchestrationStatus.AWAITING_HUMAN_INPUT, human_questions=eval_decision.questions)
    if eval_decision.decision_type == ManagerDecisionType.CANNOT_PROCEED:
        return _finish(ctx, status=OrchestrationStatus.CANNOT_PROCEED, error_message=eval_decision.reason)
    if not execution_ok:
        return _finish(ctx, status=OrchestrationStatus.EXECUTION_FAILED, error_message="; ".join(summary.unresolved_issues) or "; ".join(summary.refusal_reasons))

    # Execution genuinely succeeded, and the manager's evaluation itself
    # succeeded -- the cycle is complete. Whether the manager's own verdict
    # was GOAL_COMPLETE or DELEGATE_TASK(next) is data in
    # `manager_decisions[-1]`, deliberately never automatically acted on
    # here -- see module docstring "NO AUTOMATIC ITERATION #2".
    return _finish(ctx, status=OrchestrationStatus.CYCLE_COMPLETE)

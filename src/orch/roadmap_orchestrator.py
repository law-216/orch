"""Stage-driven roadmap orchestration driver.

    CURRENT STAGE
        -> stage manager (OpenAI/ChatGPT) decides the next bounded step
           for THAT STAGE ONLY (never any other stage -- see
           `orch.stage_decision` module docstring)
        -> Claude (worker) proposes a plan, via the EXISTING
           `orch.orchestrator` manager/worker/execution loop, UNCHANGED
        -> Orch executes/tests/records results, UNCHANGED
        -> the stage manager evaluates the real, observed result
        -> STAGE_COMPLETE -> Orch itself advances to the NEXT
           human-defined stage (never the manager)
        -> repeat automatically until the LAST stage is STAGE_COMPLETE
        -> Orch itself declares PROJECT_COMPLETE

SHARED EXECUTION MACHINERY, NOT A SECOND ENGINE: every stage attempt is
driven by the EXISTING, unmodified `orch.orchestrator.run_orchestration_cycle`/
`resume_orchestration_cycle` -- this module never touches a project file,
calls a provider directly, or duplicates any of `_drive`'s crash-safety/
duplicate-task/provider-wait/approval-pause machinery. It is a thin driver
ABOVE that machinery: for the current stage, call one of those two
functions and interpret ONLY the returned `OrchestrationSession.status`
(see `_advance_stage`'s state-transition table). The manager itself is
structurally unable to skip, reorder, or mark any stage but the current
one complete -- see `orch.stage_decision` module docstring; this module
never gives it the means to.

PROJECT-OPERATION CLAIM OWNERSHIP: `.orch/state/locks/recovery.json` is a
single, non-reentrant, per-project claim also used by `orch approve/
resume/reject/recover` and by `orch.orchestrator.run_orchestration_cycle`/
`resume_orchestration_cycle` themselves (held for each call's ENTIRE
drive). A roadmap run spans MANY such calls (one or more per stage), so
`_drive_roadmap` acquires this SAME claim ONCE, for its entire multi-stage
loop, and passes ownership DOWN into every `run_orchestration_cycle`/
`resume_orchestration_cycle` call via their internal-only `_claim=`
parameter -- which skips those functions' own claim acquisition entirely
and reuses the one already held. This is what prevents the roadmap driver
from self-deadlocking (acquiring the claim, then immediately being
refused by its own inner call trying to acquire it again) while still
correctly serializing a roadmap run against any manual `orch approve/
resume/reject/recover` or another `orch orchestrate`/`orch roadmap start/
resume` for the same project. The claim is released the instant the
top-level `start_roadmap_run`/`resume_roadmap_run` call returns control
(paused, blocked, or complete) -- exactly mirroring the existing
single-session lifetime rule, just at roadmap granularity.

MULTIPLE BOUNDED ATTEMPTS PER STAGE: `max_stage_iterations` bounds ONE
`OrchestrationSession` attempt, not the stage itself. When an attempt
reaches `ITERATION_LIMIT_REACHED`, the STAGE is marked
`INCOMPLETE_ITERATION_LIMIT` (never `BLOCKED`/`FAILED`) and, if the
roadmap's overall `max_total_iterations` budget remains, a NEW bounded
attempt starts on the SAME stage immediately -- no human command needed.
See `orch.roadmap_state.StageAttempt`/`StageRunRecord` for the permanent,
append-only attempt history this relies on.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.config import OrchConfig
from orch.convergence import should_force_convergence_evaluation
from orch.decision_kind import DecisionKind
from orch.errors import RoadmapClaimHeldError, RoadmapFingerprintMismatchError, RunNotFoundError, RunStateCorruptionError
from orch.executor import _ClaimFailureKind, _claim_project_operation_or_refuse
from orch.executor_capabilities import executor_capability_values
from orch.orchestration_evidence import OrchestrationEvidence, build_orchestration_evidence
from orch.orchestration_session import OrchestrationSession, OrchestrationStatus
from orch.orchestration_state import load_orchestration
from orch.question_classification import QuestionClassification
from orch.run_loader import load_run
from orch.stage_decision import StageManagerDecisionType
from orch.stage_evidence import build_stage_evidence_summary, evaluate_acceptance_criteria
from orch.verification_requirement import command_satisfies_requirement
from orch.orchestrator import (
    DEFAULT_MANAGER_TIMEOUT_SECONDS,
    StageDriveContext,
    resume_orchestration_cycle,
    run_orchestration_cycle,
)
from orch.orchestrator import submit_human_answers as _submit_orchestration_human_answers
from orch.permissions import PermissionEngine
from orch.process_liveness import check_process_liveness
from orch.project_loader import LoadedProject, load_initialized_project
from orch.providers.base import ProjectAnalyzer
from orch.providers.manager_base import ManagerProvider
from orch.recovery_claim import RecoveryClaim, RecoveryClaimOwnershipError, release_recovery_claim
from orch.roadmap_evidence import build_roadmap_evidence_matrix
from orch.roadmap_loader import load_roadmap_definition, roadmap_yaml_path
from orch.roadmap_model import RoadmapDefinition, roadmap_fingerprint
from orch.roadmap_state import (
    DEFAULT_MAX_STAGE_ITERATIONS,
    DEFAULT_MAX_TOTAL_ITERATIONS,
    MAX_TOTAL_ITERATIONS_HARD_CAP,
    RoadmapRunState,
    RoadmapStatus,
    StageAttempt,
    StageRunRecord,
    StageStatus,
    classify_stage_failure_blocker,
    list_roadmap_runs,
    load_roadmap_run,
    new_roadmap_event,
    new_roadmap_run_id,
    new_roadmap_run_state,
    save_roadmap_run,
)
from orch.runtime_env import reference_python_executable

_MAX_COMPLETION_SUMMARY_CHARS = 2000
_MAX_OUTCOME_NOTE_CHARS = 2000

# Session statuses that mean "this stage's CURRENT decision schema
# concluded the CURRENT stage" -- see `orch.orchestration_session`'s
# `STAGE_ALREADY_COMPLETE`/`STAGE_CYCLE_COMPLETE` docstring.
_STAGE_COMPLETE_STATUSES = frozenset({OrchestrationStatus.STAGE_ALREADY_COMPLETE, OrchestrationStatus.STAGE_CYCLE_COMPLETE})
_PAUSE_STATUS_TO_STAGE_STATUS: dict[OrchestrationStatus, StageStatus] = {
    OrchestrationStatus.AWAITING_HUMAN_INPUT: StageStatus.WAITING_FOR_HUMAN,
    OrchestrationStatus.WAITING_FOR_APPROVAL: StageStatus.WAITING_FOR_APPROVAL,
    OrchestrationStatus.WAITING_FOR_PROVIDER: StageStatus.WAITING_FOR_PROVIDER,
}
_PAUSE_STATUS_TO_ROADMAP_STATUS: dict[OrchestrationStatus, RoadmapStatus] = {
    OrchestrationStatus.AWAITING_HUMAN_INPUT: RoadmapStatus.AWAITING_HUMAN_INPUT,
    OrchestrationStatus.WAITING_FOR_APPROVAL: RoadmapStatus.WAITING_FOR_APPROVAL,
    OrchestrationStatus.WAITING_FOR_PROVIDER: RoadmapStatus.WAITING_FOR_PROVIDER,
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _truncate(text: str, *, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + " …(truncated)"


# ---------------------------------------------------------------------------
# Stage context / summary composition.
# ---------------------------------------------------------------------------


def _build_stage_drive_context(roadmap: RoadmapDefinition, state: RoadmapRunState, stage_index: int) -> StageDriveContext:
    stage_run = state.stages[stage_index]
    # Enrich each prior stage's free-text completion summary with its
    # structured evidence digest (acceptance-criteria verification counts,
    # files changed, tests run) -- see `orch.roadmap_evidence`'s module
    # docstring. Kept as `tuple[str, ...]` (no signature/type ripple
    # through `StageDriveContext`/`StageManagerGoalRequest`/
    # `orch.providers.roadmap_prompt`'s existing `prior_stage_summaries`
    # rendering) -- this is what lets a Final-Verification-style stage
    # start from "here is what already happened" instead of rediscovering
    # the whole project from scratch on every iteration.
    matrix = build_roadmap_evidence_matrix(state)
    digest_by_stage_id = {e.stage_id: e.render_line() for e in matrix.entries}
    prior_summaries = tuple(
        f"{s.completion_summary} | {digest_by_stage_id[s.stage_id]}" if s.stage_id in digest_by_stage_id else s.completion_summary
        for s in state.stages[:stage_index]
        if s.completion_summary
    )
    prior_notes = tuple(a.outcome_note for a in stage_run.attempts if a.outcome_note)
    return StageDriveContext(
        roadmap=roadmap,
        current_stage_id=stage_run.stage_id,
        stage_index=stage_index,
        roadmap_run_id=state.roadmap_run_id,
        capability_manifest=executor_capability_values(),
        prior_stage_summaries=prior_summaries,
        prior_attempt_notes=prior_notes,
    )


def _final_decision_summary(session: OrchestrationSession) -> str:
    if not session.manager_decisions:
        return ""
    return _truncate(session.manager_decisions[-1].summary, max_chars=_MAX_COMPLETION_SUMMARY_CHARS)


def _outcome_note(session: OrchestrationSession, status: OrchestrationStatus) -> str:
    last_decision = session.manager_decisions[-1] if session.manager_decisions else None
    objective = getattr(last_decision, "objective", "") if last_decision is not None else ""
    parts = [f"Attempt ended: {status.value}."]
    if objective:
        parts.append(f"Last delegated objective: {objective}")
    if session.error_message:
        parts.append(f"Detail: {session.error_message}")
    parts.append(f"Iterations used: {session.current_iteration}.")
    return _truncate(" ".join(parts), max_chars=_MAX_OUTCOME_NOTE_CHARS)


# ---------------------------------------------------------------------------
# Immutable state-update helpers.
# ---------------------------------------------------------------------------


def _replace_stage(state: RoadmapRunState, stage_index: int, **changes: object) -> RoadmapRunState:
    new_stages = tuple(
        dataclasses.replace(s, **changes) if i == stage_index else s for i, s in enumerate(state.stages)
    )
    return dataclasses.replace(state, stages=new_stages, updated_at=_utc_now_iso())


def _replace_active_attempt(state: RoadmapRunState, stage_index: int, **changes: object) -> RoadmapRunState:
    stage = state.stages[stage_index]
    if not stage.attempts:
        raise RoadmapFingerprintMismatchError(  # pragma: no cover -- defensive; never reached in practice
            f"Stage '{stage.stage_id}' has no attempts to update."
        )
    new_attempts = stage.attempts[:-1] + (dataclasses.replace(stage.attempts[-1], **changes),)
    return _replace_stage(state, stage_index, attempts=new_attempts)


def _start_new_attempt(state: RoadmapRunState, stage_index: int, orchestration_id: str) -> RoadmapRunState:
    stage = state.stages[stage_index]
    attempt = StageAttempt(orchestration_id=orchestration_id, attempt_number=len(stage.attempts) + 1, started_at=_utc_now_iso())
    return _replace_stage(state, stage_index, attempts=stage.attempts + (attempt,))


def _sync_total_iterations(state: RoadmapRunState) -> RoadmapRunState:
    return dataclasses.replace(state, total_iterations_used=state.computed_total_iterations_used, updated_at=_utc_now_iso())


def _add_event(state: RoadmapRunState, summary: str, **detail: str) -> RoadmapRunState:
    return dataclasses.replace(state, events=state.events + (new_roadmap_event(summary, **detail),), updated_at=_utc_now_iso())


# ---------------------------------------------------------------------------
# Options bundle -- avoids threading a dozen kwargs through every helper.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _DriveOptions:
    manager: ManagerProvider | None
    worker_plan_analyzers: list[ProjectAnalyzer] | None
    worker_change_generators: list | None
    config: OrchConfig | None
    engine: PermissionEngine | None
    manager_timeout_seconds: float
    planning_timeout_seconds: float
    command_timeout_seconds: float
    change_generation_timeout_seconds: float
    human_auto_reload_confirmed_off: bool
    process_liveness_checker: object


def _run_stage_attempt(
    loaded: LoadedProject, roadmap: RoadmapDefinition, state: RoadmapRunState, stage_index: int,
    *, claim: RecoveryClaim, options: _DriveOptions,
) -> OrchestrationSession:
    """Start (or resume) the CURRENT stage's OPEN attempt exactly once,
    using the ALREADY-HELD project-operation claim -- see module
    docstring "PROJECT-OPERATION CLAIM OWNERSHIP".
    """
    stage_context = _build_stage_drive_context(roadmap, state, stage_index)
    stage = state.stages[stage_index]
    active = stage.active_attempt

    common_kwargs = dict(
        manager=options.manager, worker_plan_analyzers=options.worker_plan_analyzers,
        worker_change_generators=options.worker_change_generators, config=options.config, engine=options.engine,
        manager_timeout_seconds=options.manager_timeout_seconds, planning_timeout_seconds=options.planning_timeout_seconds,
        command_timeout_seconds=options.command_timeout_seconds,
        change_generation_timeout_seconds=options.change_generation_timeout_seconds,
        human_auto_reload_confirmed_off=options.human_auto_reload_confirmed_off,
        process_liveness_checker=options.process_liveness_checker,
        stage_context=stage_context, _claim=claim,
    )

    if active is None:
        return run_orchestration_cycle(loaded.root, roadmap.goal, max_iterations=state.max_stage_iterations, **common_kwargs)

    fresh = load_orchestration(loaded.orch_dir, active.orchestration_id)
    if not fresh.status.is_resumable:
        # Reached ONLY if a prior driver call crashed after the inner
        # session concluded but before this driver processed it -- treat
        # it exactly as if the inner call had just returned this session
        # (idempotent, no new provider call; see `orch.orchestrator`'s
        # "ITERATION STATE MODEL" for the identical philosophy one level
        # down).
        return fresh
    outcome = resume_orchestration_cycle(loaded.root, active.orchestration_id, **common_kwargs)
    assert outcome.session is not None
    return outcome.session


def _load_runs_for_session(orch_dir, session: OrchestrationSession) -> dict[str, object]:
    """Every `RunRecord` `session.iterations` references, keyed by
    `run_id` -- a run that fails to load is silently skipped (mirrors
    `orch.orchestrator._build_evidence`'s identical posture: evidence is
    advisory, never authoritative control flow, so a broken single run
    must never block a stage-completion or status-read call).
    """
    runs: dict[str, object] = {}
    for iteration in session.iterations:
        if iteration.run_id is None or iteration.run_id in runs:
            continue
        try:
            runs[iteration.run_id] = load_run(orch_dir, iteration.run_id)
        except (RunNotFoundError, RunStateCorruptionError):
            continue
    return runs


def _build_stage_evidence_summary(
    orch_dir, state: RoadmapRunState, stage_index: int, session: OrchestrationSession
) -> "object":
    """Build this stage's durable `orch.stage_evidence.StageEvidenceSummary`
    at the exact moment its CURRENT attempt ends -- regardless of whether
    that end is `COMPLETE`, `BLOCKED`/`BLOCKED_CONVERGENCE`, or `FAILED`
    (including `cannot_proceed`) -- see that module's docstring and this
    milestone's "STAGE EVIDENCE SUMMARY" / "VERIFICATION EVIDENCE". A
    stage that ends `cannot_proceed` still had Orch OBSERVE real evidence
    (file changes, command runs, test results); that evidence must remain
    inspectable regardless of what the manager decided, rather than only
    ever being attached on the one path that reached `STAGE_COMPLETE`.
    Never raises: a run that fails to load is silently skipped from the
    evidence (mirrors `orch.orchestrator._build_evidence`'s identical
    posture) rather than blocking stage advancement over an
    evidence-assembly problem.
    """
    stage = state.stages[stage_index]
    runs = _load_runs_for_session(orch_dir, session)
    evidence = build_orchestration_evidence(session, runs)

    claims: tuple = ()
    for decision in reversed(session.manager_decisions):
        if getattr(decision, "decision_type", None) == StageManagerDecisionType.STAGE_COMPLETE:
            claims = decision.acceptance_criteria_evidence
            break
    acceptance_criteria_evidence = evaluate_acceptance_criteria(claims, evidence)

    orchestration_ids = tuple(a.orchestration_id for a in stage.attempts)
    return build_stage_evidence_summary(
        stage_id=stage.stage_id, title=stage.title, completed_at=_utc_now_iso(),
        orchestration_ids=orchestration_ids, evidence=evidence,
        acceptance_criteria_evidence=acceptance_criteria_evidence,
    )


def _advance_stage(state: RoadmapRunState, stage_index: int, session: OrchestrationSession, *, orch_dir=None) -> RoadmapRunState:
    """Apply exactly one state-transition-table row -- see module
    docstring's summary table (also documented in full in the roadmap
    milestone plan). Reads ONLY `session.status`; never trusts anything a
    manager merely claimed (mirrors `orch.orchestrator`'s "ORCH'S OBSERVED
    STATE IS AUTHORITATIVE").
    """
    status = session.status
    stage = state.stages[stage_index]

    if status in _STAGE_COMPLETE_STATUSES:
        state = _replace_active_attempt(
            state, stage_index, ended_at=_utc_now_iso(), ended_status=status.value, iterations_used=session.current_iteration
        )
        summary = _final_decision_summary(session)
        completed_at = _utc_now_iso()
        state = _replace_stage(state, stage_index, status=StageStatus.COMPLETE, completion_summary=summary, completed_at=completed_at)
        if orch_dir is not None:
            evidence_summary = _build_stage_evidence_summary(orch_dir, state, stage_index, session)
            state = _replace_stage(state, stage_index, evidence_summary=evidence_summary)
        state = _add_event(state, f"Stage '{stage.stage_id}' complete.", stage_id=stage.stage_id)
        state = _sync_total_iterations(state)

        if stage_index + 1 >= len(state.stages):
            state = dataclasses.replace(state, status=RoadmapStatus.PROJECT_COMPLETE, updated_at=_utc_now_iso())
            state = _add_event(state, "Roadmap complete: every stage finished.")
            return state

        next_index = stage_index + 1
        state = dataclasses.replace(state, current_stage_index=next_index, status=RoadmapStatus.RUNNING, updated_at=_utc_now_iso())
        state = _replace_stage(state, next_index, started_at=_utc_now_iso())
        return state

    if status in _PAUSE_STATUS_TO_STAGE_STATUS:
        state = _replace_active_attempt(state, stage_index, iterations_used=session.current_iteration)
        state = _replace_stage(state, stage_index, status=_PAUSE_STATUS_TO_STAGE_STATUS[status])
        state = dataclasses.replace(state, status=_PAUSE_STATUS_TO_ROADMAP_STATUS[status], updated_at=_utc_now_iso())
        state = _sync_total_iterations(state)
        return state

    if status == OrchestrationStatus.ITERATION_LIMIT_REACHED:
        state = _replace_active_attempt(
            state, stage_index, ended_at=_utc_now_iso(), ended_status=status.value,
            outcome_note=_outcome_note(session, status), iterations_used=session.current_iteration,
        )
        state = _replace_stage(state, stage_index, status=StageStatus.INCOMPLETE_ITERATION_LIMIT)
        state = _sync_total_iterations(state)
        state = _add_event(state, f"Stage '{stage.stage_id}' attempt hit its iteration bound.", stage_id=stage.stage_id)
        if state.total_iterations_used >= state.max_total_iterations:
            state = dataclasses.replace(state, status=RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED, updated_at=_utc_now_iso())
        else:
            state = dataclasses.replace(state, status=RoadmapStatus.RUNNING, updated_at=_utc_now_iso())
        return state

    if status == OrchestrationStatus.BLOCKED_CAPABILITY:
        state = _replace_active_attempt(
            state, stage_index, ended_at=_utc_now_iso(), ended_status=status.value,
            outcome_note=_outcome_note(session, status), iterations_used=session.current_iteration,
        )
        state = _replace_stage(state, stage_index, status=StageStatus.BLOCKED)
        if orch_dir is not None:
            evidence_summary = _build_stage_evidence_summary(orch_dir, state, stage_index, session)
            state = _replace_stage(state, stage_index, evidence_summary=evidence_summary)
        state = dataclasses.replace(state, status=RoadmapStatus.STAGE_BLOCKED, error_message=session.error_message, updated_at=_utc_now_iso())
        state = _sync_total_iterations(state)
        state = _add_event(state, f"Stage '{stage.stage_id}' blocked: Orch lacks a required capability.", stage_id=stage.stage_id)
        return state

    if status == OrchestrationStatus.CONVERGENCE_BLOCKED:
        # See `orch.convergence`/`orch.orchestrator`'s "CONVERGENCE
        # ENFORCEMENT, NOT INFERENCE" -- kept distinct from
        # `BLOCKED_CAPABILITY` so a human/GUI can tell "stuck on a missing
        # capability" from "stuck repeating equivalent work with no new
        # evidence." Never auto-retried -- exactly like every other
        # genuine-problem status below.
        state = _replace_active_attempt(
            state, stage_index, ended_at=_utc_now_iso(), ended_status=status.value,
            outcome_note=_outcome_note(session, status), iterations_used=session.current_iteration,
        )
        state = _replace_stage(state, stage_index, status=StageStatus.BLOCKED_CONVERGENCE)
        if orch_dir is not None:
            evidence_summary = _build_stage_evidence_summary(orch_dir, state, stage_index, session)
            state = _replace_stage(state, stage_index, evidence_summary=evidence_summary)
        state = dataclasses.replace(
            state, status=RoadmapStatus.STAGE_BLOCKED_CONVERGENCE, error_message=session.error_message, updated_at=_utc_now_iso()
        )
        state = _sync_total_iterations(state)
        state = _add_event(
            state, f"Stage '{stage.stage_id}' blocked: no material evidence progress across repeated equivalent work.",
            stage_id=stage.stage_id,
        )
        return state

    # CANNOT_PROCEED / MANAGER_DECISION_INVALID / MANAGER_PROVIDER_FAILED /
    # WORKER_PROVIDER_FAILED / EXECUTION_FAILED / ROLLBACK_INCOMPLETE /
    # DUPLICATE_TASK_DETECTED -- a genuine problem, never auto-retried.
    state = _replace_active_attempt(
        state, stage_index, ended_at=_utc_now_iso(), ended_status=status.value,
        outcome_note=_outcome_note(session, status), iterations_used=session.current_iteration,
    )
    state = _replace_stage(state, stage_index, status=StageStatus.FAILED)
    if orch_dir is not None:
        evidence_summary = _build_stage_evidence_summary(orch_dir, state, stage_index, session)
        state = _replace_stage(state, stage_index, evidence_summary=evidence_summary)
    state = dataclasses.replace(state, status=RoadmapStatus.STAGE_FAILED, error_message=session.error_message, updated_at=_utc_now_iso())
    state = _sync_total_iterations(state)
    state = _add_event(state, f"Stage '{stage.stage_id}' failed: {status.value}.", stage_id=stage.stage_id)
    return state


def _drive_roadmap(
    loaded: LoadedProject, roadmap: RoadmapDefinition, state: RoadmapRunState,
    *, claim: RecoveryClaim, options: _DriveOptions,
) -> RoadmapRunState:
    while True:
        stage_index = state.current_stage_index
        stage = state.stages[stage_index]

        if stage.active_attempt is None:
            if stage.status != StageStatus.ACTIVE:
                state = _replace_stage(state, stage_index, status=StageStatus.ACTIVE, started_at=stage.started_at or _utc_now_iso())
            session = _run_stage_attempt(loaded, roadmap, state, stage_index, claim=claim, options=options)
            state = _start_new_attempt(state, stage_index, session.orchestration_id)
        else:
            session = _run_stage_attempt(loaded, roadmap, state, stage_index, claim=claim, options=options)

        state = _advance_stage(state, stage_index, session, orch_dir=loaded.orch_dir)
        save_roadmap_run(loaded.orch_dir, state)

        if state.status == RoadmapStatus.RUNNING:
            continue
        return state


# ---------------------------------------------------------------------------
# Public entry points.
# ---------------------------------------------------------------------------


def can_start_new_roadmap_run(project_root: Path | str, orch_dir: Path | str) -> bool:
    """Whether a dashboard/CLI should currently offer "Start Roadmap" for
    this project: `.orch/roadmap.yaml` exists AND no roadmap run exists
    for it yet.

    Deliberately stricter than "no NON-TERMINAL run exists" -- nothing in
    `start_roadmap_run` itself objects to minting a second run alongside a
    `PROJECT_COMPLETE` one (there is no run-history check, only the
    project-operation claim, which guards concurrent in-flight processes,
    not run history). But "run it again after completion" is a real UX
    decision (what happens to the old run's artifacts? does a human expect
    a fresh goal?) this milestone does not design, so a completed project
    shows neither Start nor Resume rather than offering a half-designed
    restart flow.
    """
    return roadmap_yaml_path(project_root).is_file() and len(list_roadmap_runs(orch_dir)) == 0


def start_roadmap_run(
    project_root: Path | str,
    *,
    manager: ManagerProvider | None = None,
    worker_plan_analyzers: list[ProjectAnalyzer] | None = None,
    worker_change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    max_stage_iterations: int = DEFAULT_MAX_STAGE_ITERATIONS,
    max_total_iterations: int = DEFAULT_MAX_TOTAL_ITERATIONS,
    manager_timeout_seconds: float = DEFAULT_MANAGER_TIMEOUT_SECONDS,
    planning_timeout_seconds: float = 120.0,
    command_timeout_seconds: float = 120.0,
    change_generation_timeout_seconds: float = 120.0,
    human_auto_reload_confirmed_off: bool = False,
    process_liveness_checker=check_process_liveness,
) -> RoadmapRunState:
    """Start a NEW roadmap run and drive it as far as it safely can go in
    this call -- see module docstring.

    Raises exactly what `orch.project_loader.load_initialized_project` /
    `orch.roadmap_loader.load_roadmap_definition` raise for an
    uninitialized project or a missing/invalid `.orch/roadmap.yaml` --
    caller-visible setup errors, not outcomes. ALSO raises
    `orch.errors.RoadmapClaimHeldError` if the shared project-operation
    claim is already held -- see module docstring "PROJECT-OPERATION
    CLAIM OWNERSHIP". Every other condition (a stage pausing/blocking/
    failing, the total iteration bound, project completion) is reported
    as data via the returned `RoadmapRunState.status`.
    """
    loaded = load_initialized_project(project_root)
    roadmap = load_roadmap_definition(loaded.root)
    fingerprint = roadmap_fingerprint(roadmap)

    roadmap_run_id = new_roadmap_run_id()
    claim, claim_failure = _claim_project_operation_or_refuse(loaded, roadmap_run_id, process_liveness_checker)
    if claim_failure is not None:
        _kind, message = claim_failure
        raise RoadmapClaimHeldError(message)

    try:
        state = new_roadmap_run_state(
            roadmap_run_id=roadmap_run_id, project_name=loaded.profile.project_name, project_root=str(loaded.root),
            roadmap_name=roadmap.name, roadmap_fingerprint_value=fingerprint, original_goal=roadmap.goal,
            stage_ids_and_titles=tuple((s.stage_id, s.title) for s in roadmap.stages),
            max_stage_iterations=max_stage_iterations, max_total_iterations=max_total_iterations,
        )
        save_roadmap_run(loaded.orch_dir, state)

        options = _DriveOptions(
            manager=manager, worker_plan_analyzers=worker_plan_analyzers, worker_change_generators=worker_change_generators,
            config=config, engine=engine, manager_timeout_seconds=manager_timeout_seconds,
            planning_timeout_seconds=planning_timeout_seconds, command_timeout_seconds=command_timeout_seconds,
            change_generation_timeout_seconds=change_generation_timeout_seconds,
            human_auto_reload_confirmed_off=human_auto_reload_confirmed_off, process_liveness_checker=process_liveness_checker,
        )
        return _drive_roadmap(loaded, roadmap, state, claim=claim, options=options)
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass


def resume_roadmap_run(
    project_root: Path | str,
    roadmap_run_id: str,
    *,
    manager: ManagerProvider | None = None,
    worker_plan_analyzers: list[ProjectAnalyzer] | None = None,
    worker_change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    max_total_iterations_override: int | None = None,
    manager_timeout_seconds: float = DEFAULT_MANAGER_TIMEOUT_SECONDS,
    planning_timeout_seconds: float = 120.0,
    command_timeout_seconds: float = 120.0,
    change_generation_timeout_seconds: float = 120.0,
    human_auto_reload_confirmed_off: bool = False,
    process_liveness_checker=check_process_liveness,
) -> RoadmapRunState:
    """Continue an EXISTING roadmap run from exactly its last durable
    stage/attempt -- see module docstring.

    Re-validates `.orch/roadmap.yaml` against the run's own
    `roadmap_fingerprint` FIRST, before touching the claim or driving
    anything -- raises `orch.errors.RoadmapFingerprintMismatchError` if
    the human edited the roadmap since this run started (fail closed;
    never silently reinterpreted). `max_total_iterations_override`, when
    given and LARGER than the run's current budget, explicitly raises it
    (never lowers it, never touches `max_stage_iterations`) -- the
    documented way a human deliberately unblocks a
    `TOTAL_ITERATION_LIMIT_REACHED` pause.
    """
    loaded = load_initialized_project(project_root)
    roadmap = load_roadmap_definition(loaded.root)
    state = load_roadmap_run(loaded.orch_dir, roadmap_run_id)

    fingerprint = roadmap_fingerprint(roadmap)
    if fingerprint != state.roadmap_fingerprint:
        raise RoadmapFingerprintMismatchError(
            f"'.orch/roadmap.yaml' has changed since roadmap run '{roadmap_run_id}' started; refusing to "
            "resume. Revert the edit, or start a new roadmap run."
        )

    if not state.status.is_resumable:
        return state

    claim, claim_failure = _claim_project_operation_or_refuse(loaded, roadmap_run_id, process_liveness_checker)
    if claim_failure is not None:
        _kind, message = claim_failure
        raise RoadmapClaimHeldError(message)

    try:
        # RE-CHECK after acquiring the claim -- state may have changed
        # between the initial inspection above and exclusive ownership
        # (mirrors `orch.orchestrator.resume_orchestration_cycle`'s
        # identical TOCTOU-closing re-check).
        state = load_roadmap_run(loaded.orch_dir, roadmap_run_id)
        if not state.status.is_resumable:
            return state

        if max_total_iterations_override is not None and max_total_iterations_override > state.max_total_iterations:
            clamped = min(max_total_iterations_override, MAX_TOTAL_ITERATIONS_HARD_CAP)
            state = dataclasses.replace(state, max_total_iterations=clamped, updated_at=_utc_now_iso())

        state = dataclasses.replace(state, status=RoadmapStatus.RUNNING, updated_at=_utc_now_iso())
        state = _add_event(state, "Roadmap run resumed.")
        save_roadmap_run(loaded.orch_dir, state)

        options = _DriveOptions(
            manager=manager, worker_plan_analyzers=worker_plan_analyzers, worker_change_generators=worker_change_generators,
            config=config, engine=engine, manager_timeout_seconds=manager_timeout_seconds,
            planning_timeout_seconds=planning_timeout_seconds, command_timeout_seconds=command_timeout_seconds,
            change_generation_timeout_seconds=change_generation_timeout_seconds,
            human_auto_reload_confirmed_off=human_auto_reload_confirmed_off, process_liveness_checker=process_liveness_checker,
        )
        return _drive_roadmap(loaded, roadmap, state, claim=claim, options=options)
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass


@dataclass(frozen=True)
class SubmitRoadmapAnswersOutcome:
    recorded: bool
    message: str


def submit_roadmap_human_answers(
    project_root: Path | str, roadmap_run_id: str, answers: list[str],
) -> SubmitRoadmapAnswersOutcome:
    """Durably record human answer(s) to the CURRENT stage's pending
    `needs_human_input` question(s) -- pure state recording, mirrors
    `orch.orchestrator.submit_human_answers`'s "NEVER drives the
    orchestration loop itself" posture exactly. A separate `orch roadmap
    resume` call is required afterward to actually continue.
    """
    loaded = load_initialized_project(project_root)
    state = load_roadmap_run(loaded.orch_dir, roadmap_run_id)
    stage = state.current_stage
    active = stage.active_attempt
    if active is None:
        return SubmitRoadmapAnswersOutcome(recorded=False, message=f"Stage '{stage.stage_id}' has no active attempt awaiting an answer.")

    outcome = _submit_orchestration_human_answers(loaded.root, active.orchestration_id, answers)
    if not outcome.recorded:
        messages = "; ".join(r.message for r in outcome.refusals)
        return SubmitRoadmapAnswersOutcome(recorded=False, message=messages or "Could not record the answer(s).")
    return SubmitRoadmapAnswersOutcome(recorded=True, message="Answer(s) recorded. Run 'orch roadmap resume' to continue.")


# ---------------------------------------------------------------------------
# Read-only aggregation -- see this milestone's "RoadmapRunState aggregation
# contract".
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StageView:
    """See `RoadmapRunView`. `evidence` is the LATEST attempt session's
    computed `OrchestrationEvidence` (see that module's docstring) -- a
    live, structured account for a future GUI, distinct from
    `record.evidence_summary` (only ever set once a stage reaches
    `COMPLETE`). `None` iff this stage has no attempts yet.
    """

    record: StageRunRecord
    sessions: tuple[OrchestrationSession, ...]
    evidence: "OrchestrationEvidence | None" = None

    @property
    def latest_session(self) -> OrchestrationSession | None:
        return self.sessions[-1] if self.sessions else None

    @property
    def latest_manager_decision_kind(self) -> str:
        session = self.latest_session
        if session is None or not session.manager_decisions:
            return ""
        return session.manager_decisions[-1].decision_type.value

    @property
    def evidence_progress(self) -> str:
        """One of `"new_evidence"`, `"no_progress"`, `"convergence_warning"`,
        `"convergence_blocked"` -- see `orch.convergence`. `"new_evidence"`
        is also the default for a stage with no convergence history yet
        (nothing to judge stagnation against).
        """
        session = self.latest_session
        if session is None or not session.convergence_log:
            return "new_evidence"
        if session.status == OrchestrationStatus.CONVERGENCE_BLOCKED:
            return "convergence_blocked"
        if should_force_convergence_evaluation(session.convergence_log):
            return "convergence_warning"
        if not session.convergence_log[-1].material_delta:
            return "no_progress"
        return "new_evidence"

    @property
    def question_counts(self) -> dict[str, int]:
        """Question counts by how Orch routed them -- see
        `orch.question_classification`/`orch.orchestrator`'s "WORKER-RAISED
        QUESTION ROUTING". `human_required_pending` is the count a GUI
        should surface as needing human attention; the other two never
        paused anyone.
        """
        session = self.latest_session
        questions = session.plan_questions if session is not None else ()
        return {
            "routine_resolved": sum(
                1 for q in questions if q.classification == QuestionClassification.ROUTINE_IMPLEMENTATION and q.resolved
            ),
            "capability_related": sum(
                1 for q in questions if q.classification == QuestionClassification.CAPABILITY_LIMITATION
            ),
            "human_required_pending": sum(
                1 for q in questions if q.classification == QuestionClassification.HUMAN_DECISION_REQUIRED and not q.resolved
            ),
        }

    @property
    def acceptance_criteria_counts(self) -> tuple[int, int, int]:
        """`(verified, partially_verified, unverified)` -- `(0, 0, 0)` until
        this stage completes (see `orch.stage_evidence.StageEvidenceSummary`).
        """
        summary = self.record.evidence_summary
        if summary is None:
            return (0, 0, 0)
        return (summary.verified_count, summary.partially_verified_count, summary.unverified_count)


@dataclass(frozen=True)
class RoadmapRunView:
    """A complete, structured, GUI-ready view of one roadmap run: its own
    durable state PLUS every requested stage's full attempt history,
    loaded fresh from the underlying `OrchestrationSession`s they
    reference -- never duplicated into `RoadmapRunState` itself (see
    module docstring's sibling note in `orch.roadmap_state`). This is the
    ONE documented aggregation contract; no caller (CLI today, a future
    GUI) is expected to crawl `.orch/state/` files directly.
    """

    state: RoadmapRunState
    stages: tuple[StageView, ...]

    @property
    def current_stage_view(self) -> StageView | None:
        for view in self.stages:
            if view.record.stage_id == self.state.current_stage.stage_id:
                return view
        return None

    @property
    def blockers(self) -> tuple[str, ...]:
        """A bounded, GUI-renderable summary of why this run isn't
        currently making automatic progress -- empty while `RUNNING` or
        `PROJECT_COMPLETE`. See this milestone's "ROADMAP STRUCTURED STATUS
        FOR FUTURE GUI" / "BLOCKER CLASSIFICATION".

        For every status except `STAGE_FAILED`, delegates to
        `RoadmapStatus.blocker` -- the single source of truth also used by
        any caller that only has a bare `RoadmapRunState` (e.g. a project
        list view, no full `describe_roadmap_run` needed). `STAGE_FAILED`
        is sub-classified via `classify_stage_failure_blocker`, using the
        failed stage's real `ended_status` PLUS -- since this rich view
        actually has the failed attempt's `OrchestrationEvidence` and its
        final delegated `WorkerTask` loaded -- a genuine, structured
        `verification_gap` check: did that task have an unmet
        `required_commands` entry? This is NEVER inferred from the bare
        `cannot_proceed` status string or the manager's own free-text
        reason; only an ACTUAL absence of a matching observed command
        counts.
        """
        if self.state.status == RoadmapStatus.STAGE_FAILED:
            stage_view = self.current_stage_view
            ended_status = ""
            verification_gap = False
            if stage_view is not None and stage_view.record.attempts:
                ended_status = stage_view.record.attempts[-1].ended_status
                latest_session = stage_view.latest_session
                if (
                    ended_status == "cannot_proceed"
                    and latest_session is not None
                    and latest_session.worker_tasks
                    and stage_view.evidence is not None
                ):
                    task = latest_session.worker_tasks[-1]
                    argv_candidates = tuple(
                        cmd.argv for run in stage_view.evidence.runs for cmd in run.commands
                    )
                    verification_gap = any(
                        not any(
                            command_satisfies_requirement(argv, requirement, python_executable=reference_python_executable())
                            for argv in argv_candidates
                        )
                        for requirement in task.required_commands
                    )
            return (classify_stage_failure_blocker(ended_status, verification_gap=verification_gap),)
        blocker = self.state.status.blocker
        return (blocker,) if blocker is not None else ()


def describe_roadmap_run(project_root: Path | str, roadmap_run_id: str, *, stage_id: str | None = None) -> RoadmapRunView:
    """Load `roadmap_run_id` and, for `stage_id` (or every stage if
    `None`), every attempt's `OrchestrationSession` fresh from disk.
    """
    loaded = load_initialized_project(project_root)
    state = load_roadmap_run(loaded.orch_dir, roadmap_run_id)

    stage_views: list[StageView] = []
    for stage in state.stages:
        if stage_id is not None and stage.stage_id != stage_id:
            continue
        sessions = tuple(load_orchestration(loaded.orch_dir, a.orchestration_id) for a in stage.attempts)
        evidence: OrchestrationEvidence | None = None
        if sessions:
            latest = sessions[-1]
            evidence = build_orchestration_evidence(latest, _load_runs_for_session(loaded.orch_dir, latest))
        stage_views.append(StageView(record=stage, sessions=sessions, evidence=evidence))

    return RoadmapRunView(state=state, stages=tuple(stage_views))

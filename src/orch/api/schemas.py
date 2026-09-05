"""Pydantic response/request models for the Orch web dashboard API, plus
pure mapper functions from Orch's existing domain dataclasses to these
schemas -- see `orch.api`'s module docstring.

Every mapper here is a straight field copy (occasionally a count/sort of
already-decided data, e.g. merging several sessions' event lists into one
chronological `activity` list) -- never a decision. Nothing here recomputes
status, evidence, or permissions; it only reshapes what the domain layer
already computed.
"""

from __future__ import annotations

from pydantic import BaseModel

from orch.activity import GlobalActivityEntry, stage_activity
from orch.dashboard_settings import SettingsStatus
from orch.orchestration_session import OrchestrationSession
from orch.project_profile import ProjectProfile
from orch.project_registry import RegisteredProject
from orch.provider_status import ProviderStatusInfo
from orch.roadmap_orchestrator import RoadmapRunView, StageView
from orch.roadmap_state import RoadmapRunState, StageAttempt, StageRunRecord
from orch.run_model import RunRecord

# ---------------------------------------------------------------------------
# Roadmap run summary (list views -- built from a SHALLOW RoadmapRunState,
# no per-stage session loading).
# ---------------------------------------------------------------------------


class RoadmapRunSummary(BaseModel):
    roadmap_run_id: str
    roadmap_name: str
    status: str
    current_stage_id: str
    current_stage_title: str
    stages_complete: int
    stages_total: int
    blockers: tuple[str, ...]
    updated_at: str


def _stage_progress(state: RoadmapRunState) -> tuple[int, int]:
    complete = sum(1 for s in state.stages if s.status.value == "complete")
    return complete, len(state.stages)


def roadmap_run_summary_from_state(state: RoadmapRunState) -> RoadmapRunSummary:
    current = state.current_stage
    complete, total = _stage_progress(state)
    blocker = state.status.blocker
    return RoadmapRunSummary(
        roadmap_run_id=state.roadmap_run_id,
        roadmap_name=state.roadmap_name,
        status=state.status.value,
        current_stage_id=current.stage_id,
        current_stage_title=current.title,
        stages_complete=complete,
        stages_total=total,
        blockers=(blocker,) if blocker is not None else (),
        updated_at=state.updated_at,
    )


# ---------------------------------------------------------------------------
# Project list / detail.
# ---------------------------------------------------------------------------


class ProjectSummary(BaseModel):
    project_id: str
    name: str
    root: str
    init_status: str
    last_used_at: str | None
    roadmap: RoadmapRunSummary | None = None
    blockers: tuple[str, ...] = ()
    can_start_roadmap: bool = False


def project_summary(
    record: RegisteredProject, *, roadmap: RoadmapRunSummary | None, can_start_roadmap: bool = False
) -> ProjectSummary:
    return ProjectSummary(
        project_id=record.project_id, name=record.name, root=record.root, init_status=record.init_status,
        last_used_at=record.last_used_at, roadmap=roadmap, blockers=roadmap.blockers if roadmap is not None else (),
        can_start_roadmap=can_start_roadmap,
    )


class ProjectDetail(BaseModel):
    project_id: str
    name: str
    root: str
    init_status: str
    purpose: str
    project_type: str
    languages: tuple[str, ...]
    frameworks: tuple[str, ...]
    source_directories: tuple[str, ...]
    test_directories: tuple[str, ...]
    entry_points: tuple[str, ...]
    test_commands: tuple[str, ...]
    build_commands: tuple[str, ...]
    run_commands: tuple[str, ...]
    roadmaps: tuple[RoadmapRunSummary, ...]
    can_start_roadmap: bool = False


def project_detail(
    record: RegisteredProject,
    profile: ProjectProfile,
    roadmaps: tuple[RoadmapRunState, ...],
    *,
    can_start_roadmap: bool = False,
) -> ProjectDetail:
    return ProjectDetail(
        project_id=record.project_id, name=record.name, root=record.root, init_status=record.init_status,
        purpose=profile.purpose, project_type=profile.project_type, languages=profile.languages,
        frameworks=profile.frameworks, source_directories=profile.source_directories,
        test_directories=profile.test_directories, entry_points=profile.entry_points,
        test_commands=profile.test_commands, build_commands=profile.build_commands, run_commands=profile.run_commands,
        roadmaps=tuple(roadmap_run_summary_from_state(s) for s in roadmaps),
        can_start_roadmap=can_start_roadmap,
    )


# ---------------------------------------------------------------------------
# Roadmap run DETAIL (deep -- built from a full RoadmapRunView, i.e.
# describe_roadmap_run).
# ---------------------------------------------------------------------------


class AttemptSchema(BaseModel):
    orchestration_id: str
    attempt_number: int
    started_at: str
    ended_at: str
    ended_status: str
    outcome_note: str
    iterations_used: int


def _attempt_schema(attempt: StageAttempt) -> AttemptSchema:
    return AttemptSchema(
        orchestration_id=attempt.orchestration_id, attempt_number=attempt.attempt_number,
        started_at=attempt.started_at, ended_at=attempt.ended_at, ended_status=attempt.ended_status,
        outcome_note=attempt.outcome_note, iterations_used=attempt.iterations_used,
    )


class AcceptanceCriterionSchema(BaseModel):
    criterion: str
    verification_status: str
    summary: str


class QuestionCounts(BaseModel):
    routine_resolved: int
    capability_related: int
    human_required_pending: int


class StageSchema(BaseModel):
    stage_id: str
    title: str
    status: str
    attempts: tuple[AttemptSchema, ...]
    completion_summary: str
    started_at: str
    completed_at: str
    latest_manager_decision_kind: str
    evidence_progress: str
    question_counts: QuestionCounts
    acceptance_verified: int
    acceptance_partial: int
    acceptance_unverified: int
    acceptance_criteria: tuple[AcceptanceCriterionSchema, ...]
    files_changed: tuple[str, ...]
    tests_executed: tuple[str, ...]
    rollback_complete: bool
    rollback_failure_reason: str


def _stage_schema(record: StageRunRecord, view: StageView | None) -> StageSchema:
    verified, partial, unverified = view.acceptance_criteria_counts if view is not None else (0, 0, 0)
    counts = view.question_counts if view is not None else {"routine_resolved": 0, "capability_related": 0, "human_required_pending": 0}
    summary = record.evidence_summary
    acceptance_criteria = (
        tuple(
            AcceptanceCriterionSchema(
                criterion=c.criterion, verification_status=c.verification_status.value, summary=c.summary
            )
            for c in summary.acceptance_criteria_evidence
        )
        if summary is not None
        else ()
    )
    files_changed = summary.files_changed if summary is not None else ()
    tests_executed = summary.tests_executed if summary is not None else ()
    rollback_complete = view.evidence.rollback.complete if view is not None and view.evidence is not None else True
    rollback_failure_reason = (
        view.evidence.rollback.failure_reason if view is not None and view.evidence is not None else ""
    )
    return StageSchema(
        stage_id=record.stage_id, title=record.title, status=record.status.value,
        attempts=tuple(_attempt_schema(a) for a in record.attempts),
        completion_summary=record.completion_summary, started_at=record.started_at, completed_at=record.completed_at,
        latest_manager_decision_kind=view.latest_manager_decision_kind if view is not None else "",
        evidence_progress=view.evidence_progress if view is not None else "new_evidence",
        question_counts=QuestionCounts(**counts),
        acceptance_verified=verified, acceptance_partial=partial, acceptance_unverified=unverified,
        acceptance_criteria=acceptance_criteria, files_changed=files_changed, tests_executed=tests_executed,
        rollback_complete=rollback_complete, rollback_failure_reason=rollback_failure_reason,
    )


class ActivityEntry(BaseModel):
    stage_id: str
    event_type: str
    at: str
    summary: str
    detail: dict[str, str]


def _activity(stages: tuple[StageView, ...]) -> tuple[ActivityEntry, ...]:
    return tuple(
        ActivityEntry(stage_id=e.stage_id, event_type=e.event_type, at=e.at, summary=e.summary, detail=e.detail)
        for e in stage_activity(stages)
    )


class GlobalActivityEntrySchema(BaseModel):
    event_id: str
    project_id: str
    project_name: str
    roadmap_run_id: str
    stage_id: str
    event_type: str
    at: str
    summary: str
    detail: dict[str, str]
    severity: str


def global_activity_entry(entry: GlobalActivityEntry) -> GlobalActivityEntrySchema:
    return GlobalActivityEntrySchema(
        event_id=entry.event_id, project_id=entry.project_id, project_name=entry.project_name,
        roadmap_run_id=entry.roadmap_run_id, stage_id=entry.stage_id, event_type=entry.event_type,
        at=entry.at, summary=entry.summary, detail=dict(entry.detail), severity=entry.severity,
    )


class PendingApproval(BaseModel):
    run_id: str
    approval_id: str
    action_type: str = ""
    targets: tuple[str, ...] = ()
    command_summary: str = ""
    reason: str = ""


def _command_summary(command_spec: object) -> str:
    if command_spec is None:
        return ""
    argv = getattr(command_spec, "argv", ())
    purpose = getattr(command_spec, "purpose", "")
    summary = " ".join(argv)
    return f"{summary} -- {purpose}" if purpose else summary


def pending_approval_from_run(run: RunRecord, *, run_id: str, approval_id: str) -> PendingApproval:
    """Enrich the bare `run_id`/`approval_id` pair (all `describe_roadmap_run`
    itself tracks) with the matching `orch.approval_model.ApprovalRequest`'s
    display fields, given an already-loaded `RunRecord` -- a pure reshape,
    the actual `orch.run_loader.load_run` I/O happens in the route.
    """
    request = next((a for a in run.approval_requests if a.approval_id == approval_id), None)
    if request is None:
        return PendingApproval(run_id=run_id, approval_id=approval_id)
    return PendingApproval(
        run_id=run_id, approval_id=approval_id, action_type=request.action_type,
        targets=request.targets, command_summary=_command_summary(request.command_spec), reason=request.reason,
    )


class RoadmapRunDetail(BaseModel):
    roadmap_run_id: str
    roadmap_name: str
    project_name: str
    original_goal: str
    status: str
    current_stage_id: str
    max_stage_iterations: int
    max_total_iterations: int
    total_iterations_used: int
    is_resumable: bool
    blockers: tuple[str, ...]
    stages: tuple[StageSchema, ...]
    activity: tuple[ActivityEntry, ...]
    human_questions: tuple[str, ...]
    pending_approval: PendingApproval | None
    error_message: str
    updated_at: str


def roadmap_run_detail(view: RoadmapRunView) -> RoadmapRunDetail:
    state = view.state
    stage_by_id = {sv.record.stage_id: sv for sv in view.stages}
    stages = tuple(_stage_schema(record, stage_by_id.get(record.stage_id)) for record in state.stages)

    current_view = view.current_stage_view
    latest_session: OrchestrationSession | None = current_view.latest_session if current_view is not None else None
    human_questions: tuple[str, ...] = latest_session.human_questions if latest_session is not None else ()
    pending_approval = None
    if latest_session is not None and latest_session.pending_run_id and latest_session.pending_approval_id:
        pending_approval = PendingApproval(
            run_id=latest_session.pending_run_id, approval_id=latest_session.pending_approval_id
        )

    return RoadmapRunDetail(
        roadmap_run_id=state.roadmap_run_id, roadmap_name=state.roadmap_name, project_name=state.project_name,
        original_goal=state.original_goal, status=state.status.value, current_stage_id=state.current_stage.stage_id,
        max_stage_iterations=state.max_stage_iterations, max_total_iterations=state.max_total_iterations,
        total_iterations_used=state.computed_total_iterations_used, is_resumable=state.status.is_resumable,
        blockers=view.blockers, stages=stages, activity=_activity(view.stages), human_questions=human_questions,
        pending_approval=pending_approval, error_message=state.error_message, updated_at=state.updated_at,
    )


# ---------------------------------------------------------------------------
# Request bodies (mutations).
# ---------------------------------------------------------------------------


class AnswerRequest(BaseModel):
    answers: list[str]


class AnswerResponse(BaseModel):
    recorded: bool
    message: str


class ResumeRequest(BaseModel):
    # No default -- MUST be supplied explicitly on every request (see
    # `orch.api`'s module docstring and `orch.orchestrator`'s
    # "human_auto_reload_confirmed_off ... never persisted" guarantee).
    confirm_auto_reload_off: bool
    max_total_iterations: int | None = None


class ApprovalActionRequest(BaseModel):
    note: str | None = None


class RefusalSchema(BaseModel):
    code: str
    message: str


class ApprovalActionResponse(BaseModel):
    decided: bool
    already_decided: bool
    refusals: tuple[RefusalSchema, ...]
    run_status: str | None
    rolled_back_paths: tuple[str, ...] = ()
    manual_attention_paths: tuple[str, ...] = ()


class StartRoadmapRequest(BaseModel):
    # No default -- see `ResumeRequest`'s identical "MUST be supplied
    # explicitly on every request" rationale above.
    confirm_auto_reload_off: bool
    max_stage_iterations: int | None = None
    max_total_iterations: int | None = None


# ---------------------------------------------------------------------------
# Provider status (read-only; see `orch.provider_status`).
# ---------------------------------------------------------------------------


class ProviderStatusSchema(BaseModel):
    provider_key: str
    display_name: str
    role: str
    status: str
    authenticated: bool | None
    subscription_type: str | None
    detail_message: str
    shared_account_with: str | None
    subscription_only: bool
    paid_fallback_allowed: bool


def provider_status_schema(info: ProviderStatusInfo) -> ProviderStatusSchema:
    return ProviderStatusSchema(
        provider_key=info.provider_key, display_name=info.display_name, role=info.role, status=info.status,
        authenticated=info.authenticated, subscription_type=info.subscription_type,
        detail_message=info.detail_message, shared_account_with=info.shared_account_with,
        subscription_only=info.subscription_only, paid_fallback_allowed=info.paid_fallback_allowed,
    )


# ---------------------------------------------------------------------------
# Settings status (read-only; see `orch.dashboard_settings`).
# ---------------------------------------------------------------------------


class SettingsStatusSchema(BaseModel):
    host: str
    port: int
    is_loopback: bool
    subscription_only: bool
    allow_paid_fallback: bool
    on_usage_limit: str
    outside_project_access: str


def settings_status_schema(status: SettingsStatus) -> SettingsStatusSchema:
    return SettingsStatusSchema(
        host=status.host, port=status.port, is_loopback=status.is_loopback,
        subscription_only=status.subscription_only, allow_paid_fallback=status.allow_paid_fallback,
        on_usage_limit=status.on_usage_limit, outside_project_access=status.outside_project_access,
    )

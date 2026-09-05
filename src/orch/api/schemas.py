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

from orch.orchestration_session import OrchestrationEvent, OrchestrationSession
from orch.project_profile import ProjectProfile
from orch.project_registry import RegisteredProject
from orch.roadmap_orchestrator import RoadmapRunView, StageView
from orch.roadmap_state import RoadmapRunState, StageAttempt, StageRunRecord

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


def project_summary(record: RegisteredProject, *, roadmap: RoadmapRunSummary | None) -> ProjectSummary:
    return ProjectSummary(
        project_id=record.project_id, name=record.name, root=record.root, init_status=record.init_status,
        last_used_at=record.last_used_at, roadmap=roadmap, blockers=roadmap.blockers if roadmap is not None else (),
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


def project_detail(
    record: RegisteredProject, profile: ProjectProfile, roadmaps: tuple[RoadmapRunState, ...]
) -> ProjectDetail:
    return ProjectDetail(
        project_id=record.project_id, name=record.name, root=record.root, init_status=record.init_status,
        purpose=profile.purpose, project_type=profile.project_type, languages=profile.languages,
        frameworks=profile.frameworks, source_directories=profile.source_directories,
        test_directories=profile.test_directories, entry_points=profile.entry_points,
        test_commands=profile.test_commands, build_commands=profile.build_commands, run_commands=profile.run_commands,
        roadmaps=tuple(roadmap_run_summary_from_state(s) for s in roadmaps),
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
    entries: list[ActivityEntry] = []
    for stage_view in stages:
        for session in stage_view.sessions:
            for event in session.events:
                entries.append(
                    ActivityEntry(
                        stage_id=stage_view.record.stage_id, event_type=event.event_type.value, at=event.at,
                        summary=event.summary, detail=dict(event.detail),
                    )
                )
    return tuple(sorted(entries, key=lambda e: e.at))


class PendingApproval(BaseModel):
    run_id: str
    approval_id: str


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

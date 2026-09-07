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
from orch.filesystem_browse_service import BrowseEntry, BrowseResult
from orch.project_location_service import ProjectLocation
from orch.orchestration_session import OrchestrationSession
from orch.project_analysis import ProjectAnalysis
from orch.project_directory_service import DirectoryCreationResult
from orch.project_init_session import InitSession
from orch.project_profile import HumanAnswer, PermissionPolicySummary, ProjectProfile
from orch.project_registry import RegisteredProject
from orch.provider_status import ProviderConnectionStatus
from orch.roadmap_model import RoadmapDefinition, RoadmapStage, RoadmapValidationResult
from orch.roadmap_orchestrator import RoadmapRunView, StageView
from orch.roadmap_state import RoadmapRunState, RoadmapStatus, StageAttempt, StageRunRecord, classify_stage_failure_blocker
from orch.run_model import RunRecord
from orch.updater.state import UpdateStateRecord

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
    if state.status == RoadmapStatus.STAGE_FAILED:
        # `RoadmapStatus.blocker` alone cannot sub-classify `STAGE_FAILED`
        # (see that property's docstring) -- `ended_status` is a plain
        # field already on the bare `RoadmapRunState` (no per-stage
        # session/evidence loading needed), so this shallow, cheap path can
        # still distinguish provider/execution/rollback/generic causes.
        # `verification_gap` is never computed here (that requires loading
        # the stage's evidence -- see `orch.roadmap_orchestrator.RoadmapRunView.blockers`
        # for the rich path that does), so a generic `cannot_proceed` here
        # always classifies as the provider-independent
        # `MANAGER_CANNOT_PROCEED_BLOCKER`, never falsely "verification".
        ended_status = current.attempts[-1].ended_status if current.attempts else ""
        blocker = classify_stage_failure_blocker(ended_status)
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
    status: str = "no_roadmap"


def project_summary(
    record: RegisteredProject,
    *,
    roadmap: RoadmapRunSummary | None,
    can_start_roadmap: bool = False,
    status: str = "no_roadmap",
) -> ProjectSummary:
    return ProjectSummary(
        project_id=record.project_id, name=record.name, root=record.root, init_status=record.init_status,
        last_used_at=record.last_used_at, roadmap=roadmap, blockers=roadmap.blockers if roadmap is not None else (),
        can_start_roadmap=can_start_roadmap, status=status,
    )


class PermissionPolicySummarySchema(BaseModel):
    automatic: tuple[str, ...]
    human_approval_required: tuple[str, ...]
    notes: tuple[str, ...]


def _permission_policy_summary_schema(summary: PermissionPolicySummary) -> PermissionPolicySummarySchema:
    return PermissionPolicySummarySchema(
        automatic=summary.automatic, human_approval_required=summary.human_approval_required, notes=summary.notes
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
    permissions: PermissionPolicySummarySchema | None = None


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
        permissions=_permission_policy_summary_schema(profile.permissions),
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


class ProviderConnectionStatusSchema(BaseModel):
    connection_id: str
    vendor: str
    connection_type: str
    display_name: str
    roles: tuple[str, ...]
    runtime_supported: bool
    implementation_status: str
    status: str | None
    billing_model: str
    authenticated: bool | None
    subscription_type: str | None
    detail_message: str
    subscription_only: bool
    paid_fallback_allowed: bool
    # Phase 4A M5 -- local configuration state, kept separate from `status`
    # (the operational probe outcome). See `orch.provider_status
    # .ProviderConnectionStatus`'s docstring. `credential_configured`/
    # `billing_authorized` are `None` for connection types (like
    # LOCAL_SUBSCRIPTION_CLI) that don't use `orch.credentials.CredentialStore`.
    credential_configured: bool | None = None
    billing_authorized: bool | None = None
    execution_ready: bool = False


def provider_connection_status_schema(info: ProviderConnectionStatus) -> ProviderConnectionStatusSchema:
    return ProviderConnectionStatusSchema(
        connection_id=info.connection_id, vendor=info.vendor, connection_type=info.connection_type,
        display_name=info.display_name, roles=info.roles, runtime_supported=info.runtime_supported,
        implementation_status=info.implementation_status, status=info.status, billing_model=info.billing_model,
        authenticated=info.authenticated, subscription_type=info.subscription_type,
        detail_message=info.detail_message, subscription_only=info.subscription_only,
        paid_fallback_allowed=info.paid_fallback_allowed,
        credential_configured=info.credential_configured, billing_authorized=info.billing_authorized,
        execution_ready=info.execution_ready,
    )


# ---------------------------------------------------------------------------
# Phase 4A M6 -- provider connection/credential/role/billing MUTATION
# request/response shapes. `PUT .../credential`'s request body is
# deliberately NOT a Pydantic model here -- see
# `orch.api.routes.providers`' manual-parsing "SECRET-BEARING REQUEST
# BOUNDARY", which exists specifically so a malformed submission can never
# have its raw value echoed back through Pydantic's own validation-error
# machinery. Every OTHER field below is non-secret (a name, a connection
# id, a boolean), so ordinary Pydantic validation-error echoing is safe.
# ---------------------------------------------------------------------------


class ProviderConnectionCreateRequest(BaseModel):
    name: str


class ProviderConnectionCreatedSchema(BaseModel):
    connection_id: str


class CredentialStatusSchema(BaseModel):
    configured: bool


class CredentialRemoveRequest(BaseModel):
    # No default -- see `ResumeRequest.confirm_auto_reload_off`'s identical
    # "MUST be supplied on every call" convention. Omitting it is a 422,
    # never a silent False.
    confirm: bool


class PrimaryWorkerAssignmentRequest(BaseModel):
    connection_id: str
    confirm: bool


class BillingMeteredApiRequest(BaseModel):
    enabled: bool
    confirm: bool


class BillingMeteredApiStatusSchema(BaseModel):
    subscription_only: bool
    provider_metered_api_enabled: bool


# ---------------------------------------------------------------------------
# Phase 4B M7 -- local instance control (see `orch.api.routes.system`).
# ---------------------------------------------------------------------------


class ShutdownRequest(BaseModel):
    instance_id: str


class ShutdownResponse(BaseModel):
    status: str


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


# ---------------------------------------------------------------------------
# Filesystem browsing (read-only; see `orch.filesystem_browse_service`).
# Never exposes an absolute path -- only opaque `location_id`s and
# location-relative `relative_path` strings.
# ---------------------------------------------------------------------------


class BrowseLocationSchema(BaseModel):
    location_id: str
    display_name: str
    display_path: str
    exists: bool
    writable: bool
    is_default: bool


def browse_location_schema(location: ProjectLocation) -> BrowseLocationSchema:
    return BrowseLocationSchema(
        location_id=location.id,
        display_name=location.label,
        display_path=location.display_path,
        exists=location.exists,
        writable=location.writable,
        is_default=location.is_default,
    )


class BrowseEntrySchema(BaseModel):
    name: str
    relative_path: str


def browse_entry_schema(entry: BrowseEntry) -> BrowseEntrySchema:
    return BrowseEntrySchema(name=entry.name, relative_path=entry.relative_path)


class BrowseResultSchema(BaseModel):
    location_id: str
    relative_path: str
    entries: tuple[BrowseEntrySchema, ...]


def browse_result_schema(result: BrowseResult) -> BrowseResultSchema:
    return BrowseResultSchema(
        location_id=result.location_id, relative_path=result.relative_path,
        entries=tuple(browse_entry_schema(e) for e in result.entries),
    )


# ---------------------------------------------------------------------------
# New Empty Project directory creation (see `orch.project_directory_service`).
# ---------------------------------------------------------------------------


class NewDirectoryRequest(BaseModel):
    parent_location_id: str
    parent_relative_path: str = ""
    name: str
    description: str | None = None


class NewDirectoryResponse(BaseModel):
    outcome: str
    location_id: str
    relative_path: str
    readme_written: bool


def new_directory_response(
    result: DirectoryCreationResult, *, location_id: str, relative_path: str
) -> NewDirectoryResponse:
    return NewDirectoryResponse(
        outcome=result.outcome.value, location_id=location_id, relative_path=relative_path,
        readme_written=result.readme_written,
    )


# ---------------------------------------------------------------------------
# GUI project-initialization session (see `orch.project_init_session`,
# `orch.project_init_session_service`).
# ---------------------------------------------------------------------------


class HumanAnswerSchema(BaseModel):
    question: str
    answer: str | None
    skipped: bool
    answered_at: str


def human_answer_schema(answer: HumanAnswer) -> HumanAnswerSchema:
    return HumanAnswerSchema(
        question=answer.question, answer=answer.answer, skipped=answer.skipped, answered_at=answer.answered_at
    )


class ProjectAnalysisSchema(BaseModel):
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
    important_files: tuple[str, ...]
    architectural_notes: tuple[str, ...]
    existing_instructions: tuple[str, ...]
    uncertainties: tuple[str, ...]
    questions: tuple[str, ...]
    confidence: str
    warnings: tuple[str, ...]


def _project_analysis_schema(analysis: ProjectAnalysis | None) -> ProjectAnalysisSchema | None:
    if analysis is None:
        return None
    return ProjectAnalysisSchema(
        purpose=analysis.purpose, project_type=analysis.project_type, languages=analysis.languages,
        frameworks=analysis.frameworks, source_directories=analysis.source_directories,
        test_directories=analysis.test_directories, entry_points=analysis.entry_points,
        test_commands=analysis.test_commands, build_commands=analysis.build_commands,
        run_commands=analysis.run_commands, important_files=analysis.important_files,
        architectural_notes=analysis.architectural_notes, existing_instructions=analysis.existing_instructions,
        uncertainties=analysis.uncertainties, questions=analysis.questions, confidence=analysis.confidence,
        warnings=analysis.warnings,
    )


class ProjectProfileDraftSchema(BaseModel):
    project_name: str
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
    important_files: tuple[str, ...]
    architectural_notes: tuple[str, ...]
    existing_instructions: tuple[str, ...]
    human_answers: tuple[HumanAnswerSchema, ...]
    remaining_uncertainties: tuple[str, ...]
    warnings: tuple[str, ...]
    project_rules: tuple[str, ...]
    permissions: PermissionPolicySummarySchema


def _project_profile_draft_schema(profile: ProjectProfile | None) -> ProjectProfileDraftSchema | None:
    if profile is None:
        return None
    return ProjectProfileDraftSchema(
        project_name=profile.project_name, purpose=profile.purpose, project_type=profile.project_type,
        languages=profile.languages, frameworks=profile.frameworks, source_directories=profile.source_directories,
        test_directories=profile.test_directories, entry_points=profile.entry_points,
        test_commands=profile.test_commands, build_commands=profile.build_commands, run_commands=profile.run_commands,
        important_files=profile.important_files, architectural_notes=profile.architectural_notes,
        existing_instructions=profile.existing_instructions,
        human_answers=tuple(human_answer_schema(a) for a in profile.human_answers),
        remaining_uncertainties=profile.remaining_uncertainties, warnings=profile.warnings,
        project_rules=profile.project_rules, permissions=_permission_policy_summary_schema(profile.permissions),
    )


class InitSessionSchema(BaseModel):
    session_id: str
    project_root: str
    creation_mode: str
    stage: str
    created_at: str
    updated_at: str
    analyzer_name: str
    analysis: ProjectAnalysisSchema | None
    questions: tuple[str, ...]
    current_question_index: int
    answers: tuple[HumanAnswerSchema, ...]
    reconciled_analysis: ProjectAnalysisSchema | None
    profile_draft: ProjectProfileDraftSchema | None
    project_id: str | None
    error_message: str
    retryable: bool


def init_session_schema(session: InitSession) -> InitSessionSchema:
    return InitSessionSchema(
        session_id=session.session_id, project_root=session.project_root, creation_mode=session.creation_mode,
        stage=session.stage.value, created_at=session.created_at, updated_at=session.updated_at,
        analyzer_name=session.analyzer_name, analysis=_project_analysis_schema(session.analysis),
        questions=session.questions, current_question_index=session.current_question_index,
        answers=tuple(human_answer_schema(a) for a in session.answers),
        reconciled_analysis=_project_analysis_schema(session.reconciled_analysis),
        profile_draft=_project_profile_draft_schema(session.profile_draft),
        project_id=session.project_id, error_message=session.error_message, retryable=session.retryable,
    )


class StartInitSessionRequest(BaseModel):
    creation_mode: str
    location_id: str
    relative_path: str = ""


class InitAnswerRequest(BaseModel):
    answer: str | None = None
    skipped: bool = False


class InitProfileEditRequest(BaseModel):
    project_name: str | None = None
    purpose: str | None = None
    project_type: str | None = None
    test_commands: list[str] | None = None
    build_commands: list[str] | None = None
    run_commands: list[str] | None = None
    remaining_uncertainties: list[str] | None = None
    project_rules: list[str] | None = None


# ---------------------------------------------------------------------------
# GUI roadmap authoring (see `orch.roadmap_model`, `orch.roadmap_write_service`).
# ---------------------------------------------------------------------------


class RoadmapStageSchema(BaseModel):
    id: str
    title: str
    objective: str
    acceptance_criteria: list[str] = []
    constraints: list[str] = []
    notes: str = ""


def _roadmap_stage_schema(stage: RoadmapStage) -> RoadmapStageSchema:
    return RoadmapStageSchema(
        id=stage.stage_id, title=stage.title, objective=stage.objective,
        acceptance_criteria=list(stage.acceptance_criteria), constraints=list(stage.constraints), notes=stage.notes,
    )


class RoadmapDefinitionSchema(BaseModel):
    schema_version: int
    name: str
    goal: str
    stages: list[RoadmapStageSchema]


def roadmap_definition_schema(definition: RoadmapDefinition) -> RoadmapDefinitionSchema:
    return RoadmapDefinitionSchema(
        schema_version=definition.schema_version, name=definition.name, goal=definition.goal,
        stages=[_roadmap_stage_schema(s) for s in definition.stages],
    )


class RoadmapFieldErrorSchema(BaseModel):
    path: str
    message: str
    code: str


class RoadmapValidationSchema(BaseModel):
    ok: bool
    definition: RoadmapDefinitionSchema | None
    errors: tuple[RoadmapFieldErrorSchema, ...]


def roadmap_validation_schema(result: RoadmapValidationResult) -> RoadmapValidationSchema:
    return RoadmapValidationSchema(
        ok=result.ok,
        definition=roadmap_definition_schema(result.definition) if result.definition is not None else None,
        errors=tuple(RoadmapFieldErrorSchema(path=e.path, message=e.message, code=e.code) for e in result.errors),
    )


class RoadmapDraftStatusSchema(BaseModel):
    exists: bool
    definition: RoadmapDefinitionSchema | None
    can_save: bool


class RoadmapSaveRequest(BaseModel):
    # Exactly one of these is given: `roadmap` for the guided builder
    # (already-structured JSON), `roadmap_yaml` for the GUI's advanced raw
    # YAML editing mode -- see `orch.api.routes.roadmap_authoring`'s
    # resolution helper. Never both/neither in a well-formed request, but
    # that is enforced by the route, not by Pydantic, so a clear structured
    # validation error can be returned instead of a raw 422.
    roadmap: dict[str, object] | None = None
    roadmap_yaml: str | None = None


# ---------------------------------------------------------------------------
# Phase 4B M8 -- secure updater (see `orch.updater`, `orch.api.routes.updates`).
# ---------------------------------------------------------------------------


class UpdateStatusSchema(BaseModel):
    """Read-only snapshot of the durable update state -- see
    `orch.updater.state.UpdateStateRecord`, of which this is a thin,
    field-for-field reshape (`status`/`channel` as plain strings for a
    stable wire format).

    `instance_id` (Phase 4B M8) is this running instance's own
    `instance_control_id` (see `orch.instance_lock`) -- the SAME value
    `orch.api.routes.system.shutdown` already gates on, surfaced here
    read-only so the dashboard's own same-origin JS can attach it to
    `POST /updates/install` (via the `X-Orch-Instance-Id` header, checked
    by `orch.api.deps.require_same_instance`). A cross-origin page cannot
    read this value even though the browser may send the GET request --
    the response body is only readable by same-origin JS (no CORS headers
    are ever sent) -- so this changes nothing about the trust boundary,
    it only gives the LEGITIMATE dashboard a way to learn its own
    instance's secret, mirroring how `orch.cli._cmd_stop` learns it by
    reading the instance lock file directly (a browser has no equivalent
    filesystem access).
    """

    current_version: str
    status: str
    channel: str | None
    target_version: str | None
    release_notes_url: str | None
    failure_reason: str | None
    updated_at: str
    instance_id: str | None = None


def update_status_schema(
    *, current_version: str, record: UpdateStateRecord, instance_id: str | None = None
) -> UpdateStatusSchema:
    return UpdateStatusSchema(
        current_version=current_version,
        status=record.status.value,
        channel=record.channel,
        target_version=record.target_version,
        release_notes_url=record.release_notes_url,
        failure_reason=record.failure_reason,
        updated_at=record.updated_at,
        instance_id=instance_id,
    )


class UpdateCheckResponseSchema(BaseModel):
    available: bool
    current_version: str
    channel: str
    available_version: str | None
    release_notes_url: str | None
    error: str | None


class UpdateChannelChangeRequest(BaseModel):
    channel: str
    confirm: bool


class UpdateDownloadRequest(BaseModel):
    confirm: bool


class UpdateInstallRequest(BaseModel):
    confirm: bool


class UpdateInstallResponse(BaseModel):
    status: str
    roadmap_yaml: str | None = None

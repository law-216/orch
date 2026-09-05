from __future__ import annotations

from fastapi import APIRouter, Depends

from orch.api.deps import ResolvedProject, get_registry, resolve_project
from orch.api.errors import unprocessable
from orch.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    ResumeRequest,
    RoadmapRunDetail,
    RoadmapRunSummary,
    StartRoadmapRequest,
    pending_approval_from_run,
    roadmap_run_detail,
    roadmap_run_summary_from_state,
)
from orch.errors import OrchError
from orch.project_registry import ProjectRegistry
from orch.roadmap_orchestrator import (
    can_start_new_roadmap_run,
    describe_roadmap_run,
    resume_roadmap_run,
    start_roadmap_run,
    submit_roadmap_human_answers,
)
from orch.roadmap_state import DEFAULT_MAX_STAGE_ITERATIONS, DEFAULT_MAX_TOTAL_ITERATIONS, list_roadmap_runs
from orch.run_loader import load_run

router = APIRouter(prefix="/projects/{project_id}/roadmaps", tags=["roadmaps"])


def _resolve(project_id: str, registry: ProjectRegistry = Depends(get_registry)) -> ResolvedProject:
    return resolve_project(project_id, registry=registry)


def _with_enriched_pending_approval(detail: RoadmapRunDetail, orch_dir) -> RoadmapRunDetail:
    """Fill in `detail.pending_approval`'s display fields (action_type/
    targets/command_summary/reason) from the referenced run's own
    `ApprovalRequest`, when a pending approval exists. Best-effort: an
    unreadable/missing run leaves the bare `run_id`/`approval_id` pair
    `describe_roadmap_run` already found, rather than failing the whole
    response over a display-only enrichment.
    """
    if detail.pending_approval is None:
        return detail
    try:
        run = load_run(orch_dir, detail.pending_approval.run_id)
    except OrchError:
        return detail
    enriched = pending_approval_from_run(
        run, run_id=detail.pending_approval.run_id, approval_id=detail.pending_approval.approval_id
    )
    return detail.model_copy(update={"pending_approval": enriched})


@router.get("", response_model=list[RoadmapRunSummary])
def list_roadmaps(resolved: ResolvedProject = Depends(_resolve)) -> list[RoadmapRunSummary]:
    return [roadmap_run_summary_from_state(s) for s in list_roadmap_runs(resolved.loaded.orch_dir)]


@router.post("/start", response_model=RoadmapRunDetail)
def start_roadmap(body: StartRoadmapRequest, resolved: ResolvedProject = Depends(_resolve)) -> RoadmapRunDetail:
    """Thin call-through to `orch.roadmap_orchestrator.start_roadmap_run`,
    mirroring `orch roadmap start`'s exact call shape (manager/worker left
    as production defaults). `body.confirm_auto_reload_off` is REQUIRED on
    every call, exactly like `resume_roadmap`'s identical field -- never
    defaulted true, never persisted.

    Rejected with a clear 422 (not a traceback) when this project already
    has a roadmap run -- see `can_start_new_roadmap_run`'s docstring for
    why "start a second run" is out of scope for this milestone; a missing
    `.orch/roadmap.yaml` is also rejected here for the same clear-422
    reason, before ever calling into `start_roadmap_run` (which would
    otherwise raise a lower-level, less specific `OrchError`).
    """
    if not can_start_new_roadmap_run(resolved.loaded.root, resolved.loaded.orch_dir):
        raise unprocessable(
            code="RoadmapCannotBeStarted",
            message="This project cannot start a new roadmap run right now -- either '.orch/roadmap.yaml' is "
            "missing, or a roadmap run already exists for this project.",
        )
    state = start_roadmap_run(
        resolved.loaded.root,
        max_stage_iterations=body.max_stage_iterations or DEFAULT_MAX_STAGE_ITERATIONS,
        max_total_iterations=body.max_total_iterations or DEFAULT_MAX_TOTAL_ITERATIONS,
        human_auto_reload_confirmed_off=body.confirm_auto_reload_off,
    )
    view = describe_roadmap_run(resolved.loaded.root, state.roadmap_run_id)
    return _with_enriched_pending_approval(roadmap_run_detail(view), resolved.loaded.orch_dir)


@router.get("/{roadmap_run_id}", response_model=RoadmapRunDetail)
def get_roadmap(roadmap_run_id: str, resolved: ResolvedProject = Depends(_resolve)) -> RoadmapRunDetail:
    view = describe_roadmap_run(resolved.loaded.root, roadmap_run_id)
    return _with_enriched_pending_approval(roadmap_run_detail(view), resolved.loaded.orch_dir)


@router.post("/{roadmap_run_id}/answer", response_model=AnswerResponse)
def answer_roadmap(
    roadmap_run_id: str, body: AnswerRequest, resolved: ResolvedProject = Depends(_resolve)
) -> AnswerResponse:
    """Pure state recording -- see `orch.roadmap_orchestrator.submit_roadmap_human_answers`'s
    own docstring: this NEVER drives the orchestration loop. The frontend
    must call the separate `resume` endpoint afterward, exactly like `orch
    roadmap answer` followed by `orch roadmap resume` on the CLI.
    """
    outcome = submit_roadmap_human_answers(resolved.loaded.root, roadmap_run_id, body.answers)
    if not outcome.recorded:
        raise unprocessable(code="AnswerNotRecorded", message=outcome.message)
    return AnswerResponse(recorded=outcome.recorded, message=outcome.message)


@router.post("/{roadmap_run_id}/resume", response_model=RoadmapRunDetail)
def resume_roadmap(
    roadmap_run_id: str, body: ResumeRequest, resolved: ResolvedProject = Depends(_resolve)
) -> RoadmapRunDetail:
    """`body.confirm_auto_reload_off` is REQUIRED on every call (see
    `orch.api.schemas.ResumeRequest` -- Pydantic itself 422s a request
    missing it) and is passed straight through as
    `human_auto_reload_confirmed_off`, exactly like `orch roadmap resume
    --confirm-auto-reload-off` -- never defaulted true, never persisted,
    never inferred from a prior request. See
    `orch.roadmap_orchestrator.resume_roadmap_run`'s own docstring for why
    this must be re-supplied every single call.
    """
    resume_roadmap_run(
        resolved.loaded.root,
        roadmap_run_id,
        human_auto_reload_confirmed_off=body.confirm_auto_reload_off,
        max_total_iterations_override=body.max_total_iterations,
    )
    view = describe_roadmap_run(resolved.loaded.root, roadmap_run_id)
    return _with_enriched_pending_approval(roadmap_run_detail(view), resolved.loaded.orch_dir)

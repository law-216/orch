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
    roadmap_run_detail,
    roadmap_run_summary_from_state,
)
from orch.project_registry import ProjectRegistry
from orch.roadmap_orchestrator import describe_roadmap_run, resume_roadmap_run, submit_roadmap_human_answers
from orch.roadmap_state import list_roadmap_runs

router = APIRouter(prefix="/projects/{project_id}/roadmaps", tags=["roadmaps"])


def _resolve(project_id: str, registry: ProjectRegistry = Depends(get_registry)) -> ResolvedProject:
    return resolve_project(project_id, registry=registry)


@router.get("", response_model=list[RoadmapRunSummary])
def list_roadmaps(resolved: ResolvedProject = Depends(_resolve)) -> list[RoadmapRunSummary]:
    return [roadmap_run_summary_from_state(s) for s in list_roadmap_runs(resolved.loaded.orch_dir)]


@router.get("/{roadmap_run_id}", response_model=RoadmapRunDetail)
def get_roadmap(roadmap_run_id: str, resolved: ResolvedProject = Depends(_resolve)) -> RoadmapRunDetail:
    view = describe_roadmap_run(resolved.loaded.root, roadmap_run_id)
    return roadmap_run_detail(view)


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
    return roadmap_run_detail(view)

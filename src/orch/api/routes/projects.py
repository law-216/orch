from __future__ import annotations

from fastapi import APIRouter, Depends

from orch.api.deps import ResolvedProject, get_registry, resolve_project
from orch.api.schemas import ProjectDetail, ProjectSummary, project_detail, project_summary, roadmap_run_summary_from_state
from orch.errors import OrchError
from orch.project_loader import load_initialized_project
from orch.project_registry import ProjectRegistry
from orch.project_status_view import derive_project_list_status
from orch.roadmap_loader import roadmap_yaml_path
from orch.roadmap_orchestrator import can_start_new_roadmap_run
from orch.roadmap_state import get_most_recent_roadmap_run, list_roadmap_runs

router = APIRouter(prefix="/projects", tags=["projects"])


def _resolve(project_id: str, registry: ProjectRegistry = Depends(get_registry)) -> ResolvedProject:
    return resolve_project(project_id, registry=registry)


@router.get("", response_model=list[ProjectSummary])
def list_projects(registry: ProjectRegistry = Depends(get_registry)) -> list[ProjectSummary]:
    summaries: list[ProjectSummary] = []
    for record in registry.list_projects():
        roadmap_summary = None
        can_start = False
        status = "no_roadmap"
        try:
            loaded = load_initialized_project(record.root)
            latest = get_most_recent_roadmap_run(loaded.orch_dir)
            if latest is not None:
                roadmap_summary = roadmap_run_summary_from_state(latest)
            can_start = can_start_new_roadmap_run(loaded.root, loaded.orch_dir)
            has_roadmap_yaml = roadmap_yaml_path(loaded.root).is_file()
            status = derive_project_list_status(has_roadmap_yaml=has_roadmap_yaml, latest_run=latest).value
        except OrchError:
            # A registered project can be moved/deleted/not-yet-initialized
            # without breaking the WHOLE list -- see
            # `tests/test_project_registry.py::test_moved_or_deleted_project_does_not_crash_loading`
            # for the same principle already established at the registry
            # layer; shown without roadmap info rather than omitted, so the
            # human still sees it's registered.
            pass
        summaries.append(
            project_summary(record, roadmap=roadmap_summary, can_start_roadmap=can_start, status=status)
        )
    return summaries


@router.get("/{project_id}", response_model=ProjectDetail)
def get_project(resolved: ResolvedProject = Depends(_resolve)) -> ProjectDetail:
    roadmaps = list_roadmap_runs(resolved.loaded.orch_dir)
    can_start = can_start_new_roadmap_run(resolved.loaded.root, resolved.loaded.orch_dir)
    return project_detail(resolved.record, resolved.loaded.profile, roadmaps, can_start_roadmap=can_start)

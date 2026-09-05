"""GUI-first project creation: filesystem browsing, new-directory creation,
and the durable project-initialization session (see
`orch.filesystem_browse_service`, `orch.project_directory_service`,
`orch.project_init_session_service`). Thin call-throughs only -- every
meaningful decision (path safety, init state transitions, provider/billing
safeguards) lives in those modules, never here.

Mounted at `/init` -- deliberately NOT nested under `/projects/{project_id}`,
since an init session is not yet a registered project (see
`orch.api.deps.resolve_project`, which requires `.orch/` to already exist).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from orch.api.deps import get_registry
from orch.api.schemas import (
    BrowseLocationSchema,
    BrowseResultSchema,
    DefaultLocationResponse,
    InitAnswerRequest,
    InitProfileEditRequest,
    InitSessionSchema,
    NewDirectoryRequest,
    NewDirectoryResponse,
    StartInitSessionRequest,
    browse_location_schema,
    browse_result_schema,
    init_session_schema,
    new_directory_response,
)
from orch.filesystem_browse_service import (
    HOME_LOCATION_ID,
    PROJECTS_LOCATION_ID,
    browse,
    list_browse_locations,
    resolve_location_path,
)
from orch.project_directory_service import create_project_directory
from orch.project_init_session_service import (
    begin_analysis,
    cancel_init_session,
    finalize_init_session,
    get_init_session,
    start_init_session,
    submit_answer,
    update_profile_draft,
)
from orch.project_registry import ProjectRegistry

router = APIRouter(prefix="/init", tags=["project-creation"])


@router.get("/locations", response_model=list[BrowseLocationSchema])
def get_locations() -> list[BrowseLocationSchema]:
    return [browse_location_schema(loc) for loc in list_browse_locations()]


@router.get("/browse", response_model=BrowseResultSchema)
def get_browse(location_id: str, relative_path: str = "") -> BrowseResultSchema:
    return browse_result_schema(browse(location_id, relative_path))


@router.get("/default-location", response_model=DefaultLocationResponse)
def get_default_location() -> DefaultLocationResponse:
    """Prefer the "Projects" location if it exists, else Home -- mirrors
    `orch.default_projects_location.resolve_default_projects_root`'s exact
    preference, expressed as a location/relative-path pair instead of an
    absolute path (never sent to the client -- see module docstring).
    """
    locations = list_browse_locations()
    if any(loc.location_id == PROJECTS_LOCATION_ID for loc in locations):
        return DefaultLocationResponse(location_id=PROJECTS_LOCATION_ID, relative_path="")
    return DefaultLocationResponse(location_id=HOME_LOCATION_ID, relative_path="")


@router.post("/new-directory", response_model=NewDirectoryResponse)
def post_new_directory(body: NewDirectoryRequest) -> NewDirectoryResponse:
    parent = resolve_location_path(body.parent_location_id, body.parent_relative_path)
    result = create_project_directory(parent, body.name, description=body.description)
    relative_path = "/".join(part for part in (body.parent_relative_path.strip("/"), body.name) if part)
    return new_directory_response(result, location_id=body.parent_location_id, relative_path=relative_path)


@router.post("/sessions", response_model=InitSessionSchema)
def post_init_session(
    body: StartInitSessionRequest, registry: ProjectRegistry = Depends(get_registry)
) -> InitSessionSchema:
    project_root = resolve_location_path(body.location_id, body.relative_path)
    session = start_init_session(project_root, creation_mode=body.creation_mode, registry=registry)
    return init_session_schema(session)


@router.get("/sessions/{session_id}", response_model=InitSessionSchema)
def get_session(session_id: str) -> InitSessionSchema:
    return init_session_schema(get_init_session(session_id))


@router.post("/sessions/{session_id}/analyze", response_model=InitSessionSchema)
def post_begin_analysis(session_id: str) -> InitSessionSchema:
    return init_session_schema(begin_analysis(session_id))


@router.post("/sessions/{session_id}/answer", response_model=InitSessionSchema)
def post_answer(session_id: str, body: InitAnswerRequest) -> InitSessionSchema:
    return init_session_schema(submit_answer(session_id, answer=body.answer, skipped=body.skipped))


@router.patch("/sessions/{session_id}/profile", response_model=InitSessionSchema)
def patch_profile(session_id: str, body: InitProfileEditRequest) -> InitSessionSchema:
    edits = body.model_dump(exclude_unset=True)
    return init_session_schema(update_profile_draft(session_id, edits))


@router.post("/sessions/{session_id}/finalize", response_model=InitSessionSchema)
def post_finalize(session_id: str, registry: ProjectRegistry = Depends(get_registry)) -> InitSessionSchema:
    return init_session_schema(finalize_init_session(session_id, registry=registry))


@router.post("/sessions/{session_id}/cancel", response_model=InitSessionSchema)
def post_cancel(session_id: str) -> InitSessionSchema:
    return init_session_schema(cancel_init_session(session_id))

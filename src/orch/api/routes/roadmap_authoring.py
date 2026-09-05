"""GUI roadmap authoring: validate and save a human-authored `.orch/roadmap.yaml`
(see `orch.roadmap_model.validate_roadmap_definition`,
`orch.roadmap_write_service.save_roadmap_definition`).

Mounted at `/projects/{project_id}/roadmap` -- deliberately SINGULAR and
distinct from the existing `/projects/{project_id}/roadmaps` prefix (see
`orch.api.routes.roadmaps`), which already has a `GET /{roadmap_run_id}`
route that would otherwise greedily match a sibling `/draft` path segment
as a run ID.
"""

from __future__ import annotations

import yaml
from fastapi import APIRouter, Depends

from orch.api.deps import ResolvedProject, get_registry, resolve_project
from orch.api.schemas import (
    RoadmapDraftStatusSchema,
    RoadmapFieldErrorSchema,
    RoadmapSaveRequest,
    RoadmapValidationSchema,
    roadmap_definition_schema,
    roadmap_validation_schema,
)
from orch.errors import OrchError
from orch.project_registry import ProjectRegistry
from orch.roadmap_loader import load_roadmap_definition, roadmap_yaml_path
from orch.roadmap_model import validate_roadmap_definition
from orch.roadmap_state import list_roadmap_runs
from orch.roadmap_write_service import save_roadmap_definition

router = APIRouter(prefix="/projects/{project_id}/roadmap", tags=["roadmap-authoring"])


def _resolve(project_id: str, registry: ProjectRegistry = Depends(get_registry)) -> ResolvedProject:
    return resolve_project(project_id, registry=registry)


def _resolve_payload(body: RoadmapSaveRequest) -> tuple[object, RoadmapValidationSchema | None]:
    """Resolve the raw roadmap payload from either `roadmap` (already
    JSON, from the guided builder) or `roadmap_yaml` (raw text, from the
    GUI's advanced YAML editing mode) -- exactly one is expected. Unparsable
    YAML is surfaced as a normal structured validation error (never a raw
    500/422), consistent with `orch.roadmap_model.validate_roadmap_definition`'s
    own "collect problems as data" posture.
    """
    if body.roadmap_yaml is not None:
        try:
            return yaml.safe_load(body.roadmap_yaml), None
        except yaml.YAMLError as exc:
            return None, RoadmapValidationSchema(
                ok=False,
                definition=None,
                errors=(RoadmapFieldErrorSchema(path="", message=f"Invalid YAML: {exc}", code="invalid_yaml"),),
            )
    return body.roadmap, None


@router.get("/draft", response_model=RoadmapDraftStatusSchema)
def get_roadmap_draft(resolved: ResolvedProject = Depends(_resolve)) -> RoadmapDraftStatusSchema:
    path = roadmap_yaml_path(resolved.loaded.root)
    has_run = bool(list_roadmap_runs(resolved.loaded.orch_dir))

    if not path.is_file():
        return RoadmapDraftStatusSchema(exists=False, definition=None, can_save=not has_run)

    try:
        definition = load_roadmap_definition(resolved.loaded.root)
    except OrchError:
        return RoadmapDraftStatusSchema(exists=True, definition=None, can_save=False)
    return RoadmapDraftStatusSchema(exists=True, definition=roadmap_definition_schema(definition), can_save=False)


@router.post("/validate", response_model=RoadmapValidationSchema)
def post_validate_roadmap(
    body: RoadmapSaveRequest, resolved: ResolvedProject = Depends(_resolve)
) -> RoadmapValidationSchema:
    payload, error = _resolve_payload(body)
    if error is not None:
        return error
    return roadmap_validation_schema(validate_roadmap_definition(payload))


@router.post("/save", response_model=RoadmapValidationSchema)
def post_save_roadmap(
    body: RoadmapSaveRequest, resolved: ResolvedProject = Depends(_resolve)
) -> RoadmapValidationSchema:
    payload, error = _resolve_payload(body)
    if error is not None:
        return error
    return roadmap_validation_schema(save_roadmap_definition(resolved.loaded.root, payload))

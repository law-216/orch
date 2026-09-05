from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from orch.activity import DEFAULT_ACTIVITY_LIMIT, MAX_ACTIVITY_LIMIT, describe_global_activity
from orch.api.deps import get_registry
from orch.api.schemas import GlobalActivityEntrySchema, global_activity_entry
from orch.project_registry import ProjectRegistry

router = APIRouter(prefix="/activity", tags=["activity"])


@router.get("", response_model=list[GlobalActivityEntrySchema])
def list_activity(
    project_id: str | None = None,
    event_type: str | None = None,
    limit: int = Query(default=DEFAULT_ACTIVITY_LIMIT, ge=1, le=MAX_ACTIVITY_LIMIT),
    registry: ProjectRegistry = Depends(get_registry),
) -> list[GlobalActivityEntrySchema]:
    """Thin call-through to `orch.activity.describe_global_activity` -- see
    that function's own docstring for the "most recent run per project
    only" scope decision and the hard `limit` cap. An unknown `project_id`
    is not an error here (unlike `orch.api.deps.resolve_project`): it just
    yields an empty feed, since this is a cross-project, best-effort view,
    not a single-resource lookup.
    """
    entries = describe_global_activity(registry, project_id=project_id, event_type=event_type, limit=limit)
    return [global_activity_entry(e) for e in entries]

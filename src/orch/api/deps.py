"""Shared FastAPI dependency-injection helpers -- resolving OPAQUE IDs
(never raw filesystem paths) from a request into the loaded domain objects
routes actually need. See `orch.api`'s module docstring "CRITICAL" note.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.api.errors import not_found
from orch.errors import OrchError
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_registry import ProjectRegistry, RegisteredProject


@dataclass(frozen=True)
class ResolvedProject:
    """A registered project resolved by its stable `project_id`, plus the
    freshly loaded `.orch/project.yaml` state -- everything a route needs,
    with the filesystem root never having passed through the request.
    """

    record: RegisteredProject
    loaded: LoadedProject


def get_registry() -> ProjectRegistry:
    """The `ProjectRegistry` to use for this process -- a thin, injectable
    seam so tests can point at a temporary registry file (see
    `orch.api.app.create_app`'s `registry` parameter) without any global
    mutable state.
    """
    return ProjectRegistry()


def resolve_project(project_id: str, *, registry: ProjectRegistry) -> ResolvedProject:
    """Resolve `project_id` (an opaque registry ID -- see
    `orch.project_registry.RegisteredProject.project_id`) to a
    `ResolvedProject`. Raises a 404 (envelope-shaped, see
    `orch.api.errors.not_found`) if no such project is registered, or lets
    a genuine `OrchError` (e.g. `ProjectNotInitializedError` if the
    registered root no longer has a valid `.orch/`) propagate to the
    generic `orch_error_handler`.
    """
    record = registry.find_by_id(project_id)
    if record is None:
        raise not_found(code="ProjectNotFound", message=f"No registered project with id '{project_id}'.")
    loaded = load_initialized_project(record.root)
    return ResolvedProject(record=record, loaded=loaded)

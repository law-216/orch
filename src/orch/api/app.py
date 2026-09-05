"""FastAPI app factory for Orch's local web dashboard API -- see
`orch.api`'s module docstring. Pure API app, no static frontend serving
here (see `orch.ui_server.create_app`, which wraps THIS app and adds the
built frontend + local-serving concerns on top).
"""

from __future__ import annotations

from fastapi import FastAPI

from orch import __version__
from orch.api.deps import get_registry
from orch.api.errors import install_error_handlers
from orch.api.routes import activity, health, project_creation, projects, providers, roadmap_authoring, roadmaps, runs, settings
from orch.project_registry import ProjectRegistry

API_V1_PREFIX = "/api/v1"


def create_app(*, registry: ProjectRegistry | None = None) -> FastAPI:
    """Build the API-only FastAPI app.

    `registry`, when given, overrides `orch.api.deps.get_registry` for
    every route in this app -- the ONE seam tests use to point at a
    temporary registry file instead of the real
    `%LOCALAPPDATA%\\Orch\\projects.json` (mirrors `tests/test_cli.py`'s
    `ORCH_HOME` env-var redirection, just expressed as FastAPI dependency
    injection instead). Production callers (`orch.ui_server`) never pass
    this, so `get_registry()`'s own default (the real, current-process
    registry) is used.
    """
    app = FastAPI(title="Orch", version=__version__, docs_url=f"{API_V1_PREFIX}/docs", openapi_url=f"{API_V1_PREFIX}/openapi.json")

    install_error_handlers(app)

    if registry is not None:
        app.dependency_overrides[get_registry] = lambda: registry

    app.include_router(health.router, prefix=API_V1_PREFIX)
    app.include_router(projects.router, prefix=API_V1_PREFIX)
    app.include_router(roadmaps.router, prefix=API_V1_PREFIX)
    app.include_router(roadmap_authoring.router, prefix=API_V1_PREFIX)
    app.include_router(runs.router, prefix=API_V1_PREFIX)
    app.include_router(activity.router, prefix=API_V1_PREFIX)
    app.include_router(providers.router, prefix=API_V1_PREFIX)
    app.include_router(settings.router, prefix=API_V1_PREFIX)
    app.include_router(project_creation.router, prefix=API_V1_PREFIX)

    return app

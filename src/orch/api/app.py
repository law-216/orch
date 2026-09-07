"""FastAPI app factory for Orch's local web dashboard API -- see
`orch.api`'s module docstring. Pure API app, no static frontend serving
here (see `orch.ui_server.create_app`, which wraps THIS app and adds the
built frontend + local-serving concerns on top).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI

from orch import __version__
from orch.api.deps import get_credential_store, get_registry, get_update_orch_home, get_update_source, get_user_settings_path
from orch.api.errors import install_error_handlers
from orch.api.routes import activity, health, project_creation, projects, providers, roadmap_authoring, roadmaps, runs, settings, system, updates
from orch.credentials import CredentialStore
from orch.project_registry import ProjectRegistry

if TYPE_CHECKING:
    from orch.updater.source import UpdateSource

API_V1_PREFIX = "/api/v1"


def create_app(
    *,
    registry: ProjectRegistry | None = None,
    credential_store: CredentialStore | None = None,
    user_settings_path: Path | str | None = None,
    update_source: "UpdateSource | None" = None,
    orch_home: Path | str | None = None,
) -> FastAPI:
    """Build the API-only FastAPI app.

    `registry`, when given, overrides `orch.api.deps.get_registry` for
    every route in this app -- the ONE seam tests use to point at a
    temporary registry file instead of the real
    `%LOCALAPPDATA%\\Orch\\projects.json` (mirrors `tests/test_cli.py`'s
    `ORCH_HOME` env-var redirection, just expressed as FastAPI dependency
    injection instead). Production callers (`orch.ui_server`) never pass
    this, so `get_registry()`'s own default (the real, current-process
    registry) is used.

    `credential_store`/`user_settings_path` (Phase 4A M6) are the identical
    pattern for the two other pieces of per-process state provider
    mutation routes touch: an injected `credential_store` (typically an
    `InMemoryCredentialStore`) means no automated test ever touches a real
    OS credential backend; an injected `user_settings_path` means no test
    ever touches the real `default_user_settings_path()`. Both default to
    `None` (production behavior, unchanged).

    `update_source`/`orch_home` (Phase 4B M8) are the identical pattern for
    the updater: an injected `update_source` (typically a local test-fixture
    `UpdateSource`) means no automated test ever constructs a real
    `HttpsUpdateSource`; an injected `orch_home` means no test ever touches
    a developer's real `%LOCALAPPDATA%\\Orch` for update preferences/state/
    staging. Both default to `None` (production behavior, unchanged).
    """
    app = FastAPI(title="Orch", version=__version__, docs_url=f"{API_V1_PREFIX}/docs", openapi_url=f"{API_V1_PREFIX}/openapi.json")

    install_error_handlers(app)

    if registry is not None:
        app.dependency_overrides[get_registry] = lambda: registry
    if credential_store is not None:
        app.dependency_overrides[get_credential_store] = lambda: credential_store
    if user_settings_path is not None:
        resolved_user_settings_path = Path(user_settings_path)
        app.dependency_overrides[get_user_settings_path] = lambda: resolved_user_settings_path
    if update_source is not None:
        app.dependency_overrides[get_update_source] = lambda: update_source
    if orch_home is not None:
        resolved_orch_home = Path(orch_home)
        app.dependency_overrides[get_update_orch_home] = lambda: resolved_orch_home

    app.include_router(health.router, prefix=API_V1_PREFIX)
    app.include_router(projects.router, prefix=API_V1_PREFIX)
    app.include_router(roadmaps.router, prefix=API_V1_PREFIX)
    app.include_router(roadmap_authoring.router, prefix=API_V1_PREFIX)
    app.include_router(runs.router, prefix=API_V1_PREFIX)
    app.include_router(activity.router, prefix=API_V1_PREFIX)
    app.include_router(providers.router, prefix=API_V1_PREFIX)
    app.include_router(providers.billing_router, prefix=API_V1_PREFIX)
    app.include_router(settings.router, prefix=API_V1_PREFIX)
    app.include_router(project_creation.router, prefix=API_V1_PREFIX)
    app.include_router(system.router, prefix=API_V1_PREFIX)
    app.include_router(updates.router, prefix=API_V1_PREFIX)

    return app

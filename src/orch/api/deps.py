"""Shared FastAPI dependency-injection helpers -- resolving OPAQUE IDs
(never raw filesystem paths) from a request into the loaded domain objects
routes actually need. See `orch.api`'s module docstring "CRITICAL" note.

Also home to Phase 4A M6's local-trust-boundary dependencies
(`require_loopback_client`/`require_trusted_origin`/
`require_json_content_type`/`require_no_active_run`) -- applied ONLY to
provider/credential/billing MUTATION routes (see
`orch.api.routes.providers`), never to read-only routes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, Request

from orch.active_run_guard import ActiveRunGuardState, check_active_run_guard
from orch.api.errors import conflict, forbidden, not_found
from orch.config import OrchConfig, default_user_settings_path, load_config
from orch.credentials import CredentialStore, create_default_credential_store
from orch.errors import OrchError
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_registry import ProjectRegistry, RegisteredProject
from orch.ui_server import DEFAULT_HOST, DEFAULT_PORT, is_loopback_host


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


def get_user_settings_path() -> Path:
    """The trusted user-local provider/billing overlay path this process
    reads/writes (Phase 4A M6) -- a thin, injectable seam so tests point
    at a temporary file (see `orch.api.app.create_app`'s
    `user_settings_path` parameter) instead of the real
    `default_user_settings_path()`, mirroring `get_registry` exactly.
    """
    return default_user_settings_path()


def get_credential_store() -> CredentialStore:
    """The `CredentialStore` this process uses for provider API credentials
    -- a thin, injectable seam so tests use an `InMemoryCredentialStore`
    (see `orch.api.app.create_app`'s `credential_store` parameter) instead
    of ever touching a real OS credential backend, mirroring `get_registry`
    exactly.
    """
    return create_default_credential_store()


def get_resolved_config(user_settings_path: Path = Depends(get_user_settings_path)) -> OrchConfig:
    """The base/repo config merged with the trusted user-local overlay at
    `user_settings_path` -- the SAME merge every mutation route's
    underlying `orch.provider_settings_service` call performs, used here so
    the read-only `GET /providers` route reflects the identical resolved
    state without a second, differently-wired resolution path.
    """
    return load_config(user_settings_path=user_settings_path)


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


# ---------------------------------------------------------------------------
# Phase 4A M6 -- local trust boundary for provider/credential/billing
# mutation routes. Each dependency below checks exactly ONE thing and
# raises a fixed, non-secret-bearing HTTP error; routes compose them (see
# `orch.api.routes.providers`) rather than one dependency doing everything,
# so each protection is independently testable.
# ---------------------------------------------------------------------------


def require_loopback_client(request: Request) -> None:
    """The ACTUAL TCP peer of this request must be loopback -- independent
    of what host `uvicorn` was bound to. This is what keeps credential/
    billing/role mutation unreachable from the LAN even when `orch ui
    --unsafe-allow-remote` has exposed the rest of the read-only dashboard:
    that flag only changes `uvicorn.run`'s bind address (see
    `orch.cli._cmd_ui`), never this per-request check. Reuses
    `orch.ui_server.is_loopback_host` -- the SAME function that already
    gates the bind address -- as the one source of truth for "loopback",
    rather than a second, independently-drifting notion of it.
    """
    client = request.client
    host = client.host if client is not None else ""
    if not is_loopback_host(host):
        raise forbidden(
            code="RemoteClientRejected",
            message="This action is only available from the local machine running Orch.",
        )


def require_trusted_origin(request: Request) -> None:
    """A browser `Origin` header, when present, must resolve to a loopback
    host on the SAME port this request actually arrived on -- never
    compared against the server's raw bind argument (which could be
    `0.0.0.0` or a LAN address under `--unsafe-allow-remote`; a bind value
    is never itself a valid Origin). Absent `Origin` (curl, pytest
    `TestClient`, `orch doctor`, or any other non-browser client) is
    allowed -- only a browser's cross-origin `fetch`/form submission ever
    sets this header for a same-site request differently than the page's
    own origin, so its presence is itself meaningful.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return
    parsed = urlsplit(origin)
    if parsed.scheme != "http" or not parsed.hostname or not is_loopback_host(parsed.hostname):
        raise forbidden(
            code="UntrustedOrigin",
            message="This action is only available from Orch's own local web UI.",
        )
    request_port = request.url.port or getattr(request.app.state, "orch_port", DEFAULT_PORT)
    if parsed.port != request_port:
        raise forbidden(
            code="UntrustedOrigin",
            message="This action is only available from Orch's own local web UI.",
        )


_JSON_CONTENT_TYPE_PREFIX = "application/json"


def require_json_content_type(request: Request) -> None:
    """The request's `Content-Type` must literally start with
    `application/json`. Starlette's own `Request.json()` parses the body
    regardless of `Content-Type` (it does not check the header at all),
    which would otherwise let a cross-site page send a JSON-shaped body as
    a `text/plain` "simple" request -- a form/`fetch` shape that never
    triggers a CORS preflight and so is delivered to this server without
    `require_trusted_origin` ever seeing a mismatched `Origin` (no
    preflight means no Origin-checked round-trip before the browser sends
    the real request body). Requiring the real header closes that gap.
    """
    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != _JSON_CONTENT_TYPE_PREFIX:
        raise forbidden(
            code="UnsupportedContentType",
            message="This action requires a JSON request body ('Content-Type: application/json').",
        )


def require_no_active_run(registry: ProjectRegistry = Depends(get_registry)) -> None:
    """No registered project may have a genuinely active orchestration --
    see `orch.active_run_guard` for the live/stale/ambiguous distinction.
    A stale (crashed-owner) lock never blocks this; an unreadable lock
    fails closed with a distinct, truthful recovery message rather than
    the "something is running" message a live run gets.
    """
    result = check_active_run_guard(registry)
    if result.state == ActiveRunGuardState.ACTIVE:
        raise conflict(code="ActiveOrchestrationInProgress", message=result.reason or "An orchestration is currently running.")
    if result.state == ActiveRunGuardState.AMBIGUOUS:
        raise conflict(code="ActiveRunStateAmbiguous", message=result.reason or "Could not confirm project orchestration state.")

"""Maps Orch's existing `orch.errors.OrchError` hierarchy to a single,
consistent JSON error envelope -- see `orch.api`'s module docstring.

CRITICAL: this module never invents a new error taxonomy. `code` is always
the raised exception's own class name (already a stable, descriptive
identifier throughout `orch.errors`); `message` is always `str(exc)` (the
same text the CLI already prints via its own `except OrchError as exc:`
pattern -- see e.g. `orch.cli._cmd_roadmap_resume`). Nothing here leaks a
raw traceback, environment variable, or secret to the browser: an
uncaught, non-`OrchError` exception is left to FastAPI's own default
500 handler (logged server-side only, never rendered with detail to the
client).
"""

from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from orch.errors import OrchError

# A generic, ordered classification by EXCEPTION CLASS NAME SUFFIX, not an
# exhaustive per-class table -- `orch.errors` already names every exception
# descriptively and consistently (`*NotFoundError`, `*ClaimHeldError`,
# `*CorruptionError`, ...), so matching on those suffixes stays correct
# automatically as new `OrchError` subclasses are added elsewhere in the
# domain layer, without this module needing to enumerate every one by hand.
_SUFFIX_STATUS_RULES: tuple[tuple[str, int], ...] = (
    ("NotFoundError", 404),
    ("ClaimHeldError", 409),
    ("AlreadyInitializedError", 409),
    ("AlreadyDecidedError", 409),
    ("AlreadyExistsError", 409),
    ("ConflictError", 409),
    ("FingerprintMismatchError", 409),
    ("OwnershipError", 409),
    ("CorruptionError", 500),
    ("WriteError", 500),
)

_DEFAULT_STATUS = 400


def status_code_for(exc: OrchError) -> int:
    """The HTTP status code this domain exception should map to -- see
    module docstring. Falls back to 400 (a request that could not be
    completed as asked) for anything not matched by a known suffix.
    """
    name = type(exc).__name__
    for suffix, status in _SUFFIX_STATUS_RULES:
        if name.endswith(suffix):
            return status
    return _DEFAULT_STATUS


def error_envelope(*, code: str, message: str, details: object = None) -> dict:
    """The one JSON error shape every error response in this API uses --
    see `orch.api`'s module docstring. `details` must already be
    JSON-safe (a plain dict/list/str/number/None) when given; callers
    NEVER pass a raw exception, dataclass, or traceback here.
    """
    return {"error": {"code": code, "message": message, "details": details}}


async def orch_error_handler(request: Request, exc: OrchError) -> JSONResponse:
    return JSONResponse(
        status_code=status_code_for(exc),
        content=error_envelope(code=type(exc).__name__, message=str(exc)),
    )


def not_found(*, code: str, message: str) -> HTTPException:
    """Build a 404 whose body is the SAME envelope shape every other error
    in this API uses -- see `http_exception_handler` below, which is what
    makes that consistent (FastAPI's own default HTTPException handler
    would otherwise wrap `detail` a second time as `{"detail": ...}`).
    Used by `orch.api.deps` for "no such registered project_id"/"no such
    roadmap_run_id"/"no such run_id" -- API-layer resolution failures that
    have no corresponding `orch.errors.OrchError` (the registry/loader
    functions themselves just return `None` or raise their OWN
    `*NotFoundError`, which `orch_error_handler` above already covers).
    """
    return HTTPException(status_code=404, detail=error_envelope(code=code, message=message))


def unprocessable(*, code: str, message: str) -> HTTPException:
    """A 422 with the same envelope shape -- for a request that is
    well-formed JSON but violates an API-level precondition Pydantic's own
    validation can't express (e.g. a resume request missing the required
    billing-safeguard confirmation)."""
    return HTTPException(status_code=422, detail=error_envelope(code=code, message=message))


def forbidden(*, code: str, message: str) -> HTTPException:
    """A 403 with the same envelope shape -- for a request this API refuses
    to even attempt regardless of its content (e.g. Phase 4A M6's loopback-
    peer/trusted-origin checks on provider/credential/billing mutation
    routes). Never carries request-specific detail beyond a fixed,
    non-secret-bearing message."""
    return HTTPException(status_code=403, detail=error_envelope(code=code, message=message))


def conflict(*, code: str, message: str) -> HTTPException:
    """A 409 with the same envelope shape -- for a request that is
    individually valid but cannot proceed given Orch's current state (e.g.
    Phase 4A M6's active-run guard refusing a provider/billing mutation
    while a registered project has a genuinely active orchestration)."""
    return HTTPException(status_code=409, detail=error_envelope(code=code, message=message))


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Return `exc.detail` AS the response body (never re-wrapped in
    `{"detail": ...}`) -- every `HTTPException` raised anywhere in this
    API is required to already carry an envelope-shaped `detail` (see
    `not_found`/`unprocessable` above), so the response body is identical
    in shape whether an error came from a raised `OrchError`, a resolution
    failure, or a domain-level "refusal" a route decided to surface as an
    HTTP error.
    """
    body = exc.detail if isinstance(exc.detail, dict) and "error" in exc.detail else error_envelope(
        code="HTTPError", message=str(exc.detail)
    )
    return JSONResponse(status_code=exc.status_code, content=body)


def install_error_handlers(app) -> None:
    app.add_exception_handler(OrchError, orch_error_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)

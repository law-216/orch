"""Phase 4B M7 -- local Orch instance control: graceful shutdown.

TRUST BOUNDARY: identical to Phase 4A M6's provider/credential/billing
mutation routes -- `require_loopback_client`/`require_trusted_origin`/
`require_json_content_type` (see `orch.api.deps`), so `--unsafe-allow-
remote` never exposes this, and a malicious website cannot reach it
merely because a browser happens to be pointed at Orch. On TOP of that
shared boundary, this route also requires the caller to present the
CURRENT running instance's own random `control_id` (see
`orch.instance_lock`) -- set once at startup into `request.app.state` by
`orch.cli._cmd_ui`, compared with `secrets.compare_digest` (constant-time,
defense in depth for an already loopback-only check). A request that
gets everything else right but doesn't know this instance's own
locally-generated secret is still refused.

Setting `should_exit = True` on the tracked `uvicorn.Server` (see
`orch.ui_server`'s "DETERMINISTIC SERVER LIFETIME") is what makes
`orch stop` (see `orch.cli._cmd_stop`) a GRACEFUL local control path
rather than an unconditional OS-level process kill.
"""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, Request

from orch.api.deps import require_json_content_type, require_loopback_client, require_trusted_origin
from orch.api.errors import forbidden
from orch.api.schemas import ShutdownRequest, ShutdownResponse

router = APIRouter(prefix="/system", tags=["system"])

_MUTATION_DEPENDENCIES = [
    Depends(require_loopback_client),
    Depends(require_trusted_origin),
    Depends(require_json_content_type),
]


@router.post("/shutdown", response_model=ShutdownResponse, dependencies=_MUTATION_DEPENDENCIES)
def shutdown(body: ShutdownRequest, request: Request) -> ShutdownResponse:
    expected_id = getattr(request.app.state, "instance_control_id", None)
    server = getattr(request.app.state, "uvicorn_server", None)
    if not expected_id or server is None or not secrets.compare_digest(body.instance_id, expected_id):
        raise forbidden(
            code="InvalidInstanceId",
            message="This request does not match the currently running Orch instance.",
        )
    server.should_exit = True
    return ShutdownResponse(status="shutting_down")

from __future__ import annotations

from fastapi import APIRouter, Request

from orch.api.schemas import SettingsStatusSchema, settings_status_schema
from orch.dashboard_settings import describe_settings_status
from orch.ui_server import DEFAULT_HOST, DEFAULT_PORT

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("/status", response_model=SettingsStatusSchema)
def get_settings_status(request: Request) -> SettingsStatusSchema:
    """Thin call-through to `orch.dashboard_settings.describe_settings_status`.

    `host`/`port` come from `request.app.state.orch_host`/`orch_port`,
    threaded in by `orch.cli._cmd_ui` right after it binds the real
    server -- so this reflects the ACTUAL bound address, not just the
    module defaults. Falls back to `orch.ui_server`'s documented defaults
    when unset (e.g. a test hitting `create_app()` directly, with no
    `_cmd_ui` involved).
    """
    host = getattr(request.app.state, "orch_host", DEFAULT_HOST)
    port = getattr(request.app.state, "orch_port", DEFAULT_PORT)
    return settings_status_schema(describe_settings_status(host=host, port=port))

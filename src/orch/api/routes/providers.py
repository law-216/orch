from __future__ import annotations

from fastapi import APIRouter

from orch.api.schemas import ProviderConnectionStatusSchema, provider_connection_status_schema
from orch.provider_status import describe_provider_status

router = APIRouter(prefix="/providers", tags=["providers"])


@router.get("", response_model=list[ProviderConnectionStatusSchema])
def list_providers() -> list[ProviderConnectionStatusSchema]:
    """Thin call-through to `orch.provider_status.describe_provider_status`
    -- read-only account/auth checks only, never a model call. See that
    module's docstring.
    """
    return [provider_connection_status_schema(info) for info in describe_provider_status()]

"""Provider connection status (read-only) plus Phase 4A M6's provider
connection/credential/role/billing MUTATION routes.

MUTATION TRUST BOUNDARY: every mutation route below depends on
`require_loopback_client`, `require_trusted_origin`, `require_json_content_
type`, and `require_no_active_run` (see `orch.api.deps`) -- the read-only
`list_providers` below depends on none of them. `--unsafe-allow-remote`
(see `orch.cli._cmd_ui`) only changes what `uvicorn` binds to; it never
weakens `require_loopback_client`, which checks the actual TCP peer of
each individual request.

SECRET-BEARING REQUEST BOUNDARY: `set_credential` below does NOT declare a
Pydantic request-body model. FastAPI/Pydantic's own validation-error
payload includes an `"input"` key echoing the raw submitted value for any
field that fails validation -- including a wrong-TYPE submission, not just
a too-short one -- so no amount of tightening a `str` field's constraints
prevents a malformed credential submission from having its raw value
echoed back through the normal 422 path. Instead, `set_credential` reads
the raw body itself (bounded by `_MAX_CREDENTIAL_REQUEST_BYTES` BEFORE any
parsing is attempted), parses it manually, and returns exactly ONE fixed,
non-secret-bearing error for every possible malformed shape -- oversized,
non-JSON, wrong top-level type, wrong/extra keys, wrong-typed `api_key`,
empty/whitespace-only, or oversized `api_key`. The extracted string is
wrapped in `orch.credentials.SecretValue` immediately and never
re-serialized, logged, or included in any response after that point.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, Request

from orch.api.deps import (
    get_credential_store,
    get_resolved_config,
    get_user_settings_path,
    require_json_content_type,
    require_loopback_client,
    require_no_active_run,
    require_trusted_origin,
)
from orch.api.errors import not_found, unprocessable
from orch.api.schemas import (
    BillingMeteredApiRequest,
    BillingMeteredApiStatusSchema,
    CredentialRemoveRequest,
    CredentialStatusSchema,
    PrimaryWorkerAssignmentRequest,
    ProviderConnectionCreateRequest,
    ProviderConnectionCreatedSchema,
    ProviderConnectionStatusSchema,
    provider_connection_status_schema,
)
from orch.config import OrchConfig, load_config
from orch.credentials import CredentialStore, SecretValue
from orch.provider_settings_service import (
    ProviderConnectionNameInvalidError,
    assign_primary_worker,
    create_anthropic_api_connection,
    remove_credential,
    set_credential,
    set_provider_metered_api_enabled,
)
from orch.provider_status import describe_provider_status
from orch.providers.domain import ProviderConnectionType

router = APIRouter(prefix="/providers", tags=["providers"])
billing_router = APIRouter(prefix="/billing", tags=["providers"])

# Comfortably above any realistic provider API key (Anthropic keys today
# are on the order of 100-150 characters); bounded so an oversized body
# is rejected before this process ever attempts to hold it in memory as a
# Python string, let alone parse it as JSON.
_MAX_CREDENTIAL_REQUEST_BYTES = 32 * 1024  # 32 KiB
_MAX_API_KEY_LENGTH = 4096  # characters


def _malformed_credential_request() -> Exception:
    return unprocessable(
        code="MalformedCredentialRequest",
        message=(
            "Request body must be a JSON object of the exact shape {\"api_key\": \"...\"} with a "
            "non-empty, bounded string value. No other field is accepted."
        ),
    )


async def _extract_api_key(request: Request) -> str:
    """Bounded, manual extraction of the submitted API key -- see module
    docstring "SECRET-BEARING REQUEST BOUNDARY". Every failure raises the
    SAME fixed error; none of them ever includes the submitted body, the
    parsed value, or any parser exception text.
    """
    raw_body = await request.body()
    if len(raw_body) > _MAX_CREDENTIAL_REQUEST_BYTES:
        raise _malformed_credential_request()

    try:
        payload = json.loads(raw_body)
    except Exception:
        raise _malformed_credential_request() from None

    if not isinstance(payload, dict) or set(payload.keys()) != {"api_key"}:
        raise _malformed_credential_request()

    api_key = payload["api_key"]
    if not isinstance(api_key, str):
        raise _malformed_credential_request()
    if not api_key.strip():
        raise _malformed_credential_request()
    if len(api_key) > _MAX_API_KEY_LENGTH:
        raise _malformed_credential_request()

    return api_key


def _require_api_key_connection(connection_id: str, config: OrchConfig):
    connection = config.providers.connection_by_id(connection_id) if config.providers.connections else None
    if connection is None:
        raise not_found(code="ProviderConnectionNotFound", message=f"No configured provider connection '{connection_id}'.")
    if connection.connection_type != ProviderConnectionType.API_KEY:
        raise unprocessable(
            code="CredentialNotApplicable",
            message=f"Connection '{connection_id}' does not use a stored credential.",
        )
    return connection


@router.get("", response_model=list[ProviderConnectionStatusSchema])
def list_providers(
    config: OrchConfig = Depends(get_resolved_config),
    credential_store: CredentialStore = Depends(get_credential_store),
) -> list[ProviderConnectionStatusSchema]:
    """Thin call-through to `orch.provider_status.describe_provider_status`
    -- read-only account/auth checks only, never a model call. See that
    module's docstring. `config`/`credential_store` are the SAME injected
    values (see `orch.api.deps.get_resolved_config`/`get_credential_store`)
    every mutation route below reads/writes, so this reflects identical
    state in tests as in production.
    """
    return [
        provider_connection_status_schema(info)
        for info in describe_provider_status(config=config, credential_store=credential_store)
    ]


_MUTATION_DEPENDENCIES = [
    Depends(require_loopback_client),
    Depends(require_trusted_origin),
    Depends(require_json_content_type),
    Depends(require_no_active_run),
]


@router.post("/connections", response_model=ProviderConnectionCreatedSchema, dependencies=_MUTATION_DEPENDENCIES)
def create_connection(
    body: ProviderConnectionCreateRequest,
    user_settings_path: Path = Depends(get_user_settings_path),
) -> ProviderConnectionCreatedSchema:
    """Declare a new Anthropic+API_KEY provider connection from a
    customer-friendly name -- no credential, no role assignment yet. Thin
    call-through to `orch.provider_settings_service.create_anthropic_api_
    connection`, which materializes the complete, validated connection/role
    topology pair -- see that module's "TOPOLOGY MATERIALIZATION".
    """
    try:
        connection = create_anthropic_api_connection(body.name, user_settings_path=user_settings_path)
    except ProviderConnectionNameInvalidError as exc:
        raise unprocessable(code="ProviderConnectionNameInvalid", message=str(exc)) from None
    return ProviderConnectionCreatedSchema(connection_id=connection.id)


@router.put("/connections/{connection_id}/credential", response_model=CredentialStatusSchema, dependencies=_MUTATION_DEPENDENCIES)
async def put_credential(
    connection_id: str,
    request: Request,
    config: OrchConfig = Depends(get_resolved_config),
    credential_store: CredentialStore = Depends(get_credential_store),
) -> CredentialStatusSchema:
    """Set (or replace) `connection_id`'s credential. The previous value,
    if any, is never read back -- `orch.credentials.CredentialStore.set`
    unconditionally overwrites. See module docstring "SECRET-BEARING
    REQUEST BOUNDARY" for why this route does not use a Pydantic body
    model.
    """
    _require_api_key_connection(connection_id, config)
    api_key = await _extract_api_key(request)
    set_credential(connection_id, SecretValue(api_key), credential_store=credential_store)
    return CredentialStatusSchema(configured=True)


@router.delete("/connections/{connection_id}/credential", response_model=CredentialStatusSchema, dependencies=_MUTATION_DEPENDENCIES)
def delete_credential(
    connection_id: str,
    body: CredentialRemoveRequest,
    config: OrchConfig = Depends(get_resolved_config),
    credential_store: CredentialStore = Depends(get_credential_store),
) -> CredentialStatusSchema:
    """Clear `connection_id`'s credential -- requires `confirm: true`
    (never defaulted, never inferred) on every call, exactly like
    `ResumeRequest.confirm_auto_reload_off`. Only this ONE connection's
    credential is affected -- see `orch.credentials.CredentialStore.clear`'s
    per-`provider_ref` isolation; the connection declaration and any role
    assignment survive untouched.
    """
    _require_api_key_connection(connection_id, config)
    if not body.confirm:
        raise unprocessable(
            code="CredentialRemovalNotConfirmed",
            message="Removing a credential requires explicit confirmation ('confirm': true).",
        )
    remove_credential(connection_id, credential_store=credential_store)
    return CredentialStatusSchema(configured=False)


@router.put("/roles/primary-worker", dependencies=_MUTATION_DEPENDENCIES)
def put_primary_worker(
    body: PrimaryWorkerAssignmentRequest,
    user_settings_path: Path = Depends(get_user_settings_path),
) -> ProviderConnectionCreatedSchema:
    """Reassign `providers.roles.primary_worker` to `body.connection_id` --
    requires `confirm: true` on every call (changing the primary worker is
    consequential to which provider Orch actually spends usage on -- see
    this milestone's "ROLE CHANGE SAFETY"). Server-side capability
    validation (Anthropic API is primary-worker-only; an unknown connection
    id is rejected) happens inside `orch.config`'s own parsing, reached via
    `orch.provider_settings_service.assign_primary_worker` -- frontend
    restrictions are UX only, never the actual security boundary. Never
    starts an orchestration.
    """
    if not body.confirm:
        raise unprocessable(
            code="RoleChangeNotConfirmed",
            message="Changing the Primary Worker requires explicit confirmation ('confirm': true).",
        )
    assign_primary_worker(body.connection_id, user_settings_path=user_settings_path)
    return ProviderConnectionCreatedSchema(connection_id=body.connection_id)


@billing_router.put("/provider-metered-api", response_model=BillingMeteredApiStatusSchema, dependencies=_MUTATION_DEPENDENCIES)
def put_provider_metered_api(
    body: BillingMeteredApiRequest,
    user_settings_path: Path = Depends(get_user_settings_path),
) -> BillingMeteredApiStatusSchema:
    """Hard-set the metered-API billing authorization pair -- see
    `orch.provider_settings_service.set_provider_metered_api_enabled`'s
    "BILLING" docstring: enabling writes `subscription_only=False,
    provider_metered_api_enabled=True`; disabling writes the exact
    opposite pair, regardless of what the base/repo config says
    underneath. `allow_paid_fallback` is never read or written here.
    Enabling requires `confirm: true` (explicit human consent to provider-
    metered charges -- never inferred); disabling does not need the same
    consent (it can only ever reduce authorization).
    """
    if body.enabled and not body.confirm:
        raise unprocessable(
            code="MeteredApiEnableNotConfirmed",
            message="Enabling provider-metered API usage requires explicit confirmation ('confirm': true).",
        )
    set_provider_metered_api_enabled(body.enabled, user_settings_path=user_settings_path)
    config = load_config(user_settings_path=user_settings_path)
    return BillingMeteredApiStatusSchema(
        subscription_only=config.billing.subscription_only,
        provider_metered_api_enabled=config.billing.provider_metered_api_enabled,
    )

"""Phase 4A M6 mutation domain layer for provider connections, credentials,
role assignment, and metered-API billing authorization.

Kept as its OWN module (not inline in `orch.api.routes.providers`) so every
API route stays a thin call-through, exactly like `orch.executor.approve_run`/
`reject_run` are for the runs routes -- this module makes every consequential
decision; the API layer only resolves HTTP concerns (loopback/origin/JSON
checks, request/response shape, status codes).

CREDENTIAL SECRECY: this module never logs, returns, or re-serializes a
credential value -- `set_credential`/`remove_credential` take/produce only
`orch.credentials.SecretValue`/booleans. It is NOT where the HTTP request
body is parsed (see `orch.api.routes.providers`' "SECRET-BEARING REQUEST
BOUNDARY" for why that parsing happens even earlier, before a `SecretValue`
is constructed).

TOPOLOGY MATERIALIZATION: `create_anthropic_api_connection`/
`assign_primary_worker` both follow the SAME rule -- read the CURRENT fully
resolved `connections`/`roles` (base config merged with whatever overlay
already exists), copy+modify that COMPLETE pair, validate it as a whole,
and write both fields back together. Once any topology mutation has
happened once, the user-local overlay's `connections`/`roles` are what the
next mutation reads as "current" (via `load_config`, which always merges
the overlay back in) -- never re-derived from the repo/base layer again.
This is what makes user-local provider topology authoritative once
customized (see `orch.config`'s module docstring).

BILLING: `set_provider_metered_api_enabled` always writes a HARD, absolute
pair (`subscription_only`/`provider_metered_api_enabled` both explicitly
`True` or both explicitly `False`) -- never removes overlay keys to "fall
back" to the base layer. See `orch.config.UserProviderOverlay`'s docstring
and this milestone's "DISABLE MUST ACTUALLY DISABLE" requirement: a repo/
base config that happens to already authorize metered usage must never
survive a GUI "Disable" click.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from orch.config import (
    ProviderConnectionConfig,
    ProviderRoleAssignments,
    UserProviderOverlay,
    default_user_settings_path,
    load_config,
    load_user_provider_overlay,
    save_user_provider_overlay,
)
from orch.credentials import CredentialStore, SecretValue, create_default_credential_store
from orch.errors import OrchError
from orch.providers.domain import ProviderConnectionType, ProviderVendor

_ANTHROPIC_API_ID_PREFIX = "anthropic-api"
_SLUG_COLLAPSE_PATTERN = re.compile(r"[^a-z0-9]+")


class ProviderConnectionNameInvalidError(OrchError):
    """A connection name could not be turned into any valid connection id
    (e.g. empty, or entirely punctuation/whitespace/non-ASCII symbols)."""


def _resolve_overlay_path(user_settings_path: Path | str | None) -> Path:
    return Path(user_settings_path) if user_settings_path is not None else default_user_settings_path()


def _resolved_config(*, base_config_path: Path | str | None, user_settings_path: Path | str | None):
    return load_config(base_config_path, user_settings_path=_resolve_overlay_path(user_settings_path))


def slugify_connection_name(name: str) -> str:
    """Turn a customer-friendly name (e.g. "Work Anthropic") into a
    lowercase, kebab-case slug matching `orch.config`'s connection-id
    pattern. Raises `ProviderConnectionNameInvalidError` if nothing
    alphanumeric survives (never silently produces an empty/invalid id)."""
    lowered = name.strip().lower()
    collapsed = _SLUG_COLLAPSE_PATTERN.sub("-", lowered).strip("-")
    if not collapsed:
        raise ProviderConnectionNameInvalidError(
            "Connection name must contain at least one letter or digit."
        )
    return collapsed


def derive_anthropic_api_connection_id(name: str, *, existing_ids: frozenset[str]) -> str:
    """Deterministically derive a connection id for a new Anthropic+API_KEY
    connection from a user-friendly `name`, e.g. "Work Anthropic" ->
    "anthropic-api-work". Collisions are resolved by appending `-2`, `-3`,
    ... -- never silently overwriting an existing connection id."""
    slug = slugify_connection_name(name)
    base_id = f"{_ANTHROPIC_API_ID_PREFIX}-{slug}"
    if base_id not in existing_ids:
        return base_id
    suffix = 2
    while f"{base_id}-{suffix}" in existing_ids:
        suffix += 1
    return f"{base_id}-{suffix}"


def create_anthropic_api_connection(
    name: str,
    *,
    base_config_path: Path | str | None = None,
    user_settings_path: Path | str | None = None,
) -> ProviderConnectionConfig:
    """Declare a new Anthropic+API_KEY connection (no role assignment, no
    credential) -- see module docstring "TOPOLOGY MATERIALIZATION"."""
    overlay_path = _resolve_overlay_path(user_settings_path)
    current = _resolved_config(base_config_path=base_config_path, user_settings_path=overlay_path)
    existing_connections = current.providers.connections or ()
    existing_ids = frozenset(c.id for c in existing_connections)

    connection_id = derive_anthropic_api_connection_id(name, existing_ids=existing_ids)
    new_connection = ProviderConnectionConfig(
        id=connection_id, vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.API_KEY
    )
    new_connections = tuple(existing_connections) + (new_connection,)
    roles = current.providers.roles
    assert roles is not None  # `_derive_connections_and_roles_from_legacy` guarantees this for every real config

    existing_overlay = load_user_provider_overlay(overlay_path)
    updated_overlay = replace(existing_overlay, connections=new_connections, roles=roles)
    save_user_provider_overlay(updated_overlay, overlay_path)
    return new_connection


def assign_primary_worker(
    connection_id: str,
    *,
    base_config_path: Path | str | None = None,
    user_settings_path: Path | str | None = None,
) -> None:
    """Reassign `providers.roles.primary_worker` to `connection_id`, leaving
    every other connection/role untouched -- see module docstring "TOPOLOGY
    MATERIALIZATION". Server-side capability re-validation happens inside
    `orch.config._parse_roles` (via the round-trip
    `save_user_provider_overlay` -> `_parse_overlay_dict` performs before
    ever writing), so this can never persist an unsupported role assignment
    even if a caller's own pre-check had a bug."""
    overlay_path = _resolve_overlay_path(user_settings_path)
    current = _resolved_config(base_config_path=base_config_path, user_settings_path=overlay_path)
    connections = current.providers.connections
    roles = current.providers.roles
    assert connections is not None and roles is not None

    new_roles = ProviderRoleAssignments(
        manager=roles.manager, primary_worker=connection_id, fallback_workers=roles.fallback_workers
    )

    existing_overlay = load_user_provider_overlay(overlay_path)
    updated_overlay = replace(existing_overlay, connections=connections, roles=new_roles)
    save_user_provider_overlay(updated_overlay, overlay_path)


def set_provider_metered_api_enabled(
    enabled: bool,
    *,
    user_settings_path: Path | str | None = None,
) -> None:
    """Hard-set the billing pair -- see module docstring "BILLING"."""
    overlay_path = _resolve_overlay_path(user_settings_path)
    existing_overlay = load_user_provider_overlay(overlay_path)
    updated_overlay = replace(
        existing_overlay,
        subscription_only=not enabled,
        provider_metered_api_enabled=enabled,
    )
    save_user_provider_overlay(updated_overlay, overlay_path)


def set_credential(
    connection_id: str,
    secret: SecretValue,
    *,
    credential_store: CredentialStore | None = None,
) -> None:
    """Store (creating or replacing) `connection_id`'s credential. Never
    reads the previous value -- `orch.credentials.CredentialStore.set`
    unconditionally overwrites."""
    store = credential_store if credential_store is not None else create_default_credential_store()
    store.set(connection_id, secret)


def remove_credential(
    connection_id: str,
    *,
    credential_store: CredentialStore | None = None,
) -> None:
    """Clear `connection_id`'s credential only -- see
    `orch.credentials.CredentialStore.clear`'s per-`provider_ref` isolation.
    Never touches `connections`/`roles`; the declared connection and its
    role assignment (if any) survive credential removal unchanged."""
    store = credential_store if credential_store is not None else create_default_credential_store()
    store.clear(connection_id)

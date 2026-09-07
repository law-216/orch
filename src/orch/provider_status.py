"""Read-only, no-model-call provider CONNECTION status for the Orch dashboard.

Every check here is one already trusted elsewhere in Orch
(`orch.providers.claude.check_claude_subscription_auth`,
`orch.providers.codex_account.query_account_rate_limits`/
`classify_account_rate_limits`) -- this module adds no new detection logic,
only aggregates their results into one small, UI-agnostic status snapshot
per CONFIGURED CONNECTION (see `orch.config.ProvidersConfig.connections`/
`.roles`, Phase 4A M2) rather than per hardcoded role. It NEVER invokes a
model (no `codex exec`, no `claude` prompt, no `thread/start`/`turn/start`)
-- only auth-status and account/rate-limit reads, exactly the same
read-only preflight Orch already runs before a real call. It also never
reports usage/token/dollar figures: Orch has no reliable source for those
without a paid/metered call, so the dashboard must show "unavailable"
rather than estimate.

CONNECTION-ORIENTED, NOT ROLE-ORIENTED (Phase 4A M3): a connection appears
exactly ONCE regardless of how many roles reference it -- e.g. `codex-cli`
carries `roles=("manager", "fallback_worker")` on a SINGLE entry, probed
ONCE, never as two unrelated "provider" rows. Iterating
`config.providers.connections` (each connection appears once by
construction) rather than iterating roles is what gives this deduplication
for free, with no manual "compute once, copy the result" logic required.

IMPLEMENTATION STATE IS A SEPARATE DIMENSION FROM OPERATIONAL STATUS: a
connection whose `(vendor, connection_type)` has no runtime provider
implementation yet (anything other than today's `local_subscription_cli`
for anthropic/openai, or `anthropic`+`api_key` as of Phase 4A M5) is NEVER
probed at all -- `runtime_supported=False`, `implementation_status=
"not_implemented"`, and `status=None` (operational status is ABSENT,
never fabricated as `"unavailable"`/`"auth_required"`/`"failed"`, since
Orch never actually attempted a connection). M2's `orch.config` already
refuses to assign such a connection to any active role (`manager`/
`primary_worker`/`fallback_worker`) at config-load time -- see
`_require_manager_capable`/`_require_primary_worker_capable`/
`_require_fallback_worker_capable` -- so a not-implemented connection is
guaranteed to have an empty `roles` tuple here; this module asserts that
invariant rather than silently trusting it.

LOCAL CONFIGURATION STATE VS. OPERATIONAL STATUS (Phase 4A M5): for
`anthropic`+`api_key`, Orch has NO safe, non-billed way to verify remote
credential validity the way `_claude_check`/`_codex_account_check` verify
a CLI login -- doing so would require a real, paid API request, which
this module NEVER performs (see module docstring above). `status` for
such a connection is therefore ALWAYS `None` ("not checked"), and
`authenticated` is ALWAYS `None` ("not verified") -- neither is ever
inferred from mere credential possession. Instead, two SEPARATE, purely
local, deterministic fields describe what Orch actually knows:
`credential_configured` (does `orch.credentials.CredentialStore` have a
secret for this connection id) and `billing_authorized` (does
`billing.subscription_only == False` AND
`billing.provider_metered_api_enabled == True`). See `execution_ready`
below for how these combine into a launch-gating signal WITHOUT ever
claiming operational readiness.

`execution_ready` IS NOT `status == "available"`: it answers a narrower,
purely local question -- "does Orch have every deterministic local
prerequisite needed to ATTEMPT this connection" -- never "was this
connection verified as remotely reachable." For `LOCAL_SUBSCRIPTION_CLI`
connections the two happen to coincide exactly (the CLI auth preflight
IS a safe, real check), so `execution_ready = (status == "available")`
there, an unchanged formula. For `anthropic`+`api_key`,
`execution_ready = runtime_supported and credential_configured and
billing_authorized` -- `execution_ready` can be `True` while `status`
stays `None` for that connection type, and this is DELIBERATE and
correct: `orch.cli`'s `orch doctor`/`web/src/components/ProviderReadiness`
gate launch readiness on `execution_ready`, not on `status`, precisely
because remote operational verification is impossible here without
spending money.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from orch.config import OrchConfig, load_config
from orch.credentials import CredentialStore, CredentialStoreUnavailableError, create_default_credential_store
from orch.providers.claude import DEFAULT_TIMEOUT_SECONDS as _CLAUDE_TIMEOUT_SECONDS
from orch.providers.claude import check_claude_subscription_auth
from orch.providers.codex_account import (
    APP_SERVER_PREFLIGHT_TIMEOUT_SECONDS,
    AccountRateLimitResult,
    build_child_environment,
    classify_account_rate_limits,
    query_account_rate_limits,
)
from orch.providers.base import ProviderStatus
from orch.providers.domain import ProviderConnectionType, ProviderRole, ProviderVendor

# A short, bounded timeout for a dashboard status probe -- distinct from
# `orch.providers.claude.DEFAULT_TIMEOUT_SECONDS` (120s), which is sized for
# a real analysis call, not a page load. Capped below the module default so
# a status check never becomes the slowest thing on the page.
_STATUS_PROBE_TIMEOUT_SECONDS = 10.0

_STATUS_MAP: dict[ProviderStatus, str] = {
    ProviderStatus.SUCCESS: "available",
    ProviderStatus.UNAVAILABLE: "unavailable",
    ProviderStatus.USAGE_LIMITED: "usage_limited",
    ProviderStatus.AUTH_REQUIRED: "auth_required",
    ProviderStatus.INVALID_RESPONSE: "unknown",
    ProviderStatus.FAILED: "unknown",
    ProviderStatus.BILLING_UNCERTAIN: "billing_uncertain",
}

# The two, and only two, (vendor, connection_type) combinations with a real,
# runnable provider implementation today. Anything else is declarable in
# configuration (see `orch.config`'s M2 connection model) but NEVER probed.
_IMPLEMENTATION_STATUS_SUPPORTED = "supported"
_IMPLEMENTATION_STATUS_NOT_IMPLEMENTED = "not_implemented"

_INCLUDED_PLAN_BILLING_MODEL = "included_plan"
_PROVIDER_METERED_BILLING_MODEL = "provider_metered"

# Connection-level product names -- distinct from any single role-specific
# `orch.providers.domain.ProviderIdentity.display_name` (e.g.
# `CodexAnalyzer`'s "Codex" or `OpenAIManagerProvider`'s "OpenAI / ChatGPT
# (Manager)"): `codex-cli` is now ONE card that can carry BOTH the worker
# and manager roles, so its display name reflects both.
_CONNECTION_DISPLAY_NAME: dict[tuple[ProviderVendor, ProviderConnectionType], str] = {
    (ProviderVendor.ANTHROPIC, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI): "Claude Code",
    (ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI): "ChatGPT / Codex",
    (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY): "Anthropic API",
}
_VENDOR_LABEL: dict[ProviderVendor, str] = {
    ProviderVendor.ANTHROPIC: "Anthropic",
    ProviderVendor.OPENAI: "OpenAI",
}
_CONNECTION_TYPE_LABEL: dict[ProviderConnectionType, str] = {
    ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI: "CLI",
    ProviderConnectionType.API_KEY: "API",
    ProviderConnectionType.BUSINESS: "Business",
    ProviderConnectionType.ENTERPRISE: "Enterprise",
}


def _default_display_name(vendor: ProviderVendor, connection_type: ProviderConnectionType) -> str:
    known = _CONNECTION_DISPLAY_NAME.get((vendor, connection_type))
    if known is not None:
        return known
    vendor_label = _VENDOR_LABEL.get(vendor, vendor.value)
    type_label = _CONNECTION_TYPE_LABEL.get(connection_type, connection_type.value)
    return f"{vendor_label} ({type_label})"


def _billing_model_for(connection_type: ProviderConnectionType) -> str:
    """`local_subscription_cli` draws on the user's OWN provider plan
    (`included_plan`); every other connection type would incur separate,
    provider-billed charges (`provider_metered`) -- derived from
    `connection_type` alone, NEVER from vendor, so a future
    `anthropic`+`api_key` connection is never mistaken for included usage
    just because Claude's subscription CLI connection is.
    """
    if connection_type is ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI:
        return _INCLUDED_PLAN_BILLING_MODEL
    return _PROVIDER_METERED_BILLING_MODEL


@dataclass(frozen=True)
class ProviderConnectionStatus:
    """One configured provider CONNECTION's dashboard status. Deliberately
    has NO usage, token, or dollar fields -- see module docstring.

    `runtime_supported`/`implementation_status` describe whether Orch can
    even ATTEMPT this connection type today -- a dimension entirely
    separate from `status` (the actual auth/billing preflight OUTCOME for
    an attempt that really happened). `status` is `None` exactly when
    `runtime_supported` is `False`, OR when it is `True` but no safe,
    non-billed remote check exists (`anthropic`+`api_key` -- see module
    docstring "LOCAL CONFIGURATION STATE VS. OPERATIONAL STATUS"): Orch
    never fabricates an operational result (`"unavailable"`/
    `"auth_required"`/`"failed"`/`"available"`/etc.) for a connection it
    never actually tried to reach.

    `credential_configured`/`billing_authorized` are `None` ("not
    applicable to this connection type") for `LOCAL_SUBSCRIPTION_CLI`
    connections, which use an entirely different, CLI-managed auth
    mechanism -- they are only ever `True`/`False` for connection types
    that use `orch.credentials.CredentialStore` (currently only
    `anthropic`+`api_key`).

    `execution_ready` is the deterministic LOCAL launch-readiness signal
    -- see module docstring "`execution_ready` IS NOT `status ==
    "available"`". It is what `orch doctor`/`ProviderReadiness` gate
    launch on, never `status` directly.
    """

    connection_id: str
    vendor: str
    connection_type: str
    display_name: str
    roles: tuple[str, ...]
    runtime_supported: bool
    implementation_status: str
    status: str | None
    billing_model: str
    authenticated: bool | None
    subscription_type: str | None
    detail_message: str
    subscription_only: bool
    paid_fallback_allowed: bool
    credential_configured: bool | None = None
    billing_authorized: bool | None = None
    execution_ready: bool = False


def _codex_account_check(*, subscription_only: bool) -> tuple[str, bool | None, str | None, str]:
    """Run the ONE shared Codex account/rate-limit read (no model call) --
    reused for whichever role(s) the `codex-cli` connection currently
    plays (manager and/or fallback worker); called at most ONCE per
    `describe_provider_status()` invocation because the caller iterates
    CONNECTIONS, not roles, and `codex-cli` is exactly one connection.
    """
    executable = shutil.which("codex")
    if executable is None:
        return "unavailable", None, None, "Codex CLI was not found on PATH."

    env = build_child_environment(subscription_only=subscription_only, base_env=os.environ)
    try:
        result: AccountRateLimitResult = query_account_rate_limits(
            executable=executable, cwd=os.getcwd(), env=env,
            timeout_seconds=min(_STATUS_PROBE_TIMEOUT_SECONDS, APP_SERVER_PREFLIGHT_TIMEOUT_SECONDS),
        )
    except Exception as exc:  # noqa: BLE001 -- one connection's failure must never break this endpoint.
        return "unavailable", None, None, f"Could not query Codex's account status: {exc}"

    account = result.account if isinstance(result.account, dict) else {}
    account_type = account.get("type") if isinstance(account.get("type"), str) else None
    plan_type = account.get("planType") if isinstance(account.get("planType"), str) else None
    authenticated = account_type is not None if result.available else None

    classification = classify_account_rate_limits(result)
    status = "available" if classification.proceed else _STATUS_MAP.get(classification.status, "unknown")
    message = classification.message or ("Codex account and rate-limit state look healthy." if classification.proceed else "")
    return status, authenticated, plan_type, message


def _claude_check() -> tuple[str, bool | None, str | None, str]:
    executable = shutil.which("claude")
    if executable is None:
        return "unavailable", None, None, "Claude Code CLI was not found on PATH."

    try:
        is_safe, reason, details = check_claude_subscription_auth(
            executable=executable, cwd=os.getcwd(), env=dict(os.environ),
            timeout_seconds=min(_STATUS_PROBE_TIMEOUT_SECONDS, _CLAUDE_TIMEOUT_SECONDS),
        )
    except Exception as exc:  # noqa: BLE001 -- one connection's failure must never break this endpoint.
        return "unavailable", None, None, f"Could not check Claude Code's authentication status: {exc}"

    logged_in = details.get("loggedIn")
    authenticated = logged_in if isinstance(logged_in, bool) else None
    subscription_type = details.get("subscriptionType")
    if is_safe:
        return "available", authenticated, subscription_type, "Claude Code is authenticated on a recognized subscription plan."
    status = "auth_required" if authenticated is not True else "billing_uncertain"
    return status, authenticated, subscription_type, reason


def _anthropic_api_local_status(
    *, connection_id: str, credential_store: CredentialStore, subscription_only: bool, provider_metered_api_enabled: bool
) -> tuple[bool | None, bool, str]:
    """Purely LOCAL, non-network state for an `anthropic`+`api_key`
    connection -- see module docstring "LOCAL CONFIGURATION STATE VS.
    OPERATIONAL STATUS". NEVER performs a remote call. Returns
    `(credential_configured, billing_authorized, detail_message)`.
    `credential_configured` is `None` only when the secure credential
    backend itself could not even be checked (distinct from a
    positively-confirmed absent credential, which is `False`).

    `billing_authorized` mirrors `orch.providers.anthropic_api
    .AnthropicApiAnalyzer._run_billing_and_credential_preflight`'s exact
    two-gate formula (`subscription_only == False` AND
    `provider_metered_api_enabled == True`) -- kept in sync deliberately,
    never re-derived differently.
    """
    billing_authorized = (not subscription_only) and provider_metered_api_enabled

    try:
        credential_configured: bool | None = credential_store.get(connection_id) is not None
    except CredentialStoreUnavailableError:
        return None, billing_authorized, "Secure credential backend is unavailable; credential state could not be checked."

    if not billing_authorized:
        reason = "billing.subscription_only is enabled" if subscription_only else "billing.provider_metered_api_enabled is not enabled"
        cred_note = "a credential is configured" if credential_configured else "no credential is configured"
        detail = f"Paid API usage is not authorized ({reason}); {cred_note}."
    elif not credential_configured:
        detail = "Paid API usage is authorized, but no credential is configured for this connection."
    else:
        detail = "Credential configured and paid API usage authorized; remote validity has not been checked."

    return credential_configured, billing_authorized, detail


def describe_provider_status(
    *, config: OrchConfig | None = None, credential_store: CredentialStore | None = None
) -> tuple[ProviderConnectionStatus, ...]:
    """Every configured provider CONNECTION's dashboard status, derived from
    `config.providers.connections`/`.roles` (Phase 4A M2) -- never a
    hardcoded role tuple. `config` defaults to `orch.config.load_config()`'s
    real configuration; `credential_store` defaults to
    `orch.credentials.create_default_credential_store()`. Both injectable
    for tests.

    For each connection, `(vendor, connection_type)` decides how it is
    handled:
      - `(anthropic, local_subscription_cli)` -> `_claude_check()`
      - `(openai, local_subscription_cli)` -> `_codex_account_check()`
      - `(anthropic, api_key)` -> `_anthropic_api_local_status()` --
        LOCAL-ONLY, never a remote call; `status` stays `None`
        (see module docstring "LOCAL CONFIGURATION STATE VS. OPERATIONAL
        STATUS").
      - anything else -> NEVER PROBED. `runtime_supported=False`,
        `implementation_status="not_implemented"`, `status=None` -- see
        `ProviderConnectionStatus`'s docstring for why this is a distinct
        dimension from an actual probe outcome.
    """
    resolved_config = config if config is not None else load_config()
    resolved_credential_store = credential_store if credential_store is not None else create_default_credential_store()
    billing = resolved_config.billing
    providers = resolved_config.providers

    connections = providers.connections
    roles = providers.roles
    # Real runtime configuration always resolves these (see
    # `orch.config._providers_from_dict`); `None` is reachable only via the
    # narrow `load_config(..., validate_providers=False)` test escape
    # hatch, which `describe_provider_status()` -- always called with
    # Orch's real, validated configuration -- never exercises.
    assert connections is not None and roles is not None, (
        "describe_provider_status() requires a configuration with resolved provider connections/roles."
    )

    roles_by_connection_id: dict[str, list[str]] = {connection.id: [] for connection in connections}
    roles_by_connection_id.setdefault(roles.manager, []).append(ProviderRole.MANAGER.value)
    roles_by_connection_id.setdefault(roles.primary_worker, []).append(ProviderRole.PRIMARY_WORKER.value)
    for fallback_id in roles.fallback_workers:
        roles_by_connection_id.setdefault(fallback_id, []).append(ProviderRole.FALLBACK_WORKER.value)

    statuses: list[ProviderConnectionStatus] = []
    for connection in connections:
        connection_roles = tuple(roles_by_connection_id.get(connection.id, []))
        key = (connection.vendor, connection.connection_type)
        credential_configured: bool | None = None
        billing_authorized: bool | None = None

        if key == (ProviderVendor.ANTHROPIC, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI):
            status, authenticated, subscription_type, detail_message = _claude_check()
            runtime_supported = True
            execution_ready = status == "available"
        elif key == (ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI):
            status, authenticated, subscription_type, detail_message = _codex_account_check(
                subscription_only=billing.subscription_only
            )
            runtime_supported = True
            execution_ready = status == "available"
        elif key == (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY):
            credential_configured, billing_authorized, detail_message = _anthropic_api_local_status(
                connection_id=connection.id, credential_store=resolved_credential_store,
                subscription_only=billing.subscription_only,
                provider_metered_api_enabled=billing.provider_metered_api_enabled,
            )
            runtime_supported = True
            status = None  # never fabricated -- no remote check was performed, see module docstring.
            authenticated = None
            subscription_type = None
            execution_ready = bool(credential_configured) and billing_authorized
        else:
            # M2's `orch.config` (`_require_manager_capable`/
            # `_require_primary_worker_capable`/
            # `_require_fallback_worker_capable`) already refuses to let a
            # connection type without a runtime implementation be assigned
            # to ANY active role -- this invariant is asserted, not just
            # assumed, so a future config bug fails loudly here rather than
            # silently rendering a "connected" future connection.
            assert not connection_roles, (
                f"Connection '{connection.id}' has no runtime implementation but is assigned role(s) "
                f"{connection_roles!r} -- orch.config should have rejected this at load time."
            )
            status, authenticated, subscription_type, detail_message = None, None, None, (
                f"'{connection.connection_type.value}' connections for {connection.vendor.value} have no "
                "runtime implementation in this Orch version yet. This connection is declared for future "
                "use only -- Orch has not attempted to reach it."
            )
            runtime_supported = False
            execution_ready = False

        statuses.append(
            ProviderConnectionStatus(
                connection_id=connection.id,
                vendor=connection.vendor.value,
                connection_type=connection.connection_type.value,
                display_name=_default_display_name(connection.vendor, connection.connection_type),
                roles=connection_roles,
                runtime_supported=runtime_supported,
                implementation_status=(
                    _IMPLEMENTATION_STATUS_SUPPORTED if runtime_supported else _IMPLEMENTATION_STATUS_NOT_IMPLEMENTED
                ),
                status=status,
                billing_model=_billing_model_for(connection.connection_type),
                authenticated=authenticated,
                subscription_type=subscription_type,
                detail_message=detail_message,
                subscription_only=billing.subscription_only,
                paid_fallback_allowed=billing.allow_paid_fallback,
                credential_configured=credential_configured,
                billing_authorized=billing_authorized,
                execution_ready=execution_ready,
            )
        )

    return tuple(statuses)

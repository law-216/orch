"""Small, focused runtime configuration loader for Orch.

Loads the small set of settings Orch's provider selection and billing
policy currently need from ``config/global.yaml`` (or an injected override
path, so tests never need to read a real file). This is deliberately not a
general configuration framework: it only knows about the `billing` and
`providers` sections Orch uses today (see `config/global.yaml`).

Resolution order for the default (no explicit `path` given) case:
  1. `config/global.yaml` next to Orch's own source checkout, located the
     same best-effort way `orch.self_repository.find_orch_source_root`
     locates Orch's own root -- never by hard-coding a developer-machine
     path.
  2. If that cannot be found (e.g. Orch is running from an installed
     package copy with no repository layout nearby), fall back to
     `DEFAULT_CONFIG`, which mirrors `config/global.yaml`'s documented
     defaults.
  3. (Phase 4A M6) The TRUSTED USER-LOCAL OVERLAY at
     `default_user_settings_path()` (`%LOCALAPPDATA%\\Orch\\provider-
     settings.json` on Windows, see `orch.user_dirs.get_orch_home`) is then
     merged ON TOP of whichever of the above produced the base config --
     see "TRUSTED USER-LOCAL OVERLAY" below. This is the ONLY layer the
     M6 local GUI ever writes to; it is never repo-tracked, and it never
     contains a credential (see `orch.credentials.CredentialStore`, the
     sole secret store).

Unknown provider names in `providers.default_analyzer` /
`providers.fallback_analyzers` raise `ConfigError` -- a controlled error,
never a raw KeyError/traceback -- validated against
`orch.providers.LEGACY_CONFIGURABLE_PROVIDER_NAMES` (deliberately smaller
than `orch.providers.KNOWN_PROVIDER_NAMES`/`PROVIDERS`, the internal
runtime registry -- see that constant's own docstring).

TRUSTED USER-LOCAL OVERLAY (Phase 4A M6):

`load_config`'s `user_settings_path` parameter controls whether/where the
user-local overlay is read, using a SENTINEL default (`_UNSET`) rather than
`None` so three distinct intents can be told apart:

  - `user_settings_path` omitted entirely AND `path` omitted entirely
    (i.e. `load_config()`, ordinary production resolution): the REAL
    ambient overlay at `default_user_settings_path()` is read and merged.
    This is the only case that touches ambient per-user machine state.
  - `user_settings_path` omitted entirely BUT `path` given explicitly
    (`load_config(some_test_yaml)`): NO overlay is read at all, regardless
    of whether a real `provider-settings.json` happens to exist on the
    machine running the test. This preserves every existing caller's
    fully deterministic, isolated-config behavior -- an explicit `path`
    argument must never become ambiently dependent on whether a developer
    has previously used the Providers GUI.
  - `user_settings_path` given explicitly (a path, OR `None` to explicitly
    request "no overlay"): used exactly as given, independent of `path`.
    This is how a caller that DELIBERATELY wants base+overlay merge
    behavior against injected test files requests it.

Only `subscription_only`/`provider_metered_api_enabled` (independently) and
`connections`/`roles` (always as one complete, mutually-validated pair --
never one without the other) may be overridden by this layer;
`allow_paid_fallback`/`on_usage_limit`/`project_creation` always come from
the base layer. Project-generated content (`.orch/*`, roadmaps, rules,
source) never enters this resolution chain at all, exactly as before M6.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from orch.errors import ConfigError
from orch.providers.domain import ProviderConnectionType, ProviderVendor
from orch.user_dirs import get_orch_home

_CONFIG_RELATIVE_PATH = Path("config") / "global.yaml"
_PYPROJECT_FILENAME = "pyproject.toml"
_MAX_PARENT_SEARCH_DEPTH = 8
_USER_SETTINGS_FILENAME = "provider-settings.json"
_USER_SETTINGS_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class BillingConfig:
    """Orch's billing policy: subscription-only usage, never silent paid fallback.

    `provider_metered_api_enabled` (Phase 4A M5) is a SEPARATE, explicit
    authorization for provider-metered `API_KEY` connections (e.g.
    `orch.providers.anthropic_api.AnthropicApiAnalyzer`) -- never conflated
    with `allow_paid_fallback` (which remains Codex-CLI-specific: whether
    to skip Codex's own billing-source verification) or with
    `subscription_only` itself. `subscription_only` remains the UMBRELLA
    safety gate: it is NOT redefined to mean "only applies to
    LOCAL_SUBSCRIPTION_CLI" -- a provider-metered API call is blocked
    whenever `subscription_only` is `True`, REGARDLESS of
    `provider_metered_api_enabled`. Both must be explicitly relaxed
    (`subscription_only=False` AND `provider_metered_api_enabled=True`)
    before any `API_KEY` connection may execute -- see
    `orch.providers.anthropic_api`'s module docstring "BILLING IS DOUBLY
    FAIL-CLOSED BY DEFAULT". Defaults to `False`: API execution is blocked
    by default even before `subscription_only` is considered. This is
    GLOBAL configuration only (`config/global.yaml`) -- never read from
    project-generated content (`.orch/`, roadmaps, project rules, source
    code), so a cloned/malicious project can never enable paid API usage,
    and no AI provider output may ever set it (nothing in the manager/
    worker decision pipeline writes to `BillingConfig`).
    """

    subscription_only: bool = True
    allow_paid_fallback: bool = False
    on_usage_limit: str = "wait_and_resume"
    provider_metered_api_enabled: bool = False


# ---------------------------------------------------------------------------
# Provider CONNECTION + ROLE configuration (Phase 4A M2).
#
# `ProviderConnectionConfig`/`ProviderRoleAssignments` model provider
# CONNECTIONS (a vendor + how Orch talks to it, identified by a stable,
# user-chosen id -- see `orch.providers.domain.ProviderVendor`/
# `ProviderConnectionType`) and provider ROLE ASSIGNMENTS (which connection
# id plays MANAGER/PRIMARY_WORKER/FALLBACK_WORKER -- see
# `orch.providers.domain.ProviderRole`) as configuration data, independent
# of `default_analyzer`/`fallback_analyzers` -- Orch's existing, UNCHANGED
# runtime contract (see `orch.project_init.build_provider_chain`).
#
# Connection identity, role assignment, and RUNTIME EXECUTABILITY are kept
# strictly separate: a connection may be declared (e.g. a future
# `api_key`-backed one) without being assignable to any role yet -- see
# `_RUNTIME_MANAGER_CAPABLE_CONNECTIONS`/`_WORKER_RUNTIME_NAME_BY_VENDOR_TYPE`
# below, which enumerate EXACTLY the (vendor, connection_type) pairs that
# actually have a runnable provider implementation today
# (`orch.providers.openai_manager.OpenAIManagerProvider`,
# `orch.providers.claude.ClaudeCodeAnalyzer`,
# `orch.providers.codex.CodexAnalyzer`). Assigning an unsupported
# combination to a role is rejected at config-parse time with a
# `ConfigError` -- never silently ignored, and never silently substituted
# for today's hardcoded manager/worker behavior.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderConnectionConfig:
    """One configured provider connection: a stable id, a vendor, and HOW
    Orch is connected to it. Deliberately carries no secret/credential
    material and no executable path -- see `orch.providers.domain`'s module
    docstring for why vendor/connection-type/role/transport/billing are
    kept as separate concepts, never conflated into one field.
    """

    id: str
    vendor: ProviderVendor
    connection_type: ProviderConnectionType

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "vendor": self.vendor.value,
            "connection_type": self.connection_type.value,
        }


@dataclass(frozen=True)
class ProviderRoleAssignments:
    """Which connection id plays each provider role (see
    `orch.providers.domain.ProviderRole`). Role values are always
    connection ids -- plain strings resolved against
    `ProvidersConfig.connections` -- never a provider class, executable
    path, or `ProviderIdentity` embedded directly. A single connection id
    may legally appear in more than one role (e.g. `codex-cli` as both
    `manager` and a `fallback_worker`) -- this class does not (and must
    not) enforce role exclusivity.
    """

    manager: str
    primary_worker: str
    fallback_workers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "manager": self.manager,
            "primary_worker": self.primary_worker,
            "fallback_workers": list(self.fallback_workers),
        }


# Connection ids are deterministic, user/config-facing identifiers -- never
# a display name, and never filesystem-path-shaped. Conservative kebab-case
# only: lowercase ASCII letters/digits, single hyphens between segments.
_CONNECTION_ID_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# The two connections today's legacy `default_analyzer`/`fallback_analyzers`
# names always resolve to -- see `_LEGACY_WORKER_CONNECTION_BY_NAME` and
# `_derive_connections_and_roles_from_legacy` below. These are also Orch's
# canonical DEFAULT connections/roles (see `_DEFAULT_CONNECTIONS`/
# `_DEFAULT_ROLES` further down) -- defined once here rather than
# duplicated as separate literals.
_CLAUDE_CODE_CLI_CONNECTION = ProviderConnectionConfig(
    id="claude-code-cli", vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
)
_CODEX_CLI_CONNECTION = ProviderConnectionConfig(
    id="codex-cli", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
)

# Maps a legacy `orch.providers.LEGACY_CONFIGURABLE_PROVIDER_NAMES` value
# to the ONE connection it corresponds to. Every legacy name known today maps here;
# see `_derive_connections_and_roles_from_legacy` for what happens if a
# (validation-bypassed) name does not.
_LEGACY_WORKER_CONNECTION_BY_NAME: dict[str, ProviderConnectionConfig] = {
    "claude": _CLAUDE_CODE_CLI_CONNECTION,
    "codex": _CODEX_CLI_CONNECTION,
}

# The manager role is UNCONDITIONALLY backed by the Codex CLI connection
# today -- `orch.orchestrator`'s manager defaults to
# `OpenAIManagerProvider()` regardless of `providers.default_analyzer`/
# `fallback_analyzers` (those only ever affected the WORKER chain). This
# milestone represents that as configuration data; it does not change
# `orch.orchestrator`'s manager construction itself.
_MANAGER_CONNECTION = _CODEX_CLI_CONNECTION

# EXACTLY the (vendor, connection_type) pairs with a real, runnable
# `orch.providers.manager_base.ManagerProvider` implementation today.
# `local_subscription_cli` for anthropic has no manager implementation, and
# `api_key`/`business`/`enterprise` have none for any vendor -- assigning
# any of those to `providers.roles.manager` is a config-time `ConfigError`
# (see `_require_manager_capable`), never a silent fallback to
# `OpenAIManagerProvider()`. Anthropic + API_KEY (Phase 4A M5) is
# DELIBERATELY absent here -- no Anthropic manager implementation exists;
# see `orch.providers.anthropic_api`'s module docstring.
_RUNTIME_MANAGER_CAPABLE_CONNECTIONS: frozenset[tuple[ProviderVendor, ProviderConnectionType]] = frozenset(
    {(ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI)}
)

# EXACTLY the (vendor, connection_type) pairs that may be assigned
# `providers.roles.primary_worker`. Phase 4A M5 adds Anthropic + API_KEY
# here -- `orch.providers.anthropic_api.AnthropicApiAnalyzer` is a real,
# runnable worker implementation, gated at RUNTIME by its own billing
# preflight (`subscription_only` + `billing.provider_metered_api_enabled`),
# never by this config-time capability check alone.
_RUNTIME_PRIMARY_WORKER_CAPABLE_CONNECTIONS: frozenset[tuple[ProviderVendor, ProviderConnectionType]] = frozenset(
    {
        (ProviderVendor.ANTHROPIC, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI),
        (ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI),
        (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY),
    }
)

# EXACTLY the (vendor, connection_type) pairs that may be assigned
# `providers.roles.fallback_workers`. Anthropic + API_KEY is DELIBERATELY
# EXCLUDED here in M5 -- see "NO PAID API FALLBACK IN M5": if it were
# fallback-capable, a Claude usage limit/outage could cause
# `orch.providers.router.AnalyzerRouter` to reach a provider-metered
# Anthropic API call automatically merely because it happened to be
# configured as a fallback -- exactly the silent subscription-to-paid
# transition Orch must never perform on its own. This is a hard,
# config-time rejection (`ConfigError`), not merely a runtime billing gate
# -- a user cannot even SAVE a configuration that assigns it here. A
# future, deliberately-designed paid-fallback policy may lift this
# restriction; until then, `AnthropicApiAnalyzer` may only ever be
# constructed as `primary_worker`.
_RUNTIME_FALLBACK_WORKER_CAPABLE_CONNECTIONS: frozenset[tuple[ProviderVendor, ProviderConnectionType]] = frozenset(
    {
        (ProviderVendor.ANTHROPIC, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI),
        (ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI),
    }
)

# EXACTLY the (vendor, connection_type) pairs with a real, runnable
# `orch.providers.base.ProjectAnalyzer` implementation today, mapped to the
# INTERNAL runtime name `orch.providers.create_analyzer`/
# `orch.providers.PROVIDERS` uses -- NOT necessarily a name legacy
# `providers.default_analyzer`/`fallback_analyzers` configuration may use
# (see `orch.providers.LEGACY_CONFIGURABLE_PROVIDER_NAMES`, which stays
# deliberately smaller). Used only to derive a legacy-compatible
# `default_analyzer`/`fallback_analyzers` VALUE from a new-style `roles`
# configuration for informational/backward-compat purposes (see
# `_derive_legacy_from_roles`) -- never to decide whether a role
# ASSIGNMENT is allowed (that is `_RUNTIME_PRIMARY_WORKER_CAPABLE_CONNECTIONS`/
# `_RUNTIME_FALLBACK_WORKER_CAPABLE_CONNECTIONS`'s job).
_WORKER_RUNTIME_NAME_BY_VENDOR_TYPE: dict[tuple[ProviderVendor, ProviderConnectionType], str] = {
    (ProviderVendor.ANTHROPIC, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI): "claude",
    (ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI): "codex",
    (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY): "anthropic_api",
}


def _describe_capable_connections(capable) -> str:
    return ", ".join(
        f"{vendor.value}+{connection_type.value}"
        for vendor, connection_type in sorted(capable, key=lambda pair: (pair[0].value, pair[1].value))
    )


def _require_manager_capable(connection: ProviderConnectionConfig, *, field_name: str) -> None:
    if (connection.vendor, connection.connection_type) in _RUNTIME_MANAGER_CAPABLE_CONNECTIONS:
        return
    raise ConfigError(
        f"Configuration field '{field_name}' references connection '{connection.id}' "
        f"(vendor={connection.vendor.value}, connection_type={connection.connection_type.value}), which has no "
        "runnable MANAGER implementation yet. Currently supported manager connections: "
        f"{_describe_capable_connections(_RUNTIME_MANAGER_CAPABLE_CONNECTIONS)}."
    )


def _require_primary_worker_capable(connection: ProviderConnectionConfig, *, field_name: str) -> None:
    if (connection.vendor, connection.connection_type) in _RUNTIME_PRIMARY_WORKER_CAPABLE_CONNECTIONS:
        return
    raise ConfigError(
        f"Configuration field '{field_name}' references connection '{connection.id}' "
        f"(vendor={connection.vendor.value}, connection_type={connection.connection_type.value}), which has no "
        "runnable PRIMARY WORKER implementation yet. Currently supported primary-worker connections: "
        f"{_describe_capable_connections(_RUNTIME_PRIMARY_WORKER_CAPABLE_CONNECTIONS)}."
    )


def _require_fallback_worker_capable(connection: ProviderConnectionConfig, *, field_name: str) -> None:
    if (connection.vendor, connection.connection_type) in _RUNTIME_FALLBACK_WORKER_CAPABLE_CONNECTIONS:
        return
    raise ConfigError(
        f"Configuration field '{field_name}' references connection '{connection.id}' "
        f"(vendor={connection.vendor.value}, connection_type={connection.connection_type.value}), which is not "
        "currently permitted as a FALLBACK WORKER (either it has no runnable worker implementation, or it is "
        "deliberately restricted to primary_worker only -- e.g. Anthropic + API_KEY, see 'NO PAID API FALLBACK IN "
        "M5' in orch.providers.anthropic_api). Currently supported fallback-worker connections: "
        f"{_describe_capable_connections(_RUNTIME_FALLBACK_WORKER_CAPABLE_CONNECTIONS)}."
    )


def _derive_connections_and_roles_from_legacy(
    default_analyzer: str, fallback_analyzers: tuple[str, ...]
) -> tuple[tuple[ProviderConnectionConfig, ...] | None, "ProviderRoleAssignments | None"]:
    """Derive the M2 connection/role model from legacy `default_analyzer`/
    `fallback_analyzers` values -- the canonical LEGACY DEFAULT RESOLUTION
    when `providers.connections`/`providers.roles` are absent from
    configuration.

    Returns `(None, None)` -- rich resolution UNAVAILABLE, never a
    fabricated guess -- if `default_analyzer` or any `fallback_analyzers`
    entry is not a name `_LEGACY_WORKER_CONNECTION_BY_NAME` recognizes.
    This is reachable ONLY via `load_config(..., validate_providers=False)`
    (an explicit test-only escape hatch that skips the normal
    `LEGACY_CONFIGURABLE_PROVIDER_NAMES` check) -- in every other case, an unrecognized
    name has already raised `ConfigError` before this function is called.
    It would be actively WRONG to fall back to the canonical
    claude/codex connections here: `config.providers.default_analyzer`
    would then read a bogus value while `config.providers.connections`/
    `.roles` silently claimed a DIFFERENT, unrelated provider identity --
    two parts of the same config object contradicting each other. Leaving
    resolution unavailable keeps the object truthful instead.
    """
    primary_connection = _LEGACY_WORKER_CONNECTION_BY_NAME.get(default_analyzer)
    fallback_connections = [_LEGACY_WORKER_CONNECTION_BY_NAME.get(name) for name in fallback_analyzers]
    if primary_connection is None or any(connection is None for connection in fallback_connections):
        return None, None

    connections_by_id: dict[str, ProviderConnectionConfig] = {primary_connection.id: primary_connection}
    fallback_ids: list[str] = []
    for connection in fallback_connections:
        assert connection is not None  # narrowed by the guard above
        connections_by_id[connection.id] = connection
        if connection.id not in fallback_ids:
            fallback_ids.append(connection.id)
    connections_by_id[_MANAGER_CONNECTION.id] = _MANAGER_CONNECTION

    roles = ProviderRoleAssignments(
        manager=_MANAGER_CONNECTION.id,
        primary_worker=primary_connection.id,
        fallback_workers=tuple(fallback_ids),
    )
    return tuple(connections_by_id.values()), roles


# Orch's canonical default connections/roles -- derived from, not duplicated
# alongside, the same claude/codex connections `_LEGACY_WORKER_CONNECTION_BY_NAME`
# already defines. Always resolvable (both legacy names are known), so this
# is never `(None, None)`.
_DEFAULT_CONNECTIONS, _DEFAULT_ROLES = _derive_connections_and_roles_from_legacy("claude", ("codex",))


@dataclass(frozen=True)
class ProvidersConfig:
    """Which analyzer provider Orch tries first, and in what fallback order.

    `default_analyzer`/`fallback_analyzers` remain Orch's single, UNCHANGED
    runtime contract -- see `orch.project_init.build_provider_chain`, which
    still reads only these two fields. `connections`/`roles` are the
    richer M2 provider-connection/role model (see module section above):
    additive, config-shaped data that either DERIVES FROM
    `default_analyzer`/`fallback_analyzers` (legacy configuration) or
    PRODUCES them (new-style `connections`/`roles` configuration) -- see
    `orch.config._providers_from_dict`.

    `connections`/`roles` are `None` in exactly one narrow, deliberate
    case: legacy configuration whose `default_analyzer`/`fallback_analyzers`
    could not be mapped to a known connection, reachable only via
    `load_config(..., validate_providers=False)` (see
    `_derive_connections_and_roles_from_legacy`). Callers that need the
    richer model (`connection_by_id`/`manager_connection`/
    `primary_worker_connection`/`fallback_worker_connections`) get a clear
    `ConfigError` in that case rather than a fabricated resolution.
    """

    default_analyzer: str = "claude"
    fallback_analyzers: tuple[str, ...] = ("codex",)
    connections: tuple[ProviderConnectionConfig, ...] | None = _DEFAULT_CONNECTIONS
    roles: ProviderRoleAssignments | None = _DEFAULT_ROLES

    def connection_by_id(self, connection_id: str) -> ProviderConnectionConfig | None:
        if self.connections is None:
            return None
        for connection in self.connections:
            if connection.id == connection_id:
                return connection
        return None

    def _require_roles(self) -> ProviderRoleAssignments:
        if self.roles is None:
            raise ConfigError(
                "Provider connection/role resolution is unavailable for this configuration "
                "(a legacy provider name could not be mapped to a connection while provider "
                "validation was explicitly disabled)."
            )
        return self.roles

    @property
    def manager_connection(self) -> ProviderConnectionConfig:
        roles = self._require_roles()
        connection = self.connection_by_id(roles.manager)
        assert connection is not None  # `roles` is only ever built alongside a matching `connections`.
        return connection

    @property
    def primary_worker_connection(self) -> ProviderConnectionConfig:
        roles = self._require_roles()
        connection = self.connection_by_id(roles.primary_worker)
        assert connection is not None
        return connection

    @property
    def fallback_worker_connections(self) -> tuple[ProviderConnectionConfig, ...]:
        roles = self._require_roles()
        resolved: list[ProviderConnectionConfig] = []
        for connection_id in roles.fallback_workers:
            connection = self.connection_by_id(connection_id)
            assert connection is not None
            resolved.append(connection)
        return tuple(resolved)

    def to_dict(self) -> dict[str, object]:
        return {
            "default_analyzer": self.default_analyzer,
            "fallback_analyzers": list(self.fallback_analyzers),
            "connections": [c.to_dict() for c in self.connections] if self.connections is not None else None,
            "roles": self.roles.to_dict() if self.roles is not None else None,
        }


@dataclass(frozen=True)
class ProjectCreationConfig:
    """An optional, user-configured override for the "New Project" GUI's
    suggested default location (see `orch.project_location_service`).

    `default_location_id`, when set, MUST be one of the opaque location IDs
    `orch.project_location_service.list_locations` can produce (e.g.
    `"projects"`, `"home"`) -- never an absolute path or username. This
    config file is portable/repo-tracked (see `config/global.yaml`'s
    module docstring), so it can only ever reference a *logical* root, the
    same way the GUI itself does. `default_location_id=None` (the default)
    means "no override" -- `orch.project_location_service.select_default`
    falls through to its `~/Projects`-then-Home behavior instead.
    """

    default_location_id: str | None = None
    default_relative_path: str = ""


@dataclass(frozen=True)
class OrchConfig:
    """Orch's runtime configuration, as loaded by `load_config`."""

    billing: BillingConfig = BillingConfig()
    providers: ProvidersConfig = ProvidersConfig()
    project_creation: ProjectCreationConfig = ProjectCreationConfig()


DEFAULT_CONFIG = OrchConfig()


def _find_repo_config_path() -> Path | None:
    """Best-effort discovery of `config/global.yaml` next to Orch's own source.

    Mirrors `orch.self_repository.find_orch_source_root`'s walk-upward
    approach without hard-coding any developer-machine path. Returns None
    (never guesses) if no repository layout can be confidently located --
    callers fall back to `DEFAULT_CONFIG` in that case.
    """
    import orch

    candidate = Path(orch.__file__).resolve().parent
    for _ in range(_MAX_PARENT_SEARCH_DEPTH):
        pyproject_path = candidate / _PYPROJECT_FILENAME
        config_path = candidate / _CONFIG_RELATIVE_PATH
        if pyproject_path.is_file() and config_path.is_file():
            return config_path
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return None


def _billing_from_dict(data: dict[str, object]) -> BillingConfig:
    defaults = BillingConfig()
    subscription_only = data.get("subscription_only", defaults.subscription_only)
    allow_paid_fallback = data.get("allow_paid_fallback", defaults.allow_paid_fallback)
    on_usage_limit = data.get("on_usage_limit", defaults.on_usage_limit)
    provider_metered_api_enabled = data.get("provider_metered_api_enabled", defaults.provider_metered_api_enabled)

    if not isinstance(subscription_only, bool):
        raise ConfigError("Configuration field 'billing.subscription_only' must be a boolean.")
    if not isinstance(allow_paid_fallback, bool):
        raise ConfigError("Configuration field 'billing.allow_paid_fallback' must be a boolean.")
    if not isinstance(on_usage_limit, str) or not on_usage_limit.strip():
        raise ConfigError("Configuration field 'billing.on_usage_limit' must be a non-empty string.")
    if not isinstance(provider_metered_api_enabled, bool):
        raise ConfigError("Configuration field 'billing.provider_metered_api_enabled' must be a boolean.")

    return BillingConfig(
        subscription_only=subscription_only,
        allow_paid_fallback=allow_paid_fallback,
        on_usage_limit=on_usage_limit,
        provider_metered_api_enabled=provider_metered_api_enabled,
    )


def _parse_connection_id(raw_id: object, *, index: int) -> str:
    if not isinstance(raw_id, str) or not raw_id:
        raise ConfigError(
            f"Provider connection at index {index} in 'providers.connections' is missing a valid "
            "'id' (must be a non-empty string)."
        )
    if not _CONNECTION_ID_PATTERN.match(raw_id):
        raise ConfigError(
            f"Provider connection id '{raw_id}' is invalid; ids must be lowercase, kebab-case "
            "identifiers (e.g. 'claude-code-cli'), matching ^[a-z0-9]+(-[a-z0-9]+)*$ -- never a "
            "display name or filesystem path."
        )
    return raw_id


def _parse_connections(raw: object) -> tuple[ProviderConnectionConfig, ...]:
    if not isinstance(raw, list):
        raise ConfigError("Configuration field 'providers.connections' must be a list.")
    if not raw:
        raise ConfigError("Configuration field 'providers.connections' must not be empty when provided.")

    connections: list[ProviderConnectionConfig] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"Configuration field 'providers.connections[{index}]' must be a mapping.")

        connection_id = _parse_connection_id(entry.get("id"), index=index)
        if connection_id in seen_ids:
            raise ConfigError(f"Duplicate provider connection id '{connection_id}' in 'providers.connections'.")
        seen_ids.add(connection_id)

        vendor_raw = entry.get("vendor")
        try:
            vendor = ProviderVendor(vendor_raw)
        except ValueError:
            raise ConfigError(
                f"Provider connection '{connection_id}' has unknown vendor {vendor_raw!r}. "
                f"Known vendors: {', '.join(sorted(v.value for v in ProviderVendor))}."
            ) from None

        connection_type_raw = entry.get("connection_type")
        try:
            connection_type = ProviderConnectionType(connection_type_raw)
        except ValueError:
            raise ConfigError(
                f"Provider connection '{connection_id}' has unknown connection_type {connection_type_raw!r}. "
                f"Known connection types: {', '.join(sorted(t.value for t in ProviderConnectionType))}."
            ) from None

        connections.append(ProviderConnectionConfig(id=connection_id, vendor=vendor, connection_type=connection_type))

    return tuple(connections)


def _parse_roles(raw: object, *, connections: tuple[ProviderConnectionConfig, ...]) -> ProviderRoleAssignments:
    if not isinstance(raw, dict):
        raise ConfigError("Configuration field 'providers.roles' must be a mapping.")

    connections_by_id = {connection.id: connection for connection in connections}

    manager = raw.get("manager")
    if not isinstance(manager, str) or not manager:
        raise ConfigError("Configuration field 'providers.roles.manager' must be a non-empty string.")
    manager_connection = connections_by_id.get(manager)
    if manager_connection is None:
        raise ConfigError(f"Configuration field 'providers.roles.manager' references unknown connection id '{manager}'.")
    _require_manager_capable(manager_connection, field_name="providers.roles.manager")

    primary_worker = raw.get("primary_worker")
    if not isinstance(primary_worker, str) or not primary_worker:
        raise ConfigError("Configuration field 'providers.roles.primary_worker' must be a non-empty string.")
    primary_worker_connection = connections_by_id.get(primary_worker)
    if primary_worker_connection is None:
        raise ConfigError(
            f"Configuration field 'providers.roles.primary_worker' references unknown connection id '{primary_worker}'."
        )
    _require_primary_worker_capable(primary_worker_connection, field_name="providers.roles.primary_worker")

    fallback_workers_raw = raw.get("fallback_workers", [])
    if not isinstance(fallback_workers_raw, list) or not all(
        isinstance(item, str) for item in fallback_workers_raw
    ):
        raise ConfigError("Configuration field 'providers.roles.fallback_workers' must be a list of strings.")

    fallback_workers: list[str] = []
    seen_fallback_ids: set[str] = set()
    for fallback_id in fallback_workers_raw:
        fallback_connection = connections_by_id.get(fallback_id)
        if fallback_connection is None:
            raise ConfigError(
                f"Configuration field 'providers.roles.fallback_workers' references unknown connection id "
                f"'{fallback_id}'."
            )
        if fallback_id in seen_fallback_ids:
            raise ConfigError(
                f"Configuration field 'providers.roles.fallback_workers' contains duplicate connection id "
                f"'{fallback_id}'."
            )
        seen_fallback_ids.add(fallback_id)
        _require_fallback_worker_capable(fallback_connection, field_name="providers.roles.fallback_workers")
        fallback_workers.append(fallback_id)

    return ProviderRoleAssignments(manager=manager, primary_worker=primary_worker, fallback_workers=tuple(fallback_workers))


def _derive_legacy_from_roles(
    connections: tuple[ProviderConnectionConfig, ...], roles: ProviderRoleAssignments
) -> tuple[str, tuple[str, ...]]:
    """Derive `default_analyzer`/`fallback_analyzers` from new-style
    `connections`/`roles` configuration, so `orch.project_init
    .build_provider_chain` (and every other consumer of those two fields)
    needs zero changes. Safe to index `_WORKER_RUNTIME_NAME_BY_VENDOR_TYPE`
    directly (no re-validation): `_parse_roles` already rejected any
    `primary_worker`/`fallback_workers` reference whose connection is not
    worker-capable before this function is ever called.
    """
    connections_by_id = {connection.id: connection for connection in connections}

    primary_connection = connections_by_id[roles.primary_worker]
    default_analyzer = _WORKER_RUNTIME_NAME_BY_VENDOR_TYPE[(primary_connection.vendor, primary_connection.connection_type)]

    fallback_analyzers: list[str] = []
    for connection_id in roles.fallback_workers:
        connection = connections_by_id[connection_id]
        name = _WORKER_RUNTIME_NAME_BY_VENDOR_TYPE[(connection.vendor, connection.connection_type)]
        if name not in fallback_analyzers:
            fallback_analyzers.append(name)

    return default_analyzer, tuple(fallback_analyzers)


def _providers_from_dict(
    data: dict[str, object], *, known_providers: frozenset[str] | None
) -> ProvidersConfig:
    """Parse `config/global.yaml`'s `providers` section.

    Supports exactly two, mutually exclusive styles (see module section
    "Provider CONNECTION + ROLE configuration"):

      - LEGACY (`default_analyzer`/`fallback_analyzers`, or nothing at all):
        parsed exactly as before this milestone -- same fields, same
        validation, same `ConfigError` messages -- with `connections`/
        `roles` additionally DERIVED from the result (the canonical LEGACY
        DEFAULT RESOLUTION when nothing is configured at all).
      - NEW (`connections`/`roles`): parsed and validated as authored, with
        `default_analyzer`/`fallback_analyzers` DERIVED from `roles` so
        every existing runtime consumer of those two fields is unaffected.

    Configuring BOTH styles at once raises `ConfigError` outright -- see
    that branch below for why this deliberately has no precedence rule.
    """
    has_legacy_keys = "default_analyzer" in data or "fallback_analyzers" in data
    has_new_keys = "connections" in data or "roles" in data

    if has_legacy_keys and has_new_keys:
        raise ConfigError(
            "Configuration section 'providers' mixes legacy keys ('default_analyzer'/'fallback_analyzers') "
            "with new keys ('connections'/'roles'). Configure providers using exactly one style, not both -- "
            "see config/global.yaml's 'providers' section documentation."
        )

    if has_new_keys:
        connections = _parse_connections(data.get("connections", []))
        roles = _parse_roles(data.get("roles", {}), connections=connections)
        default_analyzer, fallback_analyzers = _derive_legacy_from_roles(connections, roles)
        return ProvidersConfig(
            default_analyzer=default_analyzer,
            fallback_analyzers=fallback_analyzers,
            connections=connections,
            roles=roles,
        )

    defaults = ProvidersConfig()
    default_analyzer = data.get("default_analyzer", defaults.default_analyzer)
    fallback_analyzers = data.get("fallback_analyzers", list(defaults.fallback_analyzers))

    if not isinstance(default_analyzer, str) or not default_analyzer.strip():
        raise ConfigError("Configuration field 'providers.default_analyzer' must be a non-empty string.")
    if not isinstance(fallback_analyzers, list) or not all(
        isinstance(item, str) for item in fallback_analyzers
    ):
        raise ConfigError("Configuration field 'providers.fallback_analyzers' must be a list of strings.")

    if known_providers is not None:
        for name in (default_analyzer, *fallback_analyzers):
            if name not in known_providers:
                raise ConfigError(
                    f"Unknown provider '{name}' in configuration. "
                    f"Known providers: {', '.join(sorted(known_providers))}."
                )

    connections, roles = _derive_connections_and_roles_from_legacy(default_analyzer, tuple(fallback_analyzers))

    return ProvidersConfig(
        default_analyzer=default_analyzer,
        fallback_analyzers=tuple(fallback_analyzers),
        connections=connections,
        roles=roles,
    )


def _project_creation_from_dict(data: dict[str, object]) -> ProjectCreationConfig:
    defaults = ProjectCreationConfig()
    default_location_id = data.get("default_location_id", defaults.default_location_id)
    default_relative_path = data.get("default_relative_path", defaults.default_relative_path)

    if default_location_id is not None and (
        not isinstance(default_location_id, str) or not default_location_id.strip()
    ):
        raise ConfigError(
            "Configuration field 'project_creation.default_location_id' must be a non-empty string or null."
        )
    if not isinstance(default_relative_path, str):
        raise ConfigError("Configuration field 'project_creation.default_relative_path' must be a string.")

    return ProjectCreationConfig(
        default_location_id=default_location_id,
        default_relative_path=default_relative_path,
    )


# ---------------------------------------------------------------------------
# Trusted user-local provider/billing overlay (Phase 4A M6) -- see module
# docstring "TRUSTED USER-LOCAL OVERLAY". This is a SEPARATE file/format
# (JSON, machine-written) from `config/global.yaml` (YAML, human/repo-
# authored); the two are merged, never confused for one another.
# ---------------------------------------------------------------------------


class _Unset:
    """Sentinel type for `load_config`'s `user_settings_path` parameter --
    see module docstring. Distinguishes "argument not supplied at all"
    from the meaningful value `None` ("explicitly no overlay")."""

    def __repr__(self) -> str:
        return "<unset>"


_UNSET = _Unset()


@dataclass(frozen=True)
class UserProviderOverlay:
    """The trusted user-local override, exactly as persisted at
    `default_user_settings_path()`. Every field is `None` when not
    overridden -- an all-`None` instance (the default, and what an absent
    file resolves to) changes nothing about the base/repo config it is
    merged on top of. Never carries a credential -- see module docstring.

    `connections`/`roles` are always overridden together (see
    `_parse_overlay_dict`'s "must define BOTH... together" check) --
    a partially-overridden provider topology is never representable here.
    """

    subscription_only: bool | None = None
    provider_metered_api_enabled: bool | None = None
    connections: tuple[ProviderConnectionConfig, ...] | None = None
    roles: ProviderRoleAssignments | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"schema_version": _USER_SETTINGS_SCHEMA_VERSION}
        billing: dict[str, object] = {}
        if self.subscription_only is not None:
            billing["subscription_only"] = self.subscription_only
        if self.provider_metered_api_enabled is not None:
            billing["provider_metered_api_enabled"] = self.provider_metered_api_enabled
        if billing:
            data["billing"] = billing
        if self.connections is not None and self.roles is not None:
            data["providers"] = {
                "connections": [c.to_dict() for c in self.connections],
                "roles": self.roles.to_dict(),
            }
        return data


def default_user_settings_path() -> Path:
    """`<ORCH_HOME>/provider-settings.json` -- the ONE trusted user-local
    location the M6 GUI may ever write provider/billing overrides to. Never
    creates the directory/file; see `save_user_provider_overlay`."""
    return get_orch_home() / _USER_SETTINGS_FILENAME


def _parse_overlay_dict(data: object, *, source_desc: str) -> UserProviderOverlay:
    """Strictly parse an already-loaded overlay JSON object (used by both
    `load_user_provider_overlay`, reading from disk, and
    `save_user_provider_overlay`, re-validating its own serialized form
    before ever writing it -- see that function). Raises `ConfigError` for
    anything malformed -- an overlay this trusted layer cannot confidently
    interpret is never partially trusted or silently ignored (see module
    docstring "TRUSTED USER-LOCAL OVERLAY").
    """
    if not isinstance(data, dict):
        raise ConfigError(f"{source_desc} must contain a JSON object.")

    schema_version = data.get("schema_version")
    if schema_version != _USER_SETTINGS_SCHEMA_VERSION:
        raise ConfigError(
            f"{source_desc} has schema_version {schema_version!r}, but this Orch version only understands "
            f"schema_version {_USER_SETTINGS_SCHEMA_VERSION}."
        )

    unexpected = sorted(set(data.keys()) - {"schema_version", "billing", "providers"})
    if unexpected:
        raise ConfigError(f"{source_desc} has unexpected field(s): {', '.join(unexpected)}.")

    billing_data = data.get("billing", {}) or {}
    if not isinstance(billing_data, dict):
        raise ConfigError(f"{source_desc} field 'billing' must be a mapping.")
    unexpected_billing = sorted(set(billing_data.keys()) - {"subscription_only", "provider_metered_api_enabled"})
    if unexpected_billing:
        raise ConfigError(f"{source_desc} has unexpected 'billing' field(s): {', '.join(unexpected_billing)}.")

    subscription_only = billing_data.get("subscription_only")
    if subscription_only is not None and not isinstance(subscription_only, bool):
        raise ConfigError(f"{source_desc} field 'billing.subscription_only' must be a boolean or absent.")
    provider_metered_api_enabled = billing_data.get("provider_metered_api_enabled")
    if provider_metered_api_enabled is not None and not isinstance(provider_metered_api_enabled, bool):
        raise ConfigError(f"{source_desc} field 'billing.provider_metered_api_enabled' must be a boolean or absent.")

    providers_data = data.get("providers")
    connections: tuple[ProviderConnectionConfig, ...] | None = None
    roles: ProviderRoleAssignments | None = None
    if providers_data is not None:
        if not isinstance(providers_data, dict):
            raise ConfigError(f"{source_desc} field 'providers' must be a mapping.")
        unexpected_providers = sorted(set(providers_data.keys()) - {"connections", "roles"})
        if unexpected_providers:
            raise ConfigError(f"{source_desc} has unexpected 'providers' field(s): {', '.join(unexpected_providers)}.")
        if "connections" not in providers_data or "roles" not in providers_data:
            raise ConfigError(
                f"{source_desc} field 'providers' must define BOTH 'connections' and 'roles' together, "
                "never one without the other (see UserProviderOverlay's docstring)."
            )
        connections = _parse_connections(providers_data["connections"])
        roles = _parse_roles(providers_data["roles"], connections=connections)

    return UserProviderOverlay(
        subscription_only=subscription_only,
        provider_metered_api_enabled=provider_metered_api_enabled,
        connections=connections,
        roles=roles,
    )


def load_user_provider_overlay(path: Path | str | None = None) -> UserProviderOverlay:
    """Read the trusted user-local overlay from `path` (default
    `default_user_settings_path()`). An absent file is simply "no
    overrides" (an all-`None` `UserProviderOverlay`) -- never an error;
    this is what makes M6 backward compatible for every existing user (see
    module docstring). A PRESENT but malformed file raises `ConfigError`
    (fail closed -- see `_parse_overlay_dict`).
    """
    resolved = Path(path) if path is not None else default_user_settings_path()
    if not resolved.exists():
        return UserProviderOverlay()
    try:
        raw = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Could not read user provider settings file '{resolved}': {exc}") from exc
    if not raw.strip():
        return UserProviderOverlay()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"User provider settings file '{resolved}' is not valid JSON: {exc}") from exc
    return _parse_overlay_dict(data, source_desc=f"User provider settings file '{resolved}'")


def save_user_provider_overlay(overlay: UserProviderOverlay, path: Path | str | None = None) -> None:
    """Atomically persist `overlay` -- validated BEFORE replacement by
    round-tripping it back through `_parse_overlay_dict` (the exact same
    strict parser `load_user_provider_overlay` uses), so a bug that could
    write something this module could not itself re-load is caught here,
    before it ever reaches disk, rather than on some later `load_config()`
    call. Uses the same tmp-file + `os.replace` atomic pattern as
    `orch.project_registry.ProjectRegistry._save` -- a crash mid-write
    leaves the previous, still-valid file in place, never a half-written
    one. Never writes a credential -- `UserProviderOverlay` has no field
    for one (see `orch.credentials.CredentialStore`, the sole secret
    store).
    """
    resolved = Path(path) if path is not None else default_user_settings_path()
    payload = overlay.to_dict()
    _parse_overlay_dict(payload, source_desc="Prepared user provider settings payload")

    resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = resolved.with_name(resolved.name + f".tmp-{uuid.uuid4().hex}")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, resolved)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _apply_user_overlay(base: "OrchConfig", overlay: UserProviderOverlay) -> "OrchConfig":
    """Merge `overlay` on top of `base` -- see module docstring "TRUSTED
    USER-LOCAL OVERLAY". `connections`/`roles` replace `base.providers`'
    pair WHOLESALE (never a field-by-field connection merge -- see
    `UserProviderOverlay`'s docstring); `default_analyzer`/
    `fallback_analyzers` are re-derived from the merged roles so every
    existing consumer of those two fields is unaffected. `project_creation`
    is untouched -- M6 has no GUI control for it.
    """
    billing = BillingConfig(
        subscription_only=(
            overlay.subscription_only if overlay.subscription_only is not None else base.billing.subscription_only
        ),
        allow_paid_fallback=base.billing.allow_paid_fallback,
        on_usage_limit=base.billing.on_usage_limit,
        provider_metered_api_enabled=(
            overlay.provider_metered_api_enabled
            if overlay.provider_metered_api_enabled is not None
            else base.billing.provider_metered_api_enabled
        ),
    )

    if overlay.connections is not None and overlay.roles is not None:
        default_analyzer, fallback_analyzers = _derive_legacy_from_roles(overlay.connections, overlay.roles)
        providers = ProvidersConfig(
            default_analyzer=default_analyzer,
            fallback_analyzers=fallback_analyzers,
            connections=overlay.connections,
            roles=overlay.roles,
        )
    else:
        providers = base.providers

    return OrchConfig(billing=billing, providers=providers, project_creation=base.project_creation)


def load_config(
    path: Path | str | None = None,
    *,
    validate_providers: bool = True,
    user_settings_path: Path | str | None | _Unset = _UNSET,
) -> OrchConfig:
    """Load Orch's runtime configuration.

    `path`, when given, is read directly -- this is how tests inject
    configuration without ever touching a real file (e.g. a `tmp_path`
    fixture file). When omitted, this looks for `config/global.yaml` next
    to Orch's own source checkout and falls back to `DEFAULT_CONFIG` if
    that cannot be found.

    Raises `ConfigError` (a controlled `OrchError`, never a raw
    parse/KeyError traceback) for structurally invalid values, and -- when
    `validate_providers` is True, the default -- for LEGACY provider names
    not known to `orch.providers.LEGACY_CONFIGURABLE_PROVIDER_NAMES`
    (deliberately smaller than `orch.providers.KNOWN_PROVIDER_NAMES`/
    `PROVIDERS`, the internal runtime registry).

    `user_settings_path` (Phase 4A M6) controls the TRUSTED USER-LOCAL
    OVERLAY -- see module docstring "TRUSTED USER-LOCAL OVERLAY" for the
    exact sentinel-vs-`None`-vs-explicit-path resolution rule. In short:
    plain `load_config()` merges the real ambient overlay; `load_config(a_
    test_path)` does NOT (deterministic, isolated); passing
    `user_settings_path=` explicitly (a path, or `None`) always wins.
    """
    resolved_path = Path(path) if path is not None else _find_repo_config_path()

    data: dict[str, object]
    if resolved_path is None:
        data = {}
    else:
        try:
            raw = resolved_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Could not read configuration file '{resolved_path}': {exc}") from exc
        try:
            loaded = yaml.safe_load(raw) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"Configuration file '{resolved_path}' is not valid YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"Configuration file '{resolved_path}' must contain a YAML mapping.")
        data = loaded

    known_providers: frozenset[str] | None = None
    if validate_providers:
        # LEGACY `default_analyzer`/`fallback_analyzers` validation uses
        # `LEGACY_CONFIGURABLE_PROVIDER_NAMES` -- deliberately SMALLER than
        # `orch.providers.KNOWN_PROVIDER_NAMES`/`PROVIDERS` (the internal
        # runtime registry) -- so adding a new entry to that registry (e.g.
        # `"anthropic_api"`, Phase 4A M5) can never silently expand what a
        # plain legacy config string is allowed to activate. See
        # `orch.providers.LEGACY_CONFIGURABLE_PROVIDER_NAMES`'s own
        # docstring for why.
        from orch.providers import LEGACY_CONFIGURABLE_PROVIDER_NAMES

        known_providers = LEGACY_CONFIGURABLE_PROVIDER_NAMES

    billing_data = data.get("billing", {}) or {}
    providers_data = data.get("providers", {}) or {}
    project_creation_data = data.get("project_creation", {}) or {}
    if not isinstance(billing_data, dict):
        raise ConfigError("Configuration section 'billing' must be a mapping.")
    if not isinstance(providers_data, dict):
        raise ConfigError("Configuration section 'providers' must be a mapping.")
    if not isinstance(project_creation_data, dict):
        raise ConfigError("Configuration section 'project_creation' must be a mapping.")

    base = OrchConfig(
        billing=_billing_from_dict(billing_data),
        providers=_providers_from_dict(providers_data, known_providers=known_providers),
        project_creation=_project_creation_from_dict(project_creation_data),
    )

    # See module docstring "TRUSTED USER-LOCAL OVERLAY": an explicit `path`
    # with NO explicit `user_settings_path` deliberately stays isolated
    # (never touches ambient machine state) -- only plain `load_config()`,
    # or a caller that explicitly opts in via `user_settings_path=`, merges
    # the user-local overlay.
    if user_settings_path is _UNSET:
        resolved_user_settings_path = default_user_settings_path() if path is None else None
    else:
        resolved_user_settings_path = Path(user_settings_path) if user_settings_path is not None else None

    if resolved_user_settings_path is None:
        return base

    overlay = load_user_provider_overlay(resolved_user_settings_path)
    return _apply_user_overlay(base, overlay)

"""Orch AI provider integrations.

Claude Code (`orch.providers.claude`) and Codex (`orch.providers.codex`)
are `ProjectAnalyzer` providers. Neither is a permanent hard dependency of
Orch's architecture: `PROVIDERS` is the one place that decides which
provider implementation a given name maps to, so a future provider can be
added by extending that mapping, without changing project initialization,
the CLI, or `orch.providers.router`.

`DEFAULT_ANALYZER_NAME` mirrors `config/global.yaml`'s
``providers.default_analyzer`` key. Runtime provider *selection* (default
plus fallback order) is driven by `orch.config.load_config` and
`orch.providers.router.AnalyzerRouter`; this module only knows how to turn
a provider *name* into an instance.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from orch.errors import ProviderNotImplementedError
from orch.providers.anthropic_api import AnthropicApiAnalyzer
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
)
from orch.providers.claude import ClaudeCodeAnalyzer
from orch.providers.codex import CodexAnalyzer
from orch.providers.domain import ProviderConnectionType, ProviderVendor

if TYPE_CHECKING:
    # Type-only: `orch.providers` must never import `orch.config` at
    # runtime (see `create_analyzer_from_connection`'s docstring) --
    # `orch.config` already imports `orch.providers.domain` at module
    # level, so a runtime import in the other direction would create a
    # real coupling between the provider package and the global config
    # module for no reason beyond a type hint.
    from orch.config import ProviderConnectionConfig

DEFAULT_ANALYZER_NAME = "claude"

# The one place that maps a provider name to an implementation. Adding a
# future provider means adding an entry here, not changing any caller.
# NOTE: this is the INTERNAL runtime registry -- it is deliberately NOT the
# same set of names `config/global.yaml`'s LEGACY `default_analyzer`/
# `fallback_analyzers` fields accept; see `LEGACY_CONFIGURABLE_PROVIDER_NAMES`
# below for why those are kept separate.
PROVIDERS: dict[str, type[ProjectAnalyzer]] = {
    "claude": ClaudeCodeAnalyzer,
    "codex": CodexAnalyzer,
    "anthropic_api": AnthropicApiAnalyzer,
}

KNOWN_PROVIDER_NAMES: frozenset[str] = frozenset(PROVIDERS)

# The names LEGACY `providers.default_analyzer`/`providers.fallback_analyzers`
# configuration (see `orch.config._providers_from_dict`) accepts -- kept
# DELIBERATELY SMALLER than `KNOWN_PROVIDER_NAMES`/`PROVIDERS`. Adding a
# new entry to `PROVIDERS` (e.g. `"anthropic_api"`, Phase 4A M5) must never
# silently expand what a plain legacy config string can activate: Anthropic
# API is activatable ONLY through the new-style `providers.connections`/
# `providers.roles` configuration model as `primary_worker` (see
# `orch.config`'s worker/manager-capability tables), never through a bare
# legacy name -- that is what prevents a Claude usage-limit/outage from
# ever silently reaching a provider-metered API call via
# `fallback_analyzers`. `create_analyzer("anthropic_api")` remains fully
# valid as a direct/internal/test construction seam; it is only the
# CONFIGURATION-FILE surface that stays frozen at "claude"/"codex".
LEGACY_CONFIGURABLE_PROVIDER_NAMES: frozenset[str] = frozenset({"claude", "codex"})

# Maps a CONNECTION's (vendor, connection_type) to the analyzer class that
# implements it -- the connection-aware counterpart to `PROVIDERS`'
# name-keyed lookup. `create_analyzer_from_connection` is what preserves a
# configured connection's own `.id` (e.g. "anthropic-api-work") all the
# way into the constructed analyzer, instead of collapsing to a shared
# synthetic default -- see that function's docstring.
_CONNECTION_PROVIDER_CLASS_BY_VENDOR_TYPE: dict[
    tuple[ProviderVendor, ProviderConnectionType], type[ProjectAnalyzer]
] = {
    (ProviderVendor.ANTHROPIC, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI): ClaudeCodeAnalyzer,
    (ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI): CodexAnalyzer,
    (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY): AnthropicApiAnalyzer,
}


def create_analyzer_from_connection(connection: "ProviderConnectionConfig", **kwargs: object) -> ProjectAnalyzer:
    """Construct a `ProjectAnalyzer` for a specific configured CONNECTION
    (see `orch.config.ProviderConnectionConfig`), preserving the
    connection's own `.id` end-to-end for credential lookup -- unlike
    `create_analyzer(name)`'s legacy, name-only resolution, which has no
    way to know which of several same-vendor connections it was asked
    for.

    Additive: does not replace `create_analyzer`/`PROVIDERS`, which remain
    fully supported for legacy `default_analyzer`/`fallback_analyzers`
    string resolution. `connection` is accessed purely by attribute
    (`.vendor`, `.connection_type`, `.id`) -- this module never imports
    `orch.config` at runtime (see the `TYPE_CHECKING` import above) to
    avoid coupling the provider package to the global config module.

    Raises `ProviderNotImplementedError` (a controlled `OrchError`) for a
    `(vendor, connection_type)` combination with no runtime implementation
    yet -- never silently substitutes a different provider.
    """
    key = (connection.vendor, connection.connection_type)
    provider_cls = _CONNECTION_PROVIDER_CLASS_BY_VENDOR_TYPE.get(key)
    if provider_cls is None:
        raise ProviderNotImplementedError(
            f"No runtime provider implementation for connection '{connection.id}' "
            f"(vendor={connection.vendor.value}, connection_type={connection.connection_type.value})."
        )
    resolved_kwargs = dict(kwargs)
    if provider_cls is AnthropicApiAnalyzer:
        resolved_kwargs["connection_id"] = connection.id
    return provider_cls(**resolved_kwargs)  # type: ignore[arg-type]


def create_analyzer(name: str | None = None, **kwargs: object) -> ProjectAnalyzer:
    """Construct a `ProjectAnalyzer` by name (defaults to Orch's default analyzer).

    Raises `ProviderNotImplementedError` (a controlled `OrchError`) for any
    name not present in `PROVIDERS`.
    """
    resolved_name = name or DEFAULT_ANALYZER_NAME
    provider_cls = PROVIDERS.get(resolved_name)
    if provider_cls is None:
        raise ProviderNotImplementedError(f"Provider '{resolved_name}' is not implemented yet.")
    return provider_cls(**kwargs)  # type: ignore[arg-type]


def create_default_analyzer() -> ProjectAnalyzer:
    """Construct Orch's default `ProjectAnalyzer` (Claude Code today)."""
    return create_analyzer(DEFAULT_ANALYZER_NAME)


__all__ = [
    "AnalysisRequest",
    "AnalysisResponse",
    "ProjectAnalyzer",
    "ProviderAvailability",
    "ProviderStatus",
    "AnthropicApiAnalyzer",
    "ClaudeCodeAnalyzer",
    "CodexAnalyzer",
    "PROVIDERS",
    "KNOWN_PROVIDER_NAMES",
    "LEGACY_CONFIGURABLE_PROVIDER_NAMES",
    "DEFAULT_ANALYZER_NAME",
    "create_analyzer",
    "create_analyzer_from_connection",
    "create_default_analyzer",
]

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

from orch.errors import ProviderNotImplementedError
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
)
from orch.providers.claude import ClaudeCodeAnalyzer
from orch.providers.codex import CodexAnalyzer

DEFAULT_ANALYZER_NAME = "claude"

# The one place that maps a provider name to an implementation. Adding a
# future provider means adding an entry here, not changing any caller.
PROVIDERS: dict[str, type[ProjectAnalyzer]] = {
    "claude": ClaudeCodeAnalyzer,
    "codex": CodexAnalyzer,
}

KNOWN_PROVIDER_NAMES: frozenset[str] = frozenset(PROVIDERS)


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
    "ClaudeCodeAnalyzer",
    "CodexAnalyzer",
    "PROVIDERS",
    "KNOWN_PROVIDER_NAMES",
    "DEFAULT_ANALYZER_NAME",
    "create_analyzer",
    "create_default_analyzer",
]

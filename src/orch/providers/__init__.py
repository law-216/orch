"""Orch AI provider integrations.

Claude Code (`orch.providers.claude`) is the first `ProjectAnalyzer`
provider. It is not a permanent hard dependency of Orch's architecture:
`create_analyzer`/`create_default_analyzer` are the one place that decides
which provider implementation a given name maps to, so a future Codex (or
other) provider can be added by extending that mapping, without changing
project initialization or the CLI.

`DEFAULT_ANALYZER_NAME` mirrors `config/global.yaml`'s
``providers.default_analyzer`` key, which is documentation-only (like that
file's `permissions` section) -- this constant is the actual source of
truth Orch code uses today.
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

DEFAULT_ANALYZER_NAME = "claude"


def create_analyzer(name: str | None = None, **kwargs: object) -> ProjectAnalyzer:
    """Construct a `ProjectAnalyzer` by name (defaults to Orch's default analyzer).

    This is the one place that maps a provider name to an implementation.
    Adding a future provider (e.g. Codex) means adding a branch here, not
    changing any caller.
    """
    resolved_name = name or DEFAULT_ANALYZER_NAME
    if resolved_name == "claude":
        return ClaudeCodeAnalyzer(**kwargs)  # type: ignore[arg-type]
    raise ProviderNotImplementedError(f"Provider '{resolved_name}' is not implemented yet.")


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
    "DEFAULT_ANALYZER_NAME",
    "create_analyzer",
    "create_default_analyzer",
]

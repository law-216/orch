"""Generic, vendor-agnostic helpers for parsing a provider's raw text response.

Deliberately tiny and free of any vendor-specific knowledge (no Claude,
Codex, or Anthropic-API-specific logic) -- every worker provider adapter
(`orch.providers.claude`, `orch.providers.codex` via
`orch.providers.codex_account`, `orch.providers.anthropic_api`) shares this
ONE implementation rather than each maintaining its own copy. See Phase 4A
M5's "no Anthropic->Codex module dependency" requirement: this module sits
at a lower, shared layer that no vendor-specific adapter depends on another
vendor-specific adapter to reach.
"""

from __future__ import annotations


def strip_markdown_fence(text: str) -> str:
    """Strip a single leading/trailing ``` fence, if present.

    Every provider prompt built by `orch.providers.prompt` explicitly
    instructs the model not to use fences; this is a small, defensive
    allowance for that instruction being followed imperfectly. It never
    substitutes for strict JSON parsing and schema validation -- those
    still run on whatever this returns.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        if first_newline != -1:
            stripped = stripped[first_newline + 1 :]
        if stripped.endswith("```"):
            stripped = stripped[:-3]
    return stripped.strip()

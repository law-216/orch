"""Bounded, secret-redacted diagnostic text for DURABLE persistence.

Provider adapters (`orch.providers.codex`, `orch.providers.openai_manager`,
`orch.providers.claude`) already bound their OWN `diagnostic` fields to a
fixed character count (`combined[:2000]`) before returning an
`AnalysisResponse`/`PlanResponse`/`ManagerResponse`/`ChangeGenerationResponse`.
That raw, provider-bounded text is fine to hold in memory for one process
and to show directly to the human driving `orch orchestrate` in a
terminal. It is NOT automatically safe to write, unmodified, into a
DURABLE, potentially long-lived and future-GUI-rendered record
(`orch.orchestration_session.OrchestrationEvent.detail`,
`orch.worker_result.WorkerResult.diagnostic`) -- both because it may be
far longer than a GUI snippet needs, and because CLI/tool stderr
occasionally echoes back command-line arguments or config values that
look secret-shaped even though Orch's own child-process environment
sanitization (see `orch.command_execution.sanitize_subprocess_environment`,
`orch.providers.codex_account.build_child_environment`) already stripped
the real credential from ever reaching that child process's environment.

`bounded_diagnostic` is the ONE function every durable-persistence call
site should route a raw provider diagnostic through before writing it to
disk. It is deliberately narrow: a length bound plus a conservative,
pattern-based redaction of token/key/secret-shaped substrings -- not a
general PII scrubber, and not a substitute for the environment-level
protection those other modules already provide.
"""

from __future__ import annotations

import re

DEFAULT_MAX_DIAGNOSTIC_CHARS = 500

_REDACTED_PLACEHOLDER = "[redacted]"

_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    # OpenAI/Anthropic-style secret key prefixes, e.g. "sk-...", "sk-ant-...".
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    # "Bearer <token>" style authorization headers.
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}", re.IGNORECASE),
    # key=value / "key: value" pairs whose key name looks credential-shaped.
    re.compile(
        r"\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|private[_-]?key|credential)s?"
        r"\s*[:=]\s*\S+",
        re.IGNORECASE,
    ),
    # Long opaque alphanumeric runs (32+ chars) -- plausibly a token/hash
    # rather than human-readable diagnostic prose. Applied last so any
    # match already replaced by a more specific pattern above is skipped.
    re.compile(r"\b[A-Za-z0-9_-]{32,}\b"),
)


def _redact(text: str) -> str:
    redacted = text
    for pattern in _REDACTION_PATTERNS:
        redacted = pattern.sub(_REDACTED_PLACEHOLDER, redacted)
    return redacted


def bounded_diagnostic(text: str, *, max_chars: int = DEFAULT_MAX_DIAGNOSTIC_CHARS) -> str:
    """Return `text`, redacted and truncated to `max_chars`, safe to persist
    durably. Returns `""` unchanged for empty input. Collapses internal
    whitespace runs (provider stdout/stderr is often multi-line/padded)
    into single spaces first, so the character bound applies to actual
    signal rather than padding.
    """
    if not text:
        return ""
    collapsed = " ".join(text.split())
    redacted = _redact(collapsed)
    if len(redacted) <= max_chars:
        return redacted
    return redacted[: max_chars - 1].rstrip() + "…"

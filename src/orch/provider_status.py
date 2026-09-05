"""Read-only, no-model-call provider/account status for the Orch dashboard.

Every check here is one already trusted elsewhere in Orch (`orch.providers
.claude.check_claude_subscription_auth`, `orch.providers.codex_account
.query_account_rate_limits`/`classify_account_rate_limits`) -- this module
adds no new detection logic, only aggregates their results into one small,
UI-agnostic status snapshot. It NEVER invokes a model (no `codex exec`, no
`claude` prompt, no `thread/start`/`turn/start`) -- only auth-status and
account/rate-limit reads, exactly the same read-only preflight Orch already
runs before a real call. It also never reports usage/token/dollar figures:
Orch has no reliable source for those without a paid/metered call, so the
dashboard must show "unavailable" rather than estimate.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from orch.config import load_config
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


@dataclass(frozen=True)
class ProviderStatusInfo:
    """One provider/role's dashboard status. Deliberately has NO usage,
    token, or dollar fields -- see module docstring.
    """

    provider_key: str
    display_name: str
    role: str
    status: str
    authenticated: bool | None
    subscription_type: str | None
    detail_message: str
    shared_account_with: str | None
    subscription_only: bool
    paid_fallback_allowed: bool


def _codex_account_check(*, subscription_only: bool) -> tuple[str, bool | None, str | None, str]:
    """Run the ONE shared Codex account/rate-limit read (no model call) and
    return `(status, authenticated, subscription_type, detail_message)`,
    reused for BOTH the "OpenAI / ChatGPT (Manager)" and "Codex (Fallback
    Worker)" entries -- they are backed by the same CLI login, so this is
    called exactly once, never twice.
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
    except Exception as exc:  # noqa: BLE001 -- one provider's failure must never break this endpoint.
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
    except Exception as exc:  # noqa: BLE001 -- one provider's failure must never break this endpoint.
        return "unavailable", None, None, f"Could not check Claude Code's authentication status: {exc}"

    logged_in = details.get("loggedIn")
    authenticated = logged_in if isinstance(logged_in, bool) else None
    subscription_type = details.get("subscriptionType")
    if is_safe:
        return "available", authenticated, subscription_type, "Claude Code is authenticated on a recognized subscription plan."
    status = "auth_required" if authenticated is not True else "billing_uncertain"
    return status, authenticated, subscription_type, reason


def describe_provider_status() -> tuple[ProviderStatusInfo, ...]:
    """The 3 providers Orch's roadmap orchestration can use, in a fixed,
    documented order: OpenAI/ChatGPT (Manager), Claude (Primary Worker),
    Codex (Fallback Worker). Every field is either a direct pass-through of
    an existing read-only check's result or a config value already loaded
    by `orch.config.load_config` -- nothing here is invented or estimated.
    """
    config = load_config()
    billing = config.billing

    codex_status, codex_auth, codex_plan, codex_message = _codex_account_check(
        subscription_only=billing.subscription_only
    )
    claude_status, claude_auth, claude_plan, claude_message = _claude_check()

    return (
        ProviderStatusInfo(
            provider_key="openai_manager", display_name="OpenAI / ChatGPT", role="Manager",
            status=codex_status, authenticated=codex_auth, subscription_type=codex_plan,
            detail_message=codex_message, shared_account_with="codex",
            subscription_only=billing.subscription_only, paid_fallback_allowed=billing.allow_paid_fallback,
        ),
        ProviderStatusInfo(
            provider_key="claude", display_name="Claude", role="Primary Worker",
            status=claude_status, authenticated=claude_auth, subscription_type=claude_plan,
            detail_message=claude_message, shared_account_with=None,
            subscription_only=billing.subscription_only, paid_fallback_allowed=billing.allow_paid_fallback,
        ),
        ProviderStatusInfo(
            provider_key="codex", display_name="Codex", role="Fallback Worker",
            status=codex_status, authenticated=codex_auth, subscription_type=codex_plan,
            detail_message=codex_message, shared_account_with="openai_manager",
            subscription_only=billing.subscription_only, paid_fallback_allowed=billing.allow_paid_fallback,
        ),
    )

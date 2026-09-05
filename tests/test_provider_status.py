"""Tests for `orch.provider_status` -- every check here fakes the
subprocess/JSON-RPC boundary (same injection pattern as
`tests/test_codex_account.py`/`tests/test_provider_claude.py`) so no real
Codex/Claude CLI, subprocess, or model call ever happens.
"""

from __future__ import annotations

import orch.provider_status as provider_status
from orch.providers.codex_account import AccountRateLimitResult


def _healthy_account_result() -> AccountRateLimitResult:
    return AccountRateLimitResult(
        available=True,
        account={"type": "chatgpt", "planType": "plus"},
        rate_limits_payload={
            "rateLimits": {"spendControlReached": False, "primary": {"usedPercent": 10}}
        },
    )


def test_both_providers_unavailable_when_codex_cli_missing(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert infos["openai_manager"].status == "unavailable"
    assert infos["codex"].status == "unavailable"
    assert infos["openai_manager"].authenticated is None
    assert infos["codex"].authenticated is None


def test_codex_and_manager_share_one_account_check(monkeypatch):
    """The SAME underlying Codex CLI login backs both the Manager and
    Fallback Worker roles -- `describe_provider_status` must call the
    account/rate-limit check exactly once and reuse it for both entries.
    """
    call_count = {"n": 0}

    def fake_which(name):
        return f"/usr/bin/{name}" if name == "codex" else None

    def fake_query(**kwargs):
        call_count["n"] += 1
        return _healthy_account_result()

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "query_account_rate_limits", fake_query)

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert call_count["n"] == 1
    assert infos["openai_manager"].status == "available"
    assert infos["codex"].status == "available"
    assert infos["openai_manager"].subscription_type == "plus"
    assert infos["codex"].subscription_type == "plus"
    assert infos["openai_manager"].shared_account_with == "codex"
    assert infos["codex"].shared_account_with == "openai_manager"


def test_codex_billing_uncertain_when_account_unavailable(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(
        provider_status, "query_account_rate_limits",
        lambda **kwargs: AccountRateLimitResult(available=False, error="app-server timed out"),
    )

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert infos["codex"].status == "billing_uncertain"
    assert infos["codex"].authenticated is None


def test_claude_unavailable_when_cli_missing(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert infos["claude"].status == "unavailable"
    assert infos["claude"].authenticated is None


def test_claude_available_when_subscription_auth_confirmed(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}" if name == "claude" else None

    def fake_check(*, executable, cwd, env, timeout_seconds):
        return True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "check_claude_subscription_auth", fake_check)

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert infos["claude"].status == "available"
    assert infos["claude"].authenticated is True
    assert infos["claude"].subscription_type == "pro"


def test_claude_auth_required_when_not_logged_in(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}" if name == "claude" else None

    def fake_check(*, executable, cwd, env, timeout_seconds):
        return False, "Claude Code is not logged in.", {"loggedIn": False, "authMethod": None, "subscriptionType": None}

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "check_claude_subscription_auth", fake_check)

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert infos["claude"].status == "auth_required"
    assert infos["claude"].authenticated is False


def test_one_provider_failure_does_not_break_the_others(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}"

    def raising_query(**kwargs):
        raise RuntimeError("boom")

    def fake_check(*, executable, cwd, env, timeout_seconds):
        return True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "query_account_rate_limits", raising_query)
    monkeypatch.setattr(provider_status, "check_claude_subscription_auth", fake_check)

    infos = {info.provider_key: info for info in provider_status.describe_provider_status()}

    assert infos["codex"].status == "unavailable"
    assert infos["claude"].status == "available"


def test_no_usage_or_token_fields_in_provider_status_dataclass():
    """Never invent usage/token/dollar figures -- see module docstring."""
    field_names = {f for f in provider_status.ProviderStatusInfo.__dataclass_fields__}
    forbidden = {"usage", "tokens", "dollars", "cost", "percent_used", "remaining_messages"}
    assert field_names.isdisjoint(forbidden)


def test_no_model_call_functions_are_ever_imported_or_used():
    """Static guard: this module must never have a model-invoking
    callable (e.g. a `ProjectAnalyzer`/`ManagerProvider` implementation,
    or `subprocess.run`/`Popen` used directly instead of the vetted
    read-only account/auth-check functions) bound in its own namespace.
    """
    module_names = set(vars(provider_status))
    forbidden = {"CodexAnalyzer", "ClaudeCodeAnalyzer", "OpenAIManagerProvider", "run_manager_decision", "subprocess"}
    assert module_names.isdisjoint(forbidden)

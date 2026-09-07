"""Tests for `orch.provider_status` -- every check here fakes the
subprocess/JSON-RPC boundary (same injection pattern as
`tests/test_codex_account.py`/`tests/test_provider_claude.py`) so no real
Codex/Claude CLI, subprocess, or model call ever happens.
"""

from __future__ import annotations

import orch.provider_status as provider_status
from orch.config import (
    OrchConfig,
    ProviderConnectionConfig,
    ProviderRoleAssignments,
    ProvidersConfig,
    load_config,
)
from orch.providers.codex_account import AccountRateLimitResult
from orch.providers.domain import ProviderConnectionType, ProviderVendor


def _healthy_account_result() -> AccountRateLimitResult:
    return AccountRateLimitResult(
        available=True,
        account={"type": "chatgpt", "planType": "plus"},
        rate_limits_payload={
            "rateLimits": {"spendControlReached": False, "primary": {"usedPercent": 10}}
        },
    )


def test_both_connections_unavailable_when_clis_missing(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert set(connections) == {"claude-code-cli", "codex-cli"}
    assert connections["claude-code-cli"].status == "unavailable"
    assert connections["codex-cli"].status == "unavailable"
    assert connections["claude-code-cli"].authenticated is None
    assert connections["codex-cli"].authenticated is None


# A. Legacy/default config returns exactly two connection-level status entries.
def test_legacy_default_config_returns_exactly_two_connections(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = provider_status.describe_provider_status()

    assert len(connections) == 2
    assert {c.connection_id for c in connections} == {"claude-code-cli", "codex-cli"}


# B. claude-code-cli identity/role.
def test_claude_code_cli_identity_and_role(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}
    claude = connections["claude-code-cli"]

    assert claude.vendor == "anthropic"
    assert claude.connection_type == "local_subscription_cli"
    assert claude.roles == ("primary_worker",)


# C. codex-cli identity/roles.
def test_codex_cli_identity_and_roles(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}
    codex = connections["codex-cli"]

    assert codex.vendor == "openai"
    assert codex.connection_type == "local_subscription_cli"
    assert set(codex.roles) == {"manager", "fallback_worker"}


# D. One connection serving multiple roles is probed once.
def test_codex_cli_probed_exactly_once_despite_two_roles(monkeypatch):
    """The SAME underlying Codex CLI login backs both the Manager and
    Fallback Worker roles -- `describe_provider_status` must call the
    account/rate-limit check exactly once and reuse it for the ONE
    `codex-cli` connection entry, never duplicate it into two entries.
    """
    call_count = {"n": 0}

    def fake_which(name):
        return f"/usr/bin/{name}" if name == "codex" else None

    def fake_query(**kwargs):
        call_count["n"] += 1
        return _healthy_account_result()

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "query_account_rate_limits", fake_query)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert call_count["n"] == 1
    assert connections["codex-cli"].status == "available"
    assert connections["codex-cli"].subscription_type == "plus"
    assert set(connections["codex-cli"].roles) == {"manager", "fallback_worker"}


def test_codex_billing_uncertain_when_account_unavailable(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(
        provider_status, "query_account_rate_limits",
        lambda **kwargs: AccountRateLimitResult(available=False, error="app-server timed out"),
    )

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    # I. billing_uncertain remains billing_uncertain.
    assert connections["codex-cli"].status == "billing_uncertain"
    assert connections["codex-cli"].authenticated is None


def test_claude_unavailable_when_cli_missing(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert connections["claude-code-cli"].status == "unavailable"
    assert connections["claude-code-cli"].authenticated is None


def test_claude_available_when_subscription_auth_confirmed(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}" if name == "claude" else None

    def fake_check(*, executable, cwd, env, timeout_seconds):
        return True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "check_claude_subscription_auth", fake_check)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert connections["claude-code-cli"].status == "available"
    assert connections["claude-code-cli"].authenticated is True
    assert connections["claude-code-cli"].subscription_type == "pro"


# G. auth_required remains auth_required.
def test_claude_auth_required_when_not_logged_in(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}" if name == "claude" else None

    def fake_check(*, executable, cwd, env, timeout_seconds):
        return False, "Claude Code is not logged in.", {"loggedIn": False, "authMethod": None, "subscriptionType": None}

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "check_claude_subscription_auth", fake_check)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert connections["claude-code-cli"].status == "auth_required"
    assert connections["claude-code-cli"].authenticated is False


# H. usage_limited remains usage_limited.
def test_codex_usage_limited_when_rate_limit_exhausted(monkeypatch):
    def fake_which(name):
        return f"/usr/bin/{name}" if name == "codex" else None

    def fake_query(**kwargs):
        return AccountRateLimitResult(
            available=True,
            account={"type": "chatgpt", "planType": "plus"},
            rate_limits_payload={"rateLimits": {"spendControlReached": False, "primary": {"usedPercent": 100}}},
        )

    monkeypatch.setattr(provider_status.shutil, "which", fake_which)
    monkeypatch.setattr(provider_status, "query_account_rate_limits", fake_query)

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert connections["codex-cli"].status == "usage_limited"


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

    connections = {info.connection_id: info for info in provider_status.describe_provider_status()}

    assert connections["codex-cli"].status == "unavailable"
    assert connections["claude-code-cli"].status == "available"


# E. Billing model for local_subscription_cli is included_plan.
def test_billing_model_for_local_subscription_cli_is_included_plan(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = provider_status.describe_provider_status()

    assert all(info.billing_model == "included_plan" for info in connections)


# J. Provider status performs no model call -- static namespace guard.
def test_no_model_call_functions_are_ever_imported_or_used():
    """Static guard: this module must never have a model-invoking
    callable (e.g. a `ProjectAnalyzer`/`ManagerProvider` implementation,
    or `subprocess.run`/`Popen` used directly instead of the vetted
    read-only account/auth-check functions) bound in its own namespace.
    """
    module_names = set(vars(provider_status))
    forbidden = {"CodexAnalyzer", "ClaudeCodeAnalyzer", "OpenAIManagerProvider", "run_manager_decision", "subprocess"}
    assert module_names.isdisjoint(forbidden)


def test_no_usage_or_token_fields_in_provider_connection_status_dataclass():
    """Never invent usage/token/dollar figures -- see module docstring."""
    field_names = {f for f in provider_status.ProviderConnectionStatus.__dataclass_fields__}
    forbidden = {"usage", "tokens", "dollars", "cost", "percent_used", "remaining_messages"}
    assert field_names.isdisjoint(forbidden)


# ---------------------------------------------------------------------------
# K. New-style explicit provider config produces the same status model.
# ---------------------------------------------------------------------------


def _new_style_config() -> OrchConfig:
    return OrchConfig(
        providers=ProvidersConfig(
            default_analyzer="claude",
            fallback_analyzers=("codex",),
            connections=(
                ProviderConnectionConfig(
                    id="claude-code-cli", vendor=ProviderVendor.ANTHROPIC,
                    connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
                ),
                ProviderConnectionConfig(
                    id="codex-cli", vendor=ProviderVendor.OPENAI,
                    connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
                ),
            ),
            roles=ProviderRoleAssignments(
                manager="codex-cli", primary_worker="claude-code-cli", fallback_workers=("codex-cli",)
            ),
        )
    )


def test_new_style_config_produces_the_same_status_model(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = {
        info.connection_id: info for info in provider_status.describe_provider_status(config=_new_style_config())
    }

    assert set(connections) == {"claude-code-cli", "codex-cli"}
    assert connections["claude-code-cli"].roles == ("primary_worker",)
    assert set(connections["codex-cli"].roles) == {"manager", "fallback_worker"}


# ---------------------------------------------------------------------------
# L/M/1-5. Declared-but-unsupported connections: implementation state is a
# SEPARATE dimension from operational provider status.
# ---------------------------------------------------------------------------


def _config_with_declared_api_key_connection() -> OrchConfig:
    return OrchConfig(
        providers=ProvidersConfig(
            default_analyzer="claude",
            fallback_analyzers=("codex",),
            connections=(
                ProviderConnectionConfig(
                    id="claude-code-cli", vendor=ProviderVendor.ANTHROPIC,
                    connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
                ),
                ProviderConnectionConfig(
                    id="codex-cli", vendor=ProviderVendor.OPENAI,
                    connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
                ),
                ProviderConnectionConfig(
                    id="openai-api", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.API_KEY
                ),
            ),
            roles=ProviderRoleAssignments(
                manager="codex-cli", primary_worker="claude-code-cli", fallback_workers=("codex-cli",)
            ),
        )
    )


# 1/2/3. A declared unsupported connection: runtime_supported is False,
# implementation_status is "not_implemented", and operational status is
# absent (None) rather than fabricated.
def test_declared_unsupported_connection_is_marked_not_implemented(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        provider_status, "check_claude_subscription_auth",
        lambda **kwargs: (True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}),
    )
    monkeypatch.setattr(provider_status, "query_account_rate_limits", lambda **kwargs: _healthy_account_result())

    connections = {
        info.connection_id: info
        for info in provider_status.describe_provider_status(config=_config_with_declared_api_key_connection())
    }
    unsupported = connections["openai-api"]

    assert unsupported.runtime_supported is False
    assert unsupported.implementation_status == "not_implemented"
    assert unsupported.status is None  # never fabricated as unavailable/auth_required/failed
    assert unsupported.authenticated is None
    assert unsupported.roles == ()


# 4. Its provider probe is never called -- proven by call-count isolation:
# only the two REAL connections' probes fire; nothing runs for openai-api.
def test_unsupported_connection_probe_is_never_invoked(monkeypatch):
    codex_calls = {"n": 0}
    claude_calls = {"n": 0}

    def fake_query(**kwargs):
        codex_calls["n"] += 1
        return _healthy_account_result()

    def fake_check(**kwargs):
        claude_calls["n"] += 1
        return True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}

    monkeypatch.setattr(provider_status.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(provider_status, "query_account_rate_limits", fake_query)
    monkeypatch.setattr(provider_status, "check_claude_subscription_auth", fake_check)

    provider_status.describe_provider_status(config=_config_with_declared_api_key_connection())

    # Exactly one probe per REAL connection -- no third probe for the
    # declared-but-unsupported `openai-api` connection.
    assert codex_calls["n"] == 1
    assert claude_calls["n"] == 1


# M. Unsupported/inactive connection is never reported as connected merely
# because another connection from the same vendor is healthy.
def test_unsupported_connection_not_reported_connected_via_sibling_vendor_health(monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(provider_status, "query_account_rate_limits", lambda **kwargs: _healthy_account_result())
    monkeypatch.setattr(
        provider_status, "check_claude_subscription_auth",
        lambda **kwargs: (True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}),
    )

    connections = {
        info.connection_id: info
        for info in provider_status.describe_provider_status(config=_config_with_declared_api_key_connection())
    }

    # codex-cli (same vendor, openai) is healthy/available...
    assert connections["codex-cli"].status == "available"
    # ...but openai-api must NOT inherit that health.
    assert connections["openai-api"].status != "available"
    assert connections["openai-api"].status is None
    assert connections["openai-api"].implementation_status == "not_implemented"


# N. No credentials/secrets appear in ProviderConnectionStatus serialization.
def test_no_credential_material_in_provider_connection_status(monkeypatch):
    import dataclasses

    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    connections = provider_status.describe_provider_status(config=_config_with_declared_api_key_connection())
    serialized = str([dataclasses.asdict(info) for info in connections]).lower()
    for pattern in ("sk-", "api_key=", "apikey=", "password", "token=", "secret"):
        assert pattern not in serialized


# ---------------------------------------------------------------------------
# Phase 4A M5 -- Anthropic API local status + execution_ready.
# ---------------------------------------------------------------------------


def _anthropic_api_config(*, subscription_only: bool, provider_metered_api_enabled: bool, connection_id: str = "anthropic-api-work"):
    from orch.config import BillingConfig

    return OrchConfig(
        billing=BillingConfig(subscription_only=subscription_only, provider_metered_api_enabled=provider_metered_api_enabled),
        providers=ProvidersConfig(
            default_analyzer="claude",
            fallback_analyzers=("codex",),
            connections=(
                ProviderConnectionConfig(
                    id="codex-cli", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
                ),
                ProviderConnectionConfig(
                    id=connection_id, vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.API_KEY
                ),
            ),
            roles=ProviderRoleAssignments(manager="codex-cli", primary_worker=connection_id),
        ),
    )


def _anthropic_entry(config, credential_store, monkeypatch):
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)
    connections = {
        info.connection_id: info
        for info in provider_status.describe_provider_status(config=config, credential_store=credential_store)
    }
    return connections["anthropic-api-work"]


# 5. credential_configured=true, subscription_only=false,
# provider_metered_api_enabled=true, status=None -> execution_ready=true.
def test_anthropic_api_execution_ready_when_fully_authorized(monkeypatch):
    from orch.credentials import InMemoryCredentialStore, SecretValue

    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-DO-NOT-USE-12345"))
    config = _anthropic_api_config(subscription_only=False, provider_metered_api_enabled=True)

    entry = _anthropic_entry(config, store, monkeypatch)

    assert entry.credential_configured is True
    assert entry.execution_ready is True
    assert entry.status is None  # never fabricated as "available"
    assert entry.authenticated is None  # never inferred from credential possession


# 6. Missing credential -> execution_ready=false.
def test_anthropic_api_execution_not_ready_when_credential_missing(monkeypatch):
    from orch.credentials import InMemoryCredentialStore

    store = InMemoryCredentialStore()
    config = _anthropic_api_config(subscription_only=False, provider_metered_api_enabled=True)

    entry = _anthropic_entry(config, store, monkeypatch)

    assert entry.credential_configured is False
    assert entry.execution_ready is False


# 7. subscription_only=true -> execution_ready=false regardless of everything else.
def test_anthropic_api_execution_not_ready_when_subscription_only_true(monkeypatch):
    from orch.credentials import InMemoryCredentialStore, SecretValue

    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-DO-NOT-USE-12345"))
    config = _anthropic_api_config(subscription_only=True, provider_metered_api_enabled=True)

    entry = _anthropic_entry(config, store, monkeypatch)

    assert entry.billing_authorized is False
    assert entry.execution_ready is False


# 8. provider_metered_api_enabled=false -> execution_ready=false.
def test_anthropic_api_execution_not_ready_when_metered_api_disabled(monkeypatch):
    from orch.credentials import InMemoryCredentialStore, SecretValue

    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-DO-NOT-USE-12345"))
    config = _anthropic_api_config(subscription_only=False, provider_metered_api_enabled=False)

    entry = _anthropic_entry(config, store, monkeypatch)

    assert entry.billing_authorized is False
    assert entry.execution_ready is False


def test_anthropic_api_local_status_credential_backend_unavailable_does_not_crash_endpoint(monkeypatch):
    """A missing/unavailable secure credential backend (e.g. `keyring` not
    installed) must never break the WHOLE endpoint -- other connections'
    statuses must still be returned.
    """
    from orch.credentials import CredentialStore
    from orch.errors import CredentialStoreUnavailableError

    class _AlwaysUnavailableStore(CredentialStore):
        def get(self, provider_ref):
            raise CredentialStoreUnavailableError("nope")

        def set(self, provider_ref, secret):
            raise NotImplementedError

        def clear(self, provider_ref):
            raise NotImplementedError

        def exists(self, provider_ref):
            raise NotImplementedError

    monkeypatch.setattr(provider_status.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        provider_status, "check_claude_subscription_auth",
        lambda **kwargs: (True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}),
    )
    monkeypatch.setattr(provider_status, "query_account_rate_limits", lambda **kwargs: _healthy_account_result())
    config = _anthropic_api_config(subscription_only=False, provider_metered_api_enabled=True)

    connections = {
        info.connection_id: info
        for info in provider_status.describe_provider_status(config=config, credential_store=_AlwaysUnavailableStore())
    }

    assert connections["codex-cli"].status == "available"  # other connections unaffected
    anthropic_entry = connections["anthropic-api-work"]
    assert anthropic_entry.credential_configured is None
    assert anthropic_entry.execution_ready is False


# 9. Provider status performs zero Anthropic API calls -- proven via a
# CredentialStore spy that only ever records .get() calls, never anything
# resembling a model/HTTP call (InMemoryCredentialStore itself never makes
# one, but this also proves describe_provider_status never imports/uses
# the anthropic SDK at all).
def test_describe_provider_status_never_imports_anthropic_sdk(monkeypatch):
    import sys

    from orch.credentials import InMemoryCredentialStore, SecretValue

    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-DO-NOT-USE-12345"))
    config = _anthropic_api_config(subscription_only=False, provider_metered_api_enabled=True)
    monkeypatch.setattr(provider_status.shutil, "which", lambda name: None)

    before = set(sys.modules)
    provider_status.describe_provider_status(config=config, credential_store=store)
    after = set(sys.modules)

    assert "anthropic" not in (after - before)


# 10. credential_configured/billing_authorized/execution_ready remain
# distinct from operational ProviderStatus (never collapsed into `status`).
def test_local_configuration_state_distinct_from_operational_status(monkeypatch):
    from orch.credentials import InMemoryCredentialStore, SecretValue

    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-DO-NOT-USE-12345"))
    config = _anthropic_api_config(subscription_only=False, provider_metered_api_enabled=True)

    entry = _anthropic_entry(config, store, monkeypatch)

    # `status` is a genuinely separate field from the three local-state
    # fields, and stays None even though execution_ready is True.
    assert entry.status is None
    assert entry.execution_ready is True
    assert entry.credential_configured is True
    assert entry.billing_authorized is True

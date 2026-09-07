from __future__ import annotations

import dataclasses

import pytest

from orch.providers import KNOWN_PROVIDER_NAMES, PROVIDERS, create_analyzer, create_default_analyzer
from orch.providers.claude import ClaudeCodeAnalyzer
from orch.providers.codex import CodexAnalyzer
from orch.providers.domain import ProviderConnectionType, ProviderIdentity, ProviderRole, ProviderVendor
from orch.providers.openai_manager import OpenAIManagerProvider


# ---------------------------------------------------------------------------
# A. ProviderVendor serialized values.
# ---------------------------------------------------------------------------


def test_provider_vendor_serialized_values() -> None:
    assert ProviderVendor.OPENAI.value == "openai"
    assert ProviderVendor.ANTHROPIC.value == "anthropic"
    assert isinstance(ProviderVendor.OPENAI, str)


def test_provider_vendor_is_appendable_without_breaking_existing_values() -> None:
    assert {member.value for member in ProviderVendor} == {"openai", "anthropic"}


# ---------------------------------------------------------------------------
# B. ProviderConnectionType serialized values.
# ---------------------------------------------------------------------------


def test_provider_connection_type_serialized_values() -> None:
    assert ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI.value == "local_subscription_cli"
    assert ProviderConnectionType.API_KEY.value == "api_key"
    assert ProviderConnectionType.BUSINESS.value == "business"
    assert ProviderConnectionType.ENTERPRISE.value == "enterprise"
    assert isinstance(ProviderConnectionType.API_KEY, str)


# ---------------------------------------------------------------------------
# C. ProviderRole serialized values.
# ---------------------------------------------------------------------------


def test_provider_role_serialized_values() -> None:
    assert ProviderRole.MANAGER.value == "manager"
    assert ProviderRole.PRIMARY_WORKER.value == "primary_worker"
    assert ProviderRole.FALLBACK_WORKER.value == "fallback_worker"
    assert isinstance(ProviderRole.MANAGER, str)


# ---------------------------------------------------------------------------
# D. ProviderIdentity construction/equality/immutability.
# ---------------------------------------------------------------------------


def test_provider_identity_construction_and_to_dict() -> None:
    identity = ProviderIdentity(
        vendor=ProviderVendor.ANTHROPIC,
        connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
        display_name="Claude Code",
    )
    assert identity.vendor is ProviderVendor.ANTHROPIC
    assert identity.connection_type is ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
    assert identity.display_name == "Claude Code"
    assert identity.to_dict() == {
        "vendor": "anthropic",
        "connection_type": "local_subscription_cli",
        "display_name": "Claude Code",
    }


def test_provider_identity_equality() -> None:
    first = ProviderIdentity(ProviderVendor.OPENAI, ProviderConnectionType.API_KEY, "OpenAI API")
    second = ProviderIdentity(ProviderVendor.OPENAI, ProviderConnectionType.API_KEY, "OpenAI API")
    third = ProviderIdentity(ProviderVendor.OPENAI, ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI, "OpenAI API")
    assert first == second
    assert first != third


def test_provider_identity_is_frozen() -> None:
    identity = ProviderIdentity(ProviderVendor.OPENAI, ProviderConnectionType.API_KEY, "OpenAI API")
    with pytest.raises(dataclasses.FrozenInstanceError):
        identity.display_name = "Something else"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# E/F/G. Concrete provider identities.
# ---------------------------------------------------------------------------


def test_claude_code_analyzer_identity() -> None:
    identity = ClaudeCodeAnalyzer.identity
    assert identity.vendor is ProviderVendor.ANTHROPIC
    assert identity.connection_type is ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
    assert identity.display_name


def test_codex_analyzer_identity() -> None:
    identity = CodexAnalyzer.identity
    assert identity.vendor is ProviderVendor.OPENAI
    assert identity.connection_type is ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
    assert identity.display_name


def test_openai_manager_provider_identity() -> None:
    identity = OpenAIManagerProvider.identity
    assert identity.vendor is ProviderVendor.OPENAI
    assert identity.connection_type is ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
    assert identity.display_name


# ---------------------------------------------------------------------------
# H. Existing provider names remain unchanged.
# ---------------------------------------------------------------------------


def test_existing_provider_names_unchanged() -> None:
    assert ClaudeCodeAnalyzer.name == "claude"
    assert ClaudeCodeAnalyzer().name == "claude"
    assert CodexAnalyzer.name == "codex"
    assert CodexAnalyzer().name == "codex"
    assert OpenAIManagerProvider.name == "openai"
    assert OpenAIManagerProvider().name == "openai"


# ---------------------------------------------------------------------------
# I. Existing provider registry/create_analyzer behavior remains unchanged.
# ---------------------------------------------------------------------------


def test_provider_registry_unchanged() -> None:
    # M5 additively registers "anthropic_api" (see orch.providers.anthropic_api)
    # alongside these two -- this test proves "claude"/"codex" specifically
    # remain byte-for-byte unchanged, not that the registry is closed to
    # future additions.
    assert PROVIDERS["claude"] is ClaudeCodeAnalyzer
    assert PROVIDERS["codex"] is CodexAnalyzer
    assert {"claude", "codex"} <= KNOWN_PROVIDER_NAMES


def test_create_analyzer_unchanged() -> None:
    assert isinstance(create_analyzer("claude"), ClaudeCodeAnalyzer)
    assert isinstance(create_analyzer("codex"), CodexAnalyzer)
    assert isinstance(create_default_analyzer(), ClaudeCodeAnalyzer)

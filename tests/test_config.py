from pathlib import Path

import pytest
import yaml

from orch.config import (
    BillingConfig,
    OrchConfig,
    ProviderConnectionConfig,
    ProviderRoleAssignments,
    ProvidersConfig,
    load_config,
)
from orch.errors import ConfigError
from orch.providers.domain import ProviderConnectionType, ProviderVendor


def test_paid_fallback_disabled_by_default():
    config_path = Path(__file__).resolve().parent.parent / "config" / "global.yaml"
    with config_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    billing = config["billing"]
    assert billing["subscription_only"] is True
    assert billing["allow_paid_fallback"] is False
    assert billing["on_usage_limit"] == "wait_and_resume"


# ---------------------------------------------------------------------------
# 23-24. Default analyzer / fallback analyzer load correctly
# ---------------------------------------------------------------------------


def test_repo_config_file_loads_claude_as_default_analyzer():
    config_path = Path(__file__).resolve().parent.parent / "config" / "global.yaml"
    config = load_config(config_path)
    assert config.providers.default_analyzer == "claude"


def test_repo_config_file_loads_codex_as_fallback_analyzer():
    config_path = Path(__file__).resolve().parent.parent / "config" / "global.yaml"
    config = load_config(config_path)
    assert "codex" in config.providers.fallback_analyzers


def test_default_config_constant_matches_documented_defaults():
    assert OrchConfig().billing == BillingConfig(
        subscription_only=True, allow_paid_fallback=False, on_usage_limit="wait_and_resume"
    )
    assert OrchConfig().providers == ProvidersConfig(default_analyzer="claude", fallback_analyzers=("codex",))


# ---------------------------------------------------------------------------
# 25-26. subscription_only / allow_paid_fallback default True/False
# ---------------------------------------------------------------------------


def test_billing_defaults_when_section_missing(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text("providers:\n  default_analyzer: claude\n", encoding="utf-8")
    config = load_config(config_path)
    assert config.billing.subscription_only is True
    assert config.billing.allow_paid_fallback is False
    assert config.billing.on_usage_limit == "wait_and_resume"


def test_explicit_missing_path_raises_config_error(tmp_path: Path):
    # An explicitly given path is a request to read that exact file -- a
    # missing file there is a real, reportable error, not a silent
    # fallback. (Silent fallback to DEFAULT_CONFIG only applies to the
    # auto-discovery case, when no `path` is given at all.)
    with pytest.raises(ConfigError):
        load_config(tmp_path / "does-not-exist.yaml")


def test_no_path_given_falls_back_to_documented_defaults_when_repo_config_not_found(monkeypatch):
    import orch.config as config_module

    monkeypatch.setattr(config_module, "_find_repo_config_path", lambda: None)
    config = load_config()
    assert config == OrchConfig()


# ---------------------------------------------------------------------------
# 27. Invalid provider name gives controlled error
# ---------------------------------------------------------------------------


def test_unknown_default_analyzer_raises_config_error(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text(
        "providers:\n  default_analyzer: not-a-real-provider\n  fallback_analyzers: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(config_path)


def test_unknown_fallback_analyzer_raises_config_error(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text(
        "providers:\n  default_analyzer: claude\n  fallback_analyzers: [not-a-real-provider]\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(config_path)


def test_validate_providers_false_skips_provider_validation(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text(
        "providers:\n  default_analyzer: not-a-real-provider\n  fallback_analyzers: []\n",
        encoding="utf-8",
    )
    config = load_config(config_path, validate_providers=False)
    assert config.providers.default_analyzer == "not-a-real-provider"


def test_invalid_billing_type_raises_config_error(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text("billing:\n  subscription_only: \"yes\"\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_path)


def test_malformed_yaml_raises_config_error(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text("billing: [this is not a mapping\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_path)


def test_non_mapping_yaml_raises_config_error(tmp_path: Path):
    config_path = tmp_path / "global.yaml"
    config_path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_path)


# ---------------------------------------------------------------------------
# 28. Config is injectable in tests (no real user file read)
# ---------------------------------------------------------------------------


def test_config_injectable_via_explicit_path(tmp_path: Path):
    config_path = tmp_path / "custom.yaml"
    config_path.write_text(
        "billing:\n"
        "  subscription_only: true\n"
        "  allow_paid_fallback: false\n"
        "  on_usage_limit: wait_and_resume\n"
        "providers:\n"
        "  default_analyzer: codex\n"
        "  fallback_analyzers: [claude]\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.providers.default_analyzer == "codex"
    assert config.providers.fallback_analyzers == ("claude",)


# ---------------------------------------------------------------------------
# Phase 4A M2 -- provider CONNECTION + ROLE configuration.
# ---------------------------------------------------------------------------


def _write_config(tmp_path: Path, text: str) -> Path:
    config_path = tmp_path / "global.yaml"
    config_path.write_text(text, encoding="utf-8")
    return config_path


_CLAUDE_CODE_CLI = ProviderConnectionConfig(
    id="claude-code-cli", vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
)
_CODEX_CLI = ProviderConnectionConfig(
    id="codex-cli", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
)


# A. Existing config/global.yaml parses unchanged, including its DERIVED
# connection/role model.
def test_repo_config_file_derives_canonical_legacy_connections_and_roles():
    config_path = Path(__file__).resolve().parent.parent / "config" / "global.yaml"
    config = load_config(config_path)
    assert config.providers.connections == (_CLAUDE_CODE_CLI, _CODEX_CLI)
    assert config.providers.roles == ProviderRoleAssignments(
        manager="codex-cli", primary_worker="claude-code-cli", fallback_workers=("codex-cli",)
    )


# B. No new connection/role section -> canonical legacy default resolution.
def test_absent_connections_and_roles_resolve_canonical_legacy_defaults(tmp_path: Path):
    config_path = _write_config(tmp_path, "providers:\n  default_analyzer: claude\n")
    config = load_config(config_path)
    assert config.providers.manager_connection == _CODEX_CLI
    assert config.providers.primary_worker_connection == _CLAUDE_CODE_CLI
    assert config.providers.fallback_worker_connections == (_CODEX_CLI,)


# C/D. Legacy default_analyzer/fallback_analyzers compatibility (repeated
# here, adjacent to the new connection/role tests, for clarity).
def test_legacy_default_analyzer_remains_claude(tmp_path: Path):
    config_path = _write_config(tmp_path, "providers:\n  default_analyzer: claude\n")
    assert load_config(config_path).providers.default_analyzer == "claude"


def test_legacy_fallback_analyzers_remains_codex(tmp_path: Path):
    config_path = _write_config(tmp_path, "providers:\n  default_analyzer: claude\n  fallback_analyzers: [codex]\n")
    assert load_config(config_path).providers.fallback_analyzers == ("codex",)


# E/F/G. New-style connections/roles parse correctly and resolve to the
# right connection objects.
_NEW_STYLE_CONFIG = """
providers:
  connections:
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: claude-code-cli
    fallback_workers:
      - codex-cli
"""


def test_new_style_connections_parse_correctly(tmp_path: Path):
    config_path = _write_config(tmp_path, _NEW_STYLE_CONFIG)
    config = load_config(config_path)
    assert config.providers.connections == (_CLAUDE_CODE_CLI, _CODEX_CLI)


def test_new_style_roles_parse_correctly(tmp_path: Path):
    config_path = _write_config(tmp_path, _NEW_STYLE_CONFIG)
    config = load_config(config_path)
    assert config.providers.roles == ProviderRoleAssignments(
        manager="codex-cli", primary_worker="claude-code-cli", fallback_workers=("codex-cli",)
    )


def test_new_style_role_references_resolve_to_correct_connection(tmp_path: Path):
    config_path = _write_config(tmp_path, _NEW_STYLE_CONFIG)
    config = load_config(config_path)
    assert config.providers.manager_connection == _CODEX_CLI
    assert config.providers.primary_worker_connection == _CLAUDE_CODE_CLI
    assert config.providers.fallback_worker_connections == (_CODEX_CLI,)
    assert config.providers.connection_by_id("claude-code-cli") == _CLAUDE_CODE_CLI
    assert config.providers.connection_by_id("does-not-exist") is None


def test_new_style_config_derives_legacy_compatible_names(tmp_path: Path):
    """`default_analyzer`/`fallback_analyzers` must still be populated so
    `orch.project_init.build_provider_chain` needs zero changes.
    """
    config_path = _write_config(tmp_path, _NEW_STYLE_CONFIG)
    config = load_config(config_path)
    assert config.providers.default_analyzer == "claude"
    assert config.providers.fallback_analyzers == ("codex",)


# H. Duplicate connection IDs are rejected.
def test_duplicate_connection_ids_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: codex-cli
""",
    )
    with pytest.raises(ConfigError, match="Duplicate provider connection id"):
        load_config(config_path)


# I. Unknown manager connection is rejected.
def test_unknown_manager_connection_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: does-not-exist
    primary_worker: codex-cli
""",
    )
    with pytest.raises(ConfigError, match="roles.manager.*unknown connection id"):
        load_config(config_path)


# J. Unknown primary worker connection is rejected.
def test_unknown_primary_worker_connection_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: does-not-exist
""",
    )
    with pytest.raises(ConfigError, match="roles.primary_worker.*unknown connection id"):
        load_config(config_path)


# K. Unknown fallback connection is rejected.
def test_unknown_fallback_connection_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: claude-code-cli
    fallback_workers:
      - does-not-exist
""",
    )
    with pytest.raises(ConfigError, match="roles.fallback_workers.*unknown connection id"):
        load_config(config_path)


# L. Duplicate fallback references are rejected.
def test_duplicate_fallback_references_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: claude-code-cli
    fallback_workers:
      - codex-cli
      - codex-cli
""",
    )
    with pytest.raises(ConfigError, match="fallback_workers.*duplicate connection id"):
        load_config(config_path)


# M. Unknown ProviderVendor is rejected.
def test_unknown_vendor_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: some-cli
      vendor: not-a-real-vendor
      connection_type: local_subscription_cli
  roles:
    manager: some-cli
    primary_worker: some-cli
""",
    )
    with pytest.raises(ConfigError, match="unknown vendor"):
        load_config(config_path)


# N. Unknown ProviderConnectionType is rejected.
def test_unknown_connection_type_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: some-cli
      vendor: openai
      connection_type: not-a-real-connection-type
  roles:
    manager: some-cli
    primary_worker: some-cli
""",
    )
    with pytest.raises(ConfigError, match="unknown connection_type"):
        load_config(config_path)


# O. Empty/invalid connection IDs are rejected.
@pytest.mark.parametrize("bad_id", ["", "Has-Upper", "has_underscore", "has space", "has/slash", "-leading-hyphen"])
def test_invalid_connection_ids_rejected(tmp_path: Path, bad_id: str):
    config_path = _write_config(
        tmp_path,
        f"""
providers:
  connections:
    - id: "{bad_id}"
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: "{bad_id}"
    primary_worker: "{bad_id}"
""",
    )
    with pytest.raises(ConfigError):
        load_config(config_path)


# P. No credential material is represented in serialized configuration.
_SECRET_LOOKING_SUBSTRINGS = ("sk-", "api_key", "apikey", "password", "token", "secret")


def test_serialized_provider_config_has_no_credential_material(tmp_path: Path):
    config_path = _write_config(tmp_path, _NEW_STYLE_CONFIG)
    config = load_config(config_path)
    serialized = str(config.providers.to_dict()).lower()
    for pattern in _SECRET_LOOKING_SUBSTRINGS:
        assert pattern not in serialized


# Q. New config can represent multiple connections for the same vendor.
def test_multiple_connections_for_the_same_vendor(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: openai-api
      vendor: openai
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: codex-cli
""",
    )
    config = load_config(config_path)
    vendors = {c.id: c.vendor for c in config.providers.connections}
    assert vendors == {"codex-cli": ProviderVendor.OPENAI, "openai-api": ProviderVendor.OPENAI}
    # The declared-but-unassigned api_key connection is NOT executable, but
    # merely declaring it is legal (see "CLARIFY FUTURE CONNECTION
    # REPRESENTATION" in this milestone's design) -- it is simply absent
    # from every role.
    assert "openai-api" not in (
        config.providers.roles.manager,
        config.providers.roles.primary_worker,
        *config.providers.roles.fallback_workers,
    )


# R. A single connection may legally be referenced by more than one role.
def test_single_connection_may_serve_multiple_roles(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: codex-cli
    fallback_workers:
      - codex-cli
""",
    )
    config = load_config(config_path)
    assert config.providers.roles.manager == "codex-cli"
    assert config.providers.roles.primary_worker == "codex-cli"
    assert config.providers.roles.fallback_workers == ("codex-cli",)


# ---------------------------------------------------------------------------
# Mixed legacy/new configuration -- deterministic rejection policy.
# ---------------------------------------------------------------------------


def test_mixed_legacy_and_new_config_is_rejected_default_analyzer_plus_connections(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  default_analyzer: claude
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: codex-cli
""",
    )
    with pytest.raises(ConfigError, match="mixes legacy keys"):
        load_config(config_path)


def test_mixed_legacy_and_new_config_is_rejected_fallback_analyzers_plus_roles(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  fallback_analyzers: [codex]
  roles:
    manager: codex-cli
    primary_worker: codex-cli
""",
    )
    with pytest.raises(ConfigError, match="mixes legacy keys"):
        load_config(config_path)


def test_mixed_legacy_and_new_config_rejected_even_when_values_would_agree(tmp_path: Path):
    """No implicit precedence, even if the legacy and new values happen to
    describe the same configuration -- see this milestone's documented
    "either/or, never both" policy.
    """
    config_path = _write_config(
        tmp_path,
        """
providers:
  default_analyzer: claude
  fallback_analyzers: [codex]
  connections:
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
  roles:
    manager: codex-cli
    primary_worker: claude-code-cli
    fallback_workers:
      - codex-cli
""",
    )
    with pytest.raises(ConfigError, match="mixes legacy keys"):
        load_config(config_path)


# ---------------------------------------------------------------------------
# Required architecture corrections: active role assignments must be
# runnable TODAY; unsupported connection types are declarable but inert.
# ---------------------------------------------------------------------------


_API_KEY_CONNECTION_YAML = """
providers:
  connections:
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: openai-api
      vendor: openai
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: claude-code-cli
    fallback_workers:
      - codex-cli
"""


# 1. An unassigned API_KEY connection parses successfully.
def test_unassigned_api_key_connection_parses_successfully(tmp_path: Path):
    config_path = _write_config(tmp_path, _API_KEY_CONNECTION_YAML)
    config = load_config(config_path)
    assert config.providers.connection_by_id("openai-api") == ProviderConnectionConfig(
        id="openai-api", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.API_KEY
    )


# 2. API_KEY assigned as primary_worker is rejected.
def test_api_key_connection_as_primary_worker_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: openai-api
      vendor: openai
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: openai-api
""",
    )
    with pytest.raises(ConfigError, match="no runnable PRIMARY WORKER implementation"):
        load_config(config_path)


# 3. API_KEY assigned as fallback_worker is rejected.
def test_api_key_connection_as_fallback_worker_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: openai-api
      vendor: openai
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: codex-cli
    fallback_workers:
      - openai-api
""",
    )
    with pytest.raises(ConfigError, match="not currently permitted as a FALLBACK WORKER"):
        load_config(config_path)


# 4. API_KEY assigned as manager is rejected.
def test_api_key_connection_as_manager_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: openai-api
      vendor: openai
      connection_type: api_key
  roles:
    manager: openai-api
    primary_worker: codex-cli
""",
    )
    with pytest.raises(ConfigError, match="no runnable MANAGER implementation"):
        load_config(config_path)


# 5/6. OpenAI LOCAL_SUBSCRIPTION_CLI may be manager, and simultaneously a
# fallback worker.
def test_openai_local_subscription_cli_may_be_manager_and_fallback_worker(tmp_path: Path):
    config_path = _write_config(tmp_path, _NEW_STYLE_CONFIG)
    config = load_config(config_path)
    assert config.providers.roles.manager == "codex-cli"
    assert "codex-cli" in config.providers.roles.fallback_workers


# 7. Anthropic LOCAL_SUBSCRIPTION_CLI may be a worker but is NOT silently
# accepted as manager.
def test_anthropic_local_subscription_cli_rejected_as_manager(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
  roles:
    manager: claude-code-cli
    primary_worker: claude-code-cli
""",
    )
    with pytest.raises(ConfigError, match="no runnable MANAGER implementation"):
        load_config(config_path)


# 8. validate_providers=False with an unknown legacy name must not raise
# AND must not fabricate a canonical claude/codex resolution.
def test_validate_providers_false_with_unknown_legacy_name_leaves_resolution_unavailable(tmp_path: Path):
    config_path = _write_config(
        tmp_path, "providers:\n  default_analyzer: not-a-real-provider\n  fallback_analyzers: []\n"
    )
    config = load_config(config_path, validate_providers=False)

    assert config.providers.default_analyzer == "not-a-real-provider"
    assert config.providers.connections is None
    assert config.providers.roles is None
    assert config.providers.connection_by_id("claude-code-cli") is None

    with pytest.raises(ConfigError, match="unavailable"):
        _ = config.providers.manager_connection
    with pytest.raises(ConfigError, match="unavailable"):
        _ = config.providers.primary_worker_connection
    with pytest.raises(ConfigError, match="unavailable"):
        _ = config.providers.fallback_worker_connections


def test_validate_providers_false_with_known_legacy_name_still_resolves(tmp_path: Path):
    """The escape hatch only affects NAME validation, not the rich model:
    a recognized name still resolves normally even with validation off.
    """
    config_path = _write_config(tmp_path, "providers:\n  default_analyzer: claude\n  fallback_analyzers: [codex]\n")
    config = load_config(config_path, validate_providers=False)
    assert config.providers.primary_worker_connection == _CLAUDE_CODE_CLI
    assert config.providers.fallback_worker_connections == (_CODEX_CLI,)


# ---------------------------------------------------------------------------
# Phase 4A M5 -- Anthropic API (anthropic + api_key) support.
# ---------------------------------------------------------------------------


def test_provider_metered_api_enabled_defaults_to_false():
    assert BillingConfig().provider_metered_api_enabled is False


def test_provider_metered_api_enabled_parses_from_yaml(tmp_path: Path):
    config_path = _write_config(tmp_path, "billing:\n  provider_metered_api_enabled: true\n")
    config = load_config(config_path)
    assert config.billing.provider_metered_api_enabled is True
    # subscription_only keeps its own independent default -- setting the
    # new flag never implicitly relaxes it.
    assert config.billing.subscription_only is True


def test_provider_metered_api_enabled_rejects_non_boolean(tmp_path: Path):
    config_path = _write_config(tmp_path, 'billing:\n  provider_metered_api_enabled: "yes"\n')
    with pytest.raises(ConfigError, match="provider_metered_api_enabled"):
        load_config(config_path)

_ANTHROPIC_API_WORK = ProviderConnectionConfig(
    id="anthropic-api-work", vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.API_KEY
)


def _new_style_anthropic_primary_worker_yaml(*, connection_id: str = "anthropic-api-work") -> str:
    return f"""
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: {connection_id}
      vendor: anthropic
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: {connection_id}
"""


# 1. Legacy default_analyzer="anthropic_api" is rejected in M5.
def test_legacy_default_analyzer_anthropic_api_rejected(tmp_path: Path):
    config_path = _write_config(tmp_path, "providers:\n  default_analyzer: anthropic_api\n")
    with pytest.raises(ConfigError, match="Unknown provider 'anthropic_api'"):
        load_config(config_path)


# 2. Legacy fallback_analyzers=["anthropic_api"] is rejected.
def test_legacy_fallback_analyzers_anthropic_api_rejected(tmp_path: Path):
    config_path = _write_config(
        tmp_path, "providers:\n  default_analyzer: claude\n  fallback_analyzers: [anthropic_api]\n"
    )
    with pytest.raises(ConfigError, match="Unknown provider 'anthropic_api'"):
        load_config(config_path)


def test_legacy_configurable_provider_names_stays_claude_and_codex_only():
    from orch.providers import LEGACY_CONFIGURABLE_PROVIDER_NAMES

    assert LEGACY_CONFIGURABLE_PROVIDER_NAMES == frozenset({"claude", "codex"})


def test_known_provider_names_includes_anthropic_api_but_legacy_set_does_not():
    from orch.providers import KNOWN_PROVIDER_NAMES, LEGACY_CONFIGURABLE_PROVIDER_NAMES

    assert "anthropic_api" in KNOWN_PROVIDER_NAMES
    assert "anthropic_api" not in LEGACY_CONFIGURABLE_PROVIDER_NAMES


# 3. New-style anthropic+api_key primary_worker is the ONLY supported path.
def test_new_style_anthropic_api_primary_worker_succeeds(tmp_path: Path):
    config_path = _write_config(tmp_path, _new_style_anthropic_primary_worker_yaml())
    config = load_config(config_path)
    assert config.providers.primary_worker_connection == _ANTHROPIC_API_WORK
    assert config.providers.default_analyzer == "anthropic_api"


# Anthropic API cannot be assigned manager (unchanged from before M5, but
# reconfirmed here since a manager-capability regression would otherwise
# silently create a paid-manager path).
def test_anthropic_api_still_rejected_as_manager(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: anthropic-api-work
      vendor: anthropic
      connection_type: api_key
  roles:
    manager: anthropic-api-work
    primary_worker: anthropic-api-work
""",
    )
    with pytest.raises(ConfigError, match="no runnable MANAGER implementation"):
        load_config(config_path)


# 6 (of the additional regression list). Anthropic API rejected as
# fallback_worker in M5.
def test_anthropic_api_rejected_as_fallback_worker(tmp_path: Path):
    config_path = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: claude-code-cli
      vendor: anthropic
      connection_type: local_subscription_cli
    - id: anthropic-api-work
      vendor: anthropic
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: claude-code-cli
    fallback_workers:
      - anthropic-api-work
""",
    )
    with pytest.raises(ConfigError, match="not currently permitted as a FALLBACK WORKER"):
        load_config(config_path)


def test_anthropic_api_primary_worker_capability_table_includes_it():
    from orch.config import _RUNTIME_PRIMARY_WORKER_CAPABLE_CONNECTIONS

    assert (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY) in _RUNTIME_PRIMARY_WORKER_CAPABLE_CONNECTIONS


def test_anthropic_api_fallback_worker_capability_table_excludes_it():
    from orch.config import _RUNTIME_FALLBACK_WORKER_CAPABLE_CONNECTIONS

    assert (ProviderVendor.ANTHROPIC, ProviderConnectionType.API_KEY) not in _RUNTIME_FALLBACK_WORKER_CAPABLE_CONNECTIONS


# Q. OpenAI API remains unsupported (neither primary nor fallback).
def test_openai_api_key_still_unsupported_as_primary_or_fallback(tmp_path: Path):
    primary_config = _write_config(
        tmp_path,
        """
providers:
  connections:
    - id: codex-cli
      vendor: openai
      connection_type: local_subscription_cli
    - id: openai-api
      vendor: openai
      connection_type: api_key
  roles:
    manager: codex-cli
    primary_worker: openai-api
""",
    )
    with pytest.raises(ConfigError, match="no runnable PRIMARY WORKER implementation"):
        load_config(primary_config)


# R. BUSINESS/ENTERPRISE remain unsupported for any role.
@pytest.mark.parametrize("connection_type", ["business", "enterprise"])
def test_business_and_enterprise_remain_unsupported_as_primary_worker(tmp_path: Path, connection_type: str):
    config_path = _write_config(
        tmp_path,
        f"""
providers:
  connections:
    - id: some-connection
      vendor: anthropic
      connection_type: {connection_type}
  roles:
    manager: some-connection
    primary_worker: some-connection
""",
    )
    with pytest.raises(ConfigError):
        load_config(config_path)

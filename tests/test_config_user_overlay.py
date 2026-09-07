"""Phase 4A M6 -- trusted user-local provider/billing overlay: sentinel
resolution rules (A-D), atomic persistence, and merge semantics.

Every test here uses an explicit `tmp_path`-rooted overlay file -- never the
real `default_user_settings_path()` -- so this suite can never depend on,
or leave behind, real per-user machine state.
"""

from __future__ import annotations

import json

import pytest

from orch.config import (
    ProviderConnectionConfig,
    ProviderRoleAssignments,
    UserProviderOverlay,
    load_config,
    load_user_provider_overlay,
    save_user_provider_overlay,
)
from orch.errors import ConfigError
from orch.providers.domain import ProviderConnectionType, ProviderVendor


def _write_base_yaml(tmp_path, *, subscription_only=True):
    path = tmp_path / "base.yaml"
    path.write_text(f"billing:\n  subscription_only: {str(subscription_only).lower()}\n", encoding="utf-8")
    return path


# --- A: production/default load sees user-local settings -------------------


def test_default_load_merges_ambient_overlay(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))
    overlay = UserProviderOverlay(subscription_only=False, provider_metered_api_enabled=True)
    from orch.config import default_user_settings_path

    save_user_provider_overlay(overlay, default_user_settings_path())

    config = load_config()

    assert config.billing.subscription_only is False
    assert config.billing.provider_metered_api_enabled is True


def test_default_load_unaffected_when_no_ambient_overlay_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home-empty"))

    config = load_config()

    assert config.billing.subscription_only is True
    assert config.billing.provider_metered_api_enabled is False


# --- B: explicit test/config path does NOT read ambient real settings ------


def test_explicit_path_ignores_ambient_overlay_even_if_present(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))
    from orch.config import default_user_settings_path

    save_user_provider_overlay(
        UserProviderOverlay(subscription_only=False, provider_metered_api_enabled=True),
        default_user_settings_path(),
    )
    base_yaml = _write_base_yaml(tmp_path, subscription_only=True)

    config = load_config(base_yaml)

    assert config.billing.subscription_only is True
    assert config.billing.provider_metered_api_enabled is False


# --- C: explicit base + explicit user_settings_path performs the merge -----


def test_explicit_base_and_explicit_overlay_path_merge(tmp_path):
    base_yaml = _write_base_yaml(tmp_path, subscription_only=True)
    overlay_path = tmp_path / "overlay.json"
    save_user_provider_overlay(
        UserProviderOverlay(subscription_only=False, provider_metered_api_enabled=True), overlay_path
    )

    config = load_config(base_yaml, user_settings_path=overlay_path)

    assert config.billing.subscription_only is False
    assert config.billing.provider_metered_api_enabled is True


def test_explicit_none_user_settings_path_means_no_overlay(tmp_path):
    overlay_path = tmp_path / "overlay.json"
    save_user_provider_overlay(
        UserProviderOverlay(subscription_only=False, provider_metered_api_enabled=True), overlay_path
    )

    config = load_config(user_settings_path=None)

    assert config.billing.subscription_only is True
    assert config.billing.provider_metered_api_enabled is False


# --- D: existing load_config(path) tests remain deterministic once a real
#        provider-settings.json exists ---------------------------------------


def test_existing_explicit_path_callers_deterministic_regardless_of_ambient_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))
    from orch.config import default_user_settings_path

    base_yaml = _write_base_yaml(tmp_path, subscription_only=True)

    result_before = load_config(base_yaml)
    save_user_provider_overlay(
        UserProviderOverlay(subscription_only=False, provider_metered_api_enabled=True),
        default_user_settings_path(),
    )
    result_after = load_config(base_yaml)

    assert result_before.billing.subscription_only == result_after.billing.subscription_only is True
    assert (
        result_before.billing.provider_metered_api_enabled
        == result_after.billing.provider_metered_api_enabled
        is False
    )


# --- Overlay persistence/parsing --------------------------------------------


def test_save_then_load_round_trips_exactly(tmp_path):
    path = tmp_path / "overlay.json"
    connections = (
        ProviderConnectionConfig(id="claude-code-cli", vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI),
        ProviderConnectionConfig(id="codex-cli", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI),
        ProviderConnectionConfig(id="anthropic-api-work", vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.API_KEY),
    )
    roles = ProviderRoleAssignments(manager="codex-cli", primary_worker="anthropic-api-work", fallback_workers=("codex-cli",))
    overlay = UserProviderOverlay(
        subscription_only=False, provider_metered_api_enabled=True, connections=connections, roles=roles
    )

    save_user_provider_overlay(overlay, path)
    loaded = load_user_provider_overlay(path)

    assert loaded == overlay


def test_absent_overlay_file_is_all_none(tmp_path):
    loaded = load_user_provider_overlay(tmp_path / "does-not-exist.json")
    assert loaded == UserProviderOverlay()


def test_malformed_json_raises_config_error(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text("not json{{{", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_user_provider_overlay(path)


def test_wrong_schema_version_raises_config_error(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text(json.dumps({"schema_version": 999}), encoding="utf-8")

    with pytest.raises(ConfigError):
        load_user_provider_overlay(path)


def test_unexpected_top_level_field_raises_config_error(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text(json.dumps({"schema_version": 1, "unexpected": True}), encoding="utf-8")

    with pytest.raises(ConfigError):
        load_user_provider_overlay(path)


def test_connections_without_roles_raises_config_error(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text(
        json.dumps({"schema_version": 1, "providers": {"connections": []}}), encoding="utf-8"
    )

    with pytest.raises(ConfigError, match="BOTH 'connections' and 'roles' together"):
        load_user_provider_overlay(path)


def test_roles_without_connections_raises_config_error(tmp_path):
    path = tmp_path / "overlay.json"
    path.write_text(
        json.dumps({"schema_version": 1, "providers": {"roles": {"manager": "codex-cli", "primary_worker": "claude-code-cli"}}}),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="BOTH 'connections' and 'roles' together"):
        load_user_provider_overlay(path)


def test_atomic_write_leaves_no_tmp_file_behind(tmp_path):
    path = tmp_path / "overlay.json"
    save_user_provider_overlay(UserProviderOverlay(subscription_only=False), path)

    remaining = list(tmp_path.iterdir())
    assert remaining == [path]


def test_save_validates_before_replacing_existing_valid_file(tmp_path, monkeypatch):
    """A bug that produced an unparseable payload must never destroy the
    previously-valid file -- see `save_user_provider_overlay`'s "validated
    BEFORE replacement"."""
    path = tmp_path / "overlay.json"
    save_user_provider_overlay(UserProviderOverlay(subscription_only=False), path)
    original_bytes = path.read_bytes()

    import orch.config as config_module

    def _boom(data, *, source_desc):
        raise ConfigError("simulated corruption")

    monkeypatch.setattr(config_module, "_parse_overlay_dict", _boom)

    with pytest.raises(ConfigError):
        save_user_provider_overlay(UserProviderOverlay(subscription_only=True), path)

    assert path.read_bytes() == original_bytes


# --- Billing hard-disable-even-if-base-authorizes (correction 1) -----------


def test_disable_overlay_wins_over_base_that_already_authorizes_metered_api(tmp_path):
    base_yaml = tmp_path / "base.yaml"
    base_yaml.write_text(
        "billing:\n  subscription_only: false\n  provider_metered_api_enabled: true\n", encoding="utf-8"
    )
    overlay_path = tmp_path / "overlay.json"
    save_user_provider_overlay(
        UserProviderOverlay(subscription_only=True, provider_metered_api_enabled=False), overlay_path
    )

    config = load_config(base_yaml, user_settings_path=overlay_path)

    assert config.billing.subscription_only is True
    assert config.billing.provider_metered_api_enabled is False


def test_disable_does_not_touch_allow_paid_fallback(tmp_path):
    base_yaml = tmp_path / "base.yaml"
    base_yaml.write_text("billing:\n  allow_paid_fallback: true\n", encoding="utf-8")
    overlay_path = tmp_path / "overlay.json"
    save_user_provider_overlay(
        UserProviderOverlay(subscription_only=True, provider_metered_api_enabled=False), overlay_path
    )

    config = load_config(base_yaml, user_settings_path=overlay_path)

    assert config.billing.allow_paid_fallback is True

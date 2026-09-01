from pathlib import Path

import pytest
import yaml

from orch.config import BillingConfig, OrchConfig, ProvidersConfig, load_config
from orch.errors import ConfigError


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

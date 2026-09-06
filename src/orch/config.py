"""Small, focused runtime configuration loader for Orch.

Loads the small set of settings Orch's provider selection and billing
policy currently need from ``config/global.yaml`` (or an injected override
path, so tests never need to read a real file). This is deliberately not a
general configuration framework: it only knows about the `billing` and
`providers` sections Orch uses today (see `config/global.yaml`).

Resolution order for the default (no explicit `path` given) case:
  1. `config/global.yaml` next to Orch's own source checkout, located the
     same best-effort way `orch.self_repository.find_orch_source_root`
     locates Orch's own root -- never by hard-coding a developer-machine
     path.
  2. If that cannot be found (e.g. Orch is running from an installed
     package copy with no repository layout nearby), fall back to
     `DEFAULT_CONFIG`, which mirrors `config/global.yaml`'s documented
     defaults.

Unknown provider names in `providers.default_analyzer` /
`providers.fallback_analyzers` raise `ConfigError` -- a controlled error,
never a raw KeyError/traceback -- validated against
`orch.providers.KNOWN_PROVIDER_NAMES`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from orch.errors import ConfigError

_CONFIG_RELATIVE_PATH = Path("config") / "global.yaml"
_PYPROJECT_FILENAME = "pyproject.toml"
_MAX_PARENT_SEARCH_DEPTH = 8


@dataclass(frozen=True)
class BillingConfig:
    """Orch's billing policy: subscription-only usage, never silent paid fallback."""

    subscription_only: bool = True
    allow_paid_fallback: bool = False
    on_usage_limit: str = "wait_and_resume"


@dataclass(frozen=True)
class ProvidersConfig:
    """Which analyzer provider Orch tries first, and in what fallback order."""

    default_analyzer: str = "claude"
    fallback_analyzers: tuple[str, ...] = ("codex",)


@dataclass(frozen=True)
class ProjectCreationConfig:
    """An optional, user-configured override for the "New Project" GUI's
    suggested default location (see `orch.project_location_service`).

    `default_location_id`, when set, MUST be one of the opaque location IDs
    `orch.project_location_service.list_locations` can produce (e.g.
    `"projects"`, `"home"`) -- never an absolute path or username. This
    config file is portable/repo-tracked (see `config/global.yaml`'s
    module docstring), so it can only ever reference a *logical* root, the
    same way the GUI itself does. `default_location_id=None` (the default)
    means "no override" -- `orch.project_location_service.select_default`
    falls through to its `~/Projects`-then-Home behavior instead.
    """

    default_location_id: str | None = None
    default_relative_path: str = ""


@dataclass(frozen=True)
class OrchConfig:
    """Orch's runtime configuration, as loaded by `load_config`."""

    billing: BillingConfig = BillingConfig()
    providers: ProvidersConfig = ProvidersConfig()
    project_creation: ProjectCreationConfig = ProjectCreationConfig()


DEFAULT_CONFIG = OrchConfig()


def _find_repo_config_path() -> Path | None:
    """Best-effort discovery of `config/global.yaml` next to Orch's own source.

    Mirrors `orch.self_repository.find_orch_source_root`'s walk-upward
    approach without hard-coding any developer-machine path. Returns None
    (never guesses) if no repository layout can be confidently located --
    callers fall back to `DEFAULT_CONFIG` in that case.
    """
    import orch

    candidate = Path(orch.__file__).resolve().parent
    for _ in range(_MAX_PARENT_SEARCH_DEPTH):
        pyproject_path = candidate / _PYPROJECT_FILENAME
        config_path = candidate / _CONFIG_RELATIVE_PATH
        if pyproject_path.is_file() and config_path.is_file():
            return config_path
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return None


def _billing_from_dict(data: dict[str, object]) -> BillingConfig:
    defaults = BillingConfig()
    subscription_only = data.get("subscription_only", defaults.subscription_only)
    allow_paid_fallback = data.get("allow_paid_fallback", defaults.allow_paid_fallback)
    on_usage_limit = data.get("on_usage_limit", defaults.on_usage_limit)

    if not isinstance(subscription_only, bool):
        raise ConfigError("Configuration field 'billing.subscription_only' must be a boolean.")
    if not isinstance(allow_paid_fallback, bool):
        raise ConfigError("Configuration field 'billing.allow_paid_fallback' must be a boolean.")
    if not isinstance(on_usage_limit, str) or not on_usage_limit.strip():
        raise ConfigError("Configuration field 'billing.on_usage_limit' must be a non-empty string.")

    return BillingConfig(
        subscription_only=subscription_only,
        allow_paid_fallback=allow_paid_fallback,
        on_usage_limit=on_usage_limit,
    )


def _providers_from_dict(
    data: dict[str, object], *, known_providers: frozenset[str] | None
) -> ProvidersConfig:
    defaults = ProvidersConfig()
    default_analyzer = data.get("default_analyzer", defaults.default_analyzer)
    fallback_analyzers = data.get("fallback_analyzers", list(defaults.fallback_analyzers))

    if not isinstance(default_analyzer, str) or not default_analyzer.strip():
        raise ConfigError("Configuration field 'providers.default_analyzer' must be a non-empty string.")
    if not isinstance(fallback_analyzers, list) or not all(
        isinstance(item, str) for item in fallback_analyzers
    ):
        raise ConfigError("Configuration field 'providers.fallback_analyzers' must be a list of strings.")

    if known_providers is not None:
        for name in (default_analyzer, *fallback_analyzers):
            if name not in known_providers:
                raise ConfigError(
                    f"Unknown provider '{name}' in configuration. "
                    f"Known providers: {', '.join(sorted(known_providers))}."
                )

    return ProvidersConfig(
        default_analyzer=default_analyzer,
        fallback_analyzers=tuple(fallback_analyzers),
    )


def _project_creation_from_dict(data: dict[str, object]) -> ProjectCreationConfig:
    defaults = ProjectCreationConfig()
    default_location_id = data.get("default_location_id", defaults.default_location_id)
    default_relative_path = data.get("default_relative_path", defaults.default_relative_path)

    if default_location_id is not None and (
        not isinstance(default_location_id, str) or not default_location_id.strip()
    ):
        raise ConfigError(
            "Configuration field 'project_creation.default_location_id' must be a non-empty string or null."
        )
    if not isinstance(default_relative_path, str):
        raise ConfigError("Configuration field 'project_creation.default_relative_path' must be a string.")

    return ProjectCreationConfig(
        default_location_id=default_location_id,
        default_relative_path=default_relative_path,
    )


def load_config(
    path: Path | str | None = None,
    *,
    validate_providers: bool = True,
) -> OrchConfig:
    """Load Orch's runtime configuration.

    `path`, when given, is read directly -- this is how tests inject
    configuration without ever touching a real file (e.g. a `tmp_path`
    fixture file). When omitted, this looks for `config/global.yaml` next
    to Orch's own source checkout and falls back to `DEFAULT_CONFIG` if
    that cannot be found.

    Raises `ConfigError` (a controlled `OrchError`, never a raw
    parse/KeyError traceback) for structurally invalid values, and -- when
    `validate_providers` is True, the default -- for provider names not
    known to `orch.providers.KNOWN_PROVIDER_NAMES`.
    """
    resolved_path = Path(path) if path is not None else _find_repo_config_path()

    data: dict[str, object]
    if resolved_path is None:
        data = {}
    else:
        try:
            raw = resolved_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Could not read configuration file '{resolved_path}': {exc}") from exc
        try:
            loaded = yaml.safe_load(raw) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"Configuration file '{resolved_path}' is not valid YAML: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"Configuration file '{resolved_path}' must contain a YAML mapping.")
        data = loaded

    known_providers: frozenset[str] | None = None
    if validate_providers:
        from orch.providers import KNOWN_PROVIDER_NAMES

        known_providers = KNOWN_PROVIDER_NAMES

    billing_data = data.get("billing", {}) or {}
    providers_data = data.get("providers", {}) or {}
    project_creation_data = data.get("project_creation", {}) or {}
    if not isinstance(billing_data, dict):
        raise ConfigError("Configuration section 'billing' must be a mapping.")
    if not isinstance(providers_data, dict):
        raise ConfigError("Configuration section 'providers' must be a mapping.")
    if not isinstance(project_creation_data, dict):
        raise ConfigError("Configuration section 'project_creation' must be a mapping.")

    return OrchConfig(
        billing=_billing_from_dict(billing_data),
        providers=_providers_from_dict(providers_data, known_providers=known_providers),
        project_creation=_project_creation_from_dict(project_creation_data),
    )

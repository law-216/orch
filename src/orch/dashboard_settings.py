"""Read-only Settings status for the Orch dashboard -- see `orch.ui_server`/
`orch.config`/`orch.permissions` for the real values this reshapes.

Every field here is sourced from an already-enforced piece of Orch state
(`orch.config.load_config`'s billing section, `orch.permissions
.OUTSIDE_PROJECT_ROOT_POLICY`, `orch.ui_server.is_loopback_host`) -- never
from `config/global.yaml`'s `permissions` section, which is documentation
only and not loaded/enforced by any code path (see that section's own
comment and `orch.permissions.OUTSIDE_PROJECT_ROOT_POLICY`'s docstring).
Showing that YAML in a dashboard would look authoritative while having no
causal connection to what Orch actually does.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.config import load_config
from orch.permissions import OUTSIDE_PROJECT_ROOT_POLICY
from orch.ui_server import is_loopback_host


@dataclass(frozen=True)
class SettingsStatus:
    host: str
    port: int
    is_loopback: bool
    subscription_only: bool
    allow_paid_fallback: bool
    on_usage_limit: str
    outside_project_access: str


def describe_settings_status(*, host: str, port: int) -> SettingsStatus:
    billing = load_config().billing
    return SettingsStatus(
        host=host,
        port=port,
        is_loopback=is_loopback_host(host),
        subscription_only=billing.subscription_only,
        allow_paid_fallback=billing.allow_paid_fallback,
        on_usage_limit=billing.on_usage_limit,
        outside_project_access=OUTSIDE_PROJECT_ROOT_POLICY,
    )

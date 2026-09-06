"""Provider-domain identity concepts, kept deliberately separate.

This module introduces the small, additive vocabulary Orch uses to describe
"what an AI provider is" without conflating independent concepts that a
future commercial provider architecture must be able to vary independently:

    - WHO the provider is (`ProviderVendor` -- e.g. Anthropic, OpenAI).
    - HOW Orch is authenticated/connected to it (`ProviderConnectionType`
      -- e.g. a local subscription-backed CLI today, an API key later).
    - WHAT job it is doing in a given orchestration run (`ProviderRole` --
      manager, primary worker, fallback worker).

`ProviderIdentity` bundles the first two (vendor + connection type) plus a
human-readable display name into one small, immutable value. Role is
deliberately NOT part of `ProviderIdentity`: role is an *assignment* of a
provider connection to a job (today decided by `orch.config`'s
`providers.default_analyzer`/`fallback_analyzers` and
`orch.orchestrator`'s manager wiring), not an intrinsic property of the
provider itself -- the same Claude Code connection could in principle be
assigned PRIMARY_WORKER or FALLBACK_WORKER without becoming a different
provider. Billing semantics (`orch.billing.BillingCategory`) are also
deliberately kept out of this module: a connection type strongly influences
which billing categories are possible, but the two are decided by different
code (this module is pure identity data; `orch.billing` and each provider's
auth/billing preflight decide what a given call would actually cost).

This module is domain data only. It does not change provider selection,
routing, authentication, or billing behavior -- see
`orch.providers.claude.ClaudeCodeAnalyzer`, `orch.providers.codex.CodexAnalyzer`,
and `orch.providers.openai_manager.OpenAIManagerProvider`, each of which
attaches an `identity` class attribute alongside their existing, unchanged
`name` string.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class ProviderVendor(str, Enum):
    """Which AI company/vendor a provider connection belongs to.

    A plain, appendable list -- adding a future vendor is a new member, never
    a change to an existing value's serialized form.
    """

    OPENAI = "openai"
    ANTHROPIC = "anthropic"


class ProviderConnectionType(str, Enum):
    """HOW Orch is authenticated/connected to a vendor, independent of which
    vendor it is or what role it plays.

    Only `LOCAL_SUBSCRIPTION_CLI` is actually implemented in provider
    execution as of this milestone (see `orch.providers.claude`/`codex`/
    `openai_manager`) -- `API_KEY`, `BUSINESS`, and `ENTERPRISE` are
    reserved, domain-only values for a future commercial provider
    architecture and have no execution path yet.
    """

    LOCAL_SUBSCRIPTION_CLI = "local_subscription_cli"
    API_KEY = "api_key"
    BUSINESS = "business"
    ENTERPRISE = "enterprise"


class ProviderRole(str, Enum):
    """The job a provider connection is assigned to do in a given
    orchestration run. Not part of `ProviderIdentity` -- see module
    docstring for why role is an assignment, not an identity property.
    """

    MANAGER = "manager"
    PRIMARY_WORKER = "primary_worker"
    FALLBACK_WORKER = "fallback_worker"


@dataclass(frozen=True)
class ProviderIdentity:
    """A provider connection's vendor + connection type + display name.

    Deliberately excludes role (see module docstring) and billing category
    (decided separately by `orch.billing`/each provider's own auth
    preflight, never inferred from identity alone). Frozen so an identity
    value can be safely shared/compared without risk of a caller mutating a
    class-level constant.
    """

    vendor: ProviderVendor
    connection_type: ProviderConnectionType
    display_name: str

    def to_dict(self) -> dict[str, str]:
        return {
            "vendor": self.vendor.value,
            "connection_type": self.connection_type.value,
            "display_name": self.display_name,
        }

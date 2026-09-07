"""Local preparation and AI analysis for Orch project initialization.

`prepare_project_initialization` implements the LOCAL FOUNDATION phase of
`orch init`: generic validation, project identity resolution, and a
read-only project snapshot, bundled into a `ProjectInitSession`. It never
writes `.orch/`, never registers the project in the global registry, and
never calls any AI provider.

`run_project_analysis` is a separate, optional layer built on top of an
existing session: it sends the session's snapshot to a single, directly
injected `ProjectAnalyzer` (or Orch's default, Claude Code, if none is
given) for read-only, structured analysis.

`run_project_analysis_with_fallback` is the richer, config-driven
counterpart the CLI actually uses: it runs the same snapshot through
Orch's full analyzer chain (primary, then fallbacks -- see
`orch.config.load_config` and `orch.providers.router.AnalyzerRouter`),
retrying and falling back automatically, and returns a `RoutedAnalysisResult`
describing every attempt made.

Both functions deliberately stop short of the full future workflow:

    orch init -> read-only snapshot -> AI analysis -> human review ->
    approval -> .orch/ created -> project registered globally

Neither function writes `.orch/`, registers the project, or executes any
command the analysis proposes. Registration only ever happens after a
future, approved initialization completes.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from orch.config import OrchConfig, load_config
from orch.errors import (
    ProjectAlreadyInitializedError,
    ProjectPathNotADirectoryError,
    ProjectPathNotFoundError,
    RegistryCorruptionError,
)
from orch.project_analysis import ProjectAnalysis
from orch.project_identity import ProjectIdentity, resolve_project_identity
from orch.project_profile import HumanAnswer
from orch.project_registry import ProjectRegistry
from orch.project_snapshot import ProjectSnapshot, build_project_snapshot
from orch.providers import create_analyzer, create_analyzer_from_connection, create_default_analyzer
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    ProjectAnalyzer,
    ReconciliationRequest,
)
from orch.providers.domain import ProviderConnectionType, ProviderVendor
from orch.providers.router import AnalyzerRouter, RetryPolicy, RoutedAnalysisResult


class InitStage(str, Enum):
    """Where a `ProjectInitSession` sits in the (future, multi-phase) init workflow."""

    LOCAL_PREPARATION_COMPLETE = "local_preparation_complete"


class RegistryStatus(str, Enum):
    """Read-only observation of whether this project is already registered."""

    NOT_REGISTERED = "not_registered"
    ALREADY_REGISTERED = "already_registered"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProjectInitSession:
    """Result of the local, read-only initialization-preparation phase.

    Building this session never modifies the target project: no `.orch/`
    directory is created, and the project is not added to the global
    registry.
    """

    identity: ProjectIdentity
    snapshot: ProjectSnapshot
    git_detected: bool
    proposed_name: str
    registry_status: RegistryStatus
    stage: InitStage
    warnings: tuple[str, ...]


def prepare_project_initialization(
    project_root: Path | str,
    *,
    registry: ProjectRegistry | None = None,
) -> ProjectInitSession:
    """Validate `project_root` and build a read-only initialization session.

    Steps:
      1. Resolve and validate the target directory.
      2. Confirm `.orch/` does not already exist (raises otherwise).
      3. Build the read-only project snapshot.
      4. Construct and return the typed `ProjectInitSession`.

    Raises `ProjectPathNotFoundError`, `ProjectPathNotADirectoryError`, or
    `ProjectAlreadyInitializedError` for ordinary, expected failure
    conditions. Does not register the project and does not call an AI
    provider.
    """
    identity = resolve_project_identity(project_root)

    if not identity.exists:
        raise ProjectPathNotFoundError(f"Project path does not exist: {identity.root}")
    if not identity.is_directory:
        raise ProjectPathNotADirectoryError(f"Project path is not a directory: {identity.root}")
    if identity.has_orch_dir:
        raise ProjectAlreadyInitializedError(
            f"'{identity.root}' already has an .orch/ directory and appears to be an "
            "initialized Orch project. Orch will not overwrite or merge an existing "
            "configuration. A future explicit reinitialization workflow will handle "
            "updating an already-initialized project. No changes were made."
        )

    snapshot = build_project_snapshot(identity.root)

    registry = registry if registry is not None else ProjectRegistry()
    warnings: list[str] = []
    registry_status = RegistryStatus.NOT_REGISTERED
    try:
        registry_status = (
            RegistryStatus.ALREADY_REGISTERED
            if registry.find_by_root(identity.root) is not None
            else RegistryStatus.NOT_REGISTERED
        )
    except RegistryCorruptionError as exc:
        registry_status = RegistryStatus.UNKNOWN
        warnings.append(f"Could not read the Orch project registry: {exc}")

    warnings.extend(snapshot.warnings)

    return ProjectInitSession(
        identity=identity,
        snapshot=snapshot,
        git_detected=snapshot.git_info.is_git_repo,
        proposed_name=identity.default_name,
        registry_status=registry_status,
        stage=InitStage.LOCAL_PREPARATION_COMPLETE,
        warnings=tuple(warnings),
    )


def run_project_analysis(
    session: ProjectInitSession,
    *,
    analyzer: ProjectAnalyzer | None = None,
    timeout_seconds: float = 120.0,
) -> AnalysisResponse:
    """Run AI project analysis for an already-prepared local init session.

    This is a distinct, optional layer on top of local preparation:
    `prepare_project_initialization` above remains local-only and never
    calls a provider. This function is what actually invokes Claude Code
    (or a future provider) with `session.snapshot`. Like local
    preparation, it never writes `.orch/`, never registers the project,
    and never executes any command the analysis proposes -- proposed
    commands are for a human to review, not to run.
    """
    resolved_analyzer = analyzer if analyzer is not None else create_default_analyzer()
    request = AnalysisRequest(snapshot=session.snapshot, timeout_seconds=timeout_seconds)
    return resolved_analyzer.analyze(request)


def _provider_specific_kwargs(
    name: str, config: OrchConfig, *, human_auto_reload_confirmed_off: bool = False
) -> dict[str, object]:
    """Constructor kwargs only a specific LEGACY provider NAME's class
    accepts -- used solely by `build_provider_chain`'s legacy fallback
    path (reachable only when `config.providers.connections`/`.roles` is
    `None`, the narrow `validate_providers=False` escape hatch; see that
    function). The connection-aware primary path uses
    `_provider_specific_kwargs_for_connection` instead, which is keyed by
    `(vendor, connection_type)` rather than a name string.

    Every provider shares `subscription_only`; a few need extra,
    provider-specific settings that not every `ProjectAnalyzer`
    implementation's constructor accepts (e.g. Claude's adapter has no
    concept of `allow_paid_fallback`). Kept as a tiny explicit mapping here
    -- not inside the generic, provider-agnostic router or the provider
    factory itself -- since this is ordinary constructor plumbing, not
    selection/failover logic.

    `human_auto_reload_confirmed_off` is likewise Codex-only (see
    `orch.providers.codex.CodexAnalyzer`'s identical constructor
    parameter) -- a HUMAN-supplied, session-scoped assertion, never a
    config default; this function only forwards whatever `build_provider_chain`
    was explicitly given, never invents or persists it.
    """
    if name == "codex":
        return {
            "allow_paid_fallback": config.billing.allow_paid_fallback,
            "human_auto_reload_confirmed_off": human_auto_reload_confirmed_off,
        }
    return {}


def _provider_specific_kwargs_for_connection(
    connection, config: OrchConfig, *, human_auto_reload_confirmed_off: bool = False
) -> dict[str, object]:
    """Connection-aware counterpart to `_provider_specific_kwargs`, keyed
    by `(vendor, connection_type)` instead of a legacy name string -- the
    kwargs a specific CONNECTED provider's class accepts, beyond the
    `subscription_only` every analyzer already shares (applied uniformly
    by `build_provider_chain` itself). `connection` is accessed purely by
    attribute (`.vendor`, `.connection_type`) -- see
    `orch.providers.create_analyzer_from_connection`'s identical
    attribute-only access pattern.
    """
    if (
        connection.vendor is ProviderVendor.OPENAI
        and connection.connection_type is ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
    ):
        return {
            "allow_paid_fallback": config.billing.allow_paid_fallback,
            "human_auto_reload_confirmed_off": human_auto_reload_confirmed_off,
        }
    if (
        connection.vendor is ProviderVendor.ANTHROPIC
        and connection.connection_type is ProviderConnectionType.API_KEY
    ):
        # See `orch.providers.anthropic_api`'s module docstring "BILLING IS
        # DOUBLY FAIL-CLOSED BY DEFAULT" -- `subscription_only` (applied
        # uniformly below) is the UMBRELLA gate; this is the SECOND,
        # connection-type-specific explicit authorization, read ONLY from
        # global config, never from project-generated content.
        return {"provider_metered_api_enabled": config.billing.provider_metered_api_enabled}
    return {}


def build_provider_chain(
    config: OrchConfig | None = None,
    *,
    analyzer_kwargs: dict[str, object] | None = None,
    human_auto_reload_confirmed_off: bool = False,
) -> list[ProjectAnalyzer]:
    """Build the ordered analyzer chain (primary, then fallbacks) from config.

    `config` defaults to `orch.config.load_config()`'s result (Orch's real
    configuration). `analyzer_kwargs` are passed through to every
    analyzer's constructor; `subscription_only` is taken from
    `config.billing.subscription_only` unless explicitly overridden.
    Duplicate connections (e.g. a fallback that repeats the primary) are
    collapsed to their first occurrence.

    CONNECTION-AWARE PRIMARY PATH (Phase 4A M5): when
    `config.providers.connections`/`.roles` are populated (true for every
    real, validated configuration -- see `orch.config.ProvidersConfig`),
    this builds the chain from `primary_worker_connection`/
    `fallback_worker_connections` -- REAL `ProviderConnectionConfig`
    objects, each constructed via
    `orch.providers.create_analyzer_from_connection` -- so a connection's
    own `.id` (e.g. `"anthropic-api-work"`) is preserved end-to-end into
    the analyzer for credential lookup, rather than collapsing to a
    shared synthetic default. For today's legacy-derived default
    configuration this produces the exact same classes with the exact
    same kwargs `create_analyzer("claude"/"codex")` always has -- only the
    construction path differs.

    LEGACY FALLBACK PATH: used only when `connections`/`roles` is `None`
    (the narrow `validate_providers=False` escape hatch -- see
    `orch.config._derive_connections_and_roles_from_legacy`) -- falls back
    to `create_analyzer(name)` by the plain `default_analyzer`/
    `fallback_analyzers` strings, exactly as before this milestone.

    `human_auto_reload_confirmed_off` is forwarded ONLY to an
    OpenAI+LOCAL_SUBSCRIPTION_CLI (Codex CLI) entry in the chain -- Claude's
    and the Anthropic API's constructors have no such parameter. Defaults
    to False, so every existing caller's behavior is unchanged unless it
    explicitly opts in (see `orch.orchestrator`'s `--confirm-auto-reload-off`
    wiring).
    """
    resolved_config = config if config is not None else load_config()
    base_kwargs: dict[str, object] = dict(analyzer_kwargs or {})
    base_kwargs.setdefault("subscription_only", resolved_config.billing.subscription_only)

    providers_config = resolved_config.providers
    if providers_config.connections is not None and providers_config.roles is not None:
        primary_connection = providers_config.primary_worker_connection
        connections_in_order = [primary_connection]
        seen_ids = {primary_connection.id}
        for connection in providers_config.fallback_worker_connections:
            if connection.id not in seen_ids:
                connections_in_order.append(connection)
                seen_ids.add(connection.id)

        analyzers: list[ProjectAnalyzer] = []
        for connection in connections_in_order:
            kwargs = {
                **_provider_specific_kwargs_for_connection(
                    connection, resolved_config, human_auto_reload_confirmed_off=human_auto_reload_confirmed_off
                ),
                **base_kwargs,
            }
            analyzers.append(create_analyzer_from_connection(connection, **kwargs))
        return analyzers

    # Legacy fallback path -- see docstring "LEGACY FALLBACK PATH".
    names: list[str] = [resolved_config.providers.default_analyzer]
    for name in resolved_config.providers.fallback_analyzers:
        if name not in names:
            names.append(name)

    analyzers = []
    for name in names:
        kwargs = {
            **_provider_specific_kwargs(name, resolved_config, human_auto_reload_confirmed_off=human_auto_reload_confirmed_off),
            **base_kwargs,
        }
        analyzers.append(create_analyzer(name, **kwargs))
    return analyzers


def run_project_analysis_with_fallback(
    session: ProjectInitSession,
    *,
    analyzers: list[ProjectAnalyzer] | None = None,
    config: OrchConfig | None = None,
    retry_policy: RetryPolicy | None = None,
    timeout_seconds: float = 120.0,
) -> RoutedAnalysisResult:
    """Run AI project analysis with Orch's generic provider selection/failover.

    This is the richer counterpart to `run_project_analysis` above: instead
    of a single provider, it runs `session.snapshot` through the full
    configured analyzer chain (primary, e.g. Claude, then fallbacks, e.g.
    Codex) via `orch.providers.router.AnalyzerRouter`, applying one retry
    for `INVALID_RESPONSE` per provider before moving on. Like
    `run_project_analysis`, it never writes `.orch/`, never registers the
    project, and never executes any command the analysis proposes.

    `analyzers`, when given, is used directly instead of building a chain
    from config -- this is how tests inject fake analyzers without ever
    invoking a real provider. `config` is injectable the same way for
    tests that want to exercise real config-driven chain construction
    without reading a user's real configuration file.
    """
    resolved_config = config if config is not None else load_config()
    resolved_analyzers = (
        analyzers if analyzers is not None else build_provider_chain(resolved_config)
    )
    router = AnalyzerRouter(
        resolved_analyzers,
        retry_policy=retry_policy,
        on_usage_limit_policy=resolved_config.billing.on_usage_limit,
    )
    request = AnalysisRequest(snapshot=session.snapshot, timeout_seconds=timeout_seconds)
    return router.run(request)


def reorder_analyzers_preferring(
    analyzers: list[ProjectAnalyzer], preferred_name: str | None
) -> list[ProjectAnalyzer]:
    """Move the analyzer named `preferred_name` to the front, if present.

    Generic over provider identity: matches purely by each analyzer's
    `.name` attribute (a plain string), never by class or type, so this
    works unchanged for any current or future `ProjectAnalyzer`
    implementation -- no Claude/Codex-specific branching. The relative
    order of every other analyzer is preserved untouched.

    A no-op (returns a shallow copy of `analyzers` in their given order)
    when `preferred_name` is falsy or does not match any analyzer in the
    list -- callers rely on this so that a preferred provider that is no
    longer configured (or wasn't found) simply falls through to normal,
    unmodified fallback order rather than raising or dropping providers.
    """
    if not preferred_name:
        return list(analyzers)
    preferred = [a for a in analyzers if a.name == preferred_name]
    if not preferred:
        return list(analyzers)
    rest = [a for a in analyzers if a.name != preferred_name]
    return preferred + rest


def run_reconciliation_with_fallback(
    session: ProjectInitSession,
    original_analysis: ProjectAnalysis,
    human_answers: tuple[HumanAnswer, ...],
    *,
    analyzers: list[ProjectAnalyzer] | None = None,
    config: OrchConfig | None = None,
    retry_policy: RetryPolicy | None = None,
    timeout_seconds: float = 120.0,
    preferred_provider_name: str | None = None,
) -> RoutedAnalysisResult:
    """Run the second-pass, human-answer reconciliation with the same
    provider selection/failover Orch uses for first-pass analysis.

    Mirrors `run_project_analysis_with_fallback` exactly, but for
    `ReconciliationRequest`/`AnalyzerRouter.run_reconciliation` instead of
    `AnalysisRequest`/`AnalyzerRouter.run` -- the analyzer chain
    construction (`build_provider_chain`) and the router's retry/fallback
    policy are reused, not duplicated, so reconciliation gets exactly the
    same failover behavior (including Codex's subscription/billing
    safeguards) that first-pass analysis does. `analyzers`, when given, is
    used directly instead of building a chain from config -- this is how
    tests inject fake analyzers, and how callers that already built a chain
    for the first-pass analysis (see `orch.cli`) reuse the same provider
    selection rather than re-deriving it. New provider instances are fine
    either way; only the resulting *order* matters here.

    `preferred_provider_name`, when given, should be the name of the
    provider that produced the SUCCESSFUL initial `ProjectAnalysis` (see
    `orch.interactive_init.run_interactive_initialization`, which threads
    this through from the analysis result). Reconciliation should not
    restart with the normally-configured primary provider merely because
    it is primary -- if a fallback provider is what actually succeeded the
    first time, it is tried first for reconciliation too (see
    `reorder_analyzers_preferring`). This only changes *order*; every
    retry rule and billing safeguard on the chosen analyzers is untouched,
    and if the preferred provider is unavailable/fails during
    reconciliation, the router falls through to the remaining configured
    providers exactly as it would for any other failure.
    """
    resolved_config = config if config is not None else load_config()
    resolved_analyzers = (
        analyzers if analyzers is not None else build_provider_chain(resolved_config)
    )
    resolved_analyzers = reorder_analyzers_preferring(resolved_analyzers, preferred_provider_name)
    router = AnalyzerRouter(
        resolved_analyzers,
        retry_policy=retry_policy,
        on_usage_limit_policy=resolved_config.billing.on_usage_limit,
    )
    request = ReconciliationRequest(
        original_analysis=original_analysis,
        human_answers=human_answers,
        snapshot=session.snapshot,
        timeout_seconds=timeout_seconds,
    )
    return router.run_reconciliation(request)

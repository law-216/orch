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
from orch.project_identity import ProjectIdentity, resolve_project_identity
from orch.project_registry import ProjectRegistry
from orch.project_snapshot import ProjectSnapshot, build_project_snapshot
from orch.providers import create_analyzer, create_default_analyzer
from orch.providers.base import AnalysisRequest, AnalysisResponse, ProjectAnalyzer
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


def _provider_specific_kwargs(name: str, config: OrchConfig) -> dict[str, object]:
    """Constructor kwargs only a specific provider's class accepts.

    Every provider shares `subscription_only`; a few need extra,
    provider-specific settings that not every `ProjectAnalyzer`
    implementation's constructor accepts (e.g. Claude's adapter has no
    concept of `allow_paid_fallback`). Kept as a tiny explicit mapping here
    -- not inside the generic, provider-agnostic router or the provider
    factory itself -- since this is ordinary constructor plumbing, not
    selection/failover logic.
    """
    if name == "codex":
        return {"allow_paid_fallback": config.billing.allow_paid_fallback}
    return {}


def build_provider_chain(
    config: OrchConfig | None = None,
    *,
    analyzer_kwargs: dict[str, object] | None = None,
) -> list[ProjectAnalyzer]:
    """Build the ordered analyzer chain (primary, then fallbacks) from config.

    `config` defaults to `orch.config.load_config()`'s result (Orch's real
    configuration). `analyzer_kwargs` are passed through to every
    analyzer's constructor; `subscription_only` is taken from
    `config.billing.subscription_only` unless explicitly overridden.
    Duplicate provider names (e.g. a fallback that repeats the primary)
    are collapsed to their first occurrence.
    """
    resolved_config = config if config is not None else load_config()
    base_kwargs: dict[str, object] = dict(analyzer_kwargs or {})
    base_kwargs.setdefault("subscription_only", resolved_config.billing.subscription_only)

    names: list[str] = [resolved_config.providers.default_analyzer]
    for name in resolved_config.providers.fallback_analyzers:
        if name not in names:
            names.append(name)

    analyzers: list[ProjectAnalyzer] = []
    for name in names:
        kwargs = {**_provider_specific_kwargs(name, resolved_config), **base_kwargs}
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

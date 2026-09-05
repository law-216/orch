"""Read-only task planning service layer for `orch plan`.

This is the reusable, provider-agnostic business logic behind `orch plan`
-- deliberately independent of any CLI rendering (see this phase's product
direction: the CLI is a thin presentation adapter, and a future GUI should
be able to drive the exact same functions). Nothing here prints, prompts
for input, or formats text for a terminal; it returns plain, structured
objects (`PlanningSession`, `orch.providers.router.RoutedPlanResult`,
`orch.state.PersistedPlan`) that any caller can render its own way.

Conceptual flow (see this phase's design notes):

    initialized project (orch.project_loader)
        -> fresh bounded ProjectSnapshot (orch.project_snapshot, rebuilt
           every time -- never the stale snapshot from `orch init`)
        -> AI structured planning (orch.providers.router.run_planning)
        -> deterministic Orch permission classification (orch.plan_permissions)
        -> local plan state (orch.state)

NO project modification or command execution occurs anywhere in this
module. The only write is `orch.state.save_plan`, confined to
`.orch/state/` in the already-initialized target project.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from orch.config import OrchConfig, load_config
from orch.permissions import ActionType
from orch.plan_model import ProjectPlan
from orch.plan_permissions import PlanStepPermission, classify_plan_steps
from orch.project_init import build_provider_chain
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_profile import HumanAnswer
from orch.project_snapshot import ProjectSnapshot, build_project_snapshot
from orch.providers.base import PlanRequest, ProjectAnalyzer
from orch.providers.router import AnalyzerRouter, RetryPolicy, RoutedPlanResult
from orch.snapshot_fingerprint import compute_snapshot_fingerprint
from orch.state import PersistedPlan, build_persisted_plan


@dataclass(frozen=True)
class PlanningSession:
    """A prepared, read-only planning request: a loaded project, a FRESH
    snapshot (built now, not reused from `orch init`), and the trusted
    human goal.

    `advisory_decomposition` is OPTIONAL and empty by default -- see
    `orch.providers.base.PlanRequest`'s identical field. It exists for
    `orch.orchestrator`'s manager/worker foundation, so an orchestration
    manager's AI-generated task decomposition can be handed to a provider
    as clearly-labeled, lower-trust advisory context WITHOUT ever being
    concatenated into `goal` itself (see `orch.worker_task`'s "HUMAN GOAL
    MUST REMAIN AUTHORITATIVE"). An ordinary `orch plan` call never sets
    this.
    """

    loaded_project: LoadedProject
    snapshot: ProjectSnapshot
    goal: str
    advisory_decomposition: str = ""
    # OPTIONAL, `None` by default -- see `orch.providers.base.PlanRequest.supported_action_types`.
    # A plain `orch plan` call never sets this; `orch.orchestrator` sets it
    # (for both freeform and roadmap modes) to
    # `orch.executor_capabilities.EXECUTOR_SUPPORTED_ACTION_TYPES` because
    # orchestration always intends to execute what it delegates.
    supported_action_types: "frozenset[ActionType] | None" = None
    # OPTIONAL, empty by default -- see `orch.providers.base.PlanRequest.human_answers`.
    human_answers: tuple[HumanAnswer, ...] = ()


def prepare_planning_session(
    project_root: Path | str,
    goal: str,
    *,
    advisory_decomposition: str = "",
    supported_action_types: "frozenset[ActionType] | None" = None,
    human_answers: tuple[HumanAnswer, ...] = (),
) -> PlanningSession:
    """Load the initialized project at `project_root` and build a fresh snapshot.

    Raises `orch.errors.ProjectNotInitializedError` if the project has not
    been initialized with `orch init` yet -- this function never runs
    `orch init` automatically. Raises `orch.errors.ProjectProfileCorruptionError`
    / `UnsupportedProfileSchemaVersionError` for a malformed/incompatible
    `.orch/project.yaml` (see `orch.project_loader`).
    """
    loaded = load_initialized_project(project_root)
    snapshot = build_project_snapshot(loaded.root)
    return PlanningSession(
        loaded_project=loaded,
        snapshot=snapshot,
        goal=goal,
        advisory_decomposition=advisory_decomposition,
        supported_action_types=supported_action_types,
        human_answers=human_answers,
    )


def run_planning_with_fallback(
    session: PlanningSession,
    *,
    analyzers: list[ProjectAnalyzer] | None = None,
    config: OrchConfig | None = None,
    retry_policy: RetryPolicy | None = None,
    timeout_seconds: float = 120.0,
) -> RoutedPlanResult:
    """Run AI task planning with Orch's generic provider selection/failover.

    Mirrors `orch.project_init.run_project_analysis_with_fallback` exactly,
    but for `PlanRequest`/`AnalyzerRouter.run_planning`: the same
    config-driven provider chain construction (`build_provider_chain`,
    unmodified) and the same retry/fallback policy (unmodified) apply to
    planning as to project analysis, so Codex's subscription/billing
    safeguards and the router's bounded `INVALID_RESPONSE` retry are
    identical here. There is no "preferred provider" for a brand-new plan
    (unlike reconciliation, which prefers whichever provider produced the
    original analysis) -- `analyzers` uses the normal configured order.

    `analyzers`, when given, is used directly instead of building a chain
    from config -- this is how tests inject fake analyzers without ever
    invoking a real provider.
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
    request = PlanRequest(
        goal=session.goal,
        project=session.loaded_project.profile,
        snapshot=session.snapshot,
        timeout_seconds=timeout_seconds,
        advisory_decomposition=session.advisory_decomposition,
        supported_action_types=session.supported_action_types,
        human_answers=session.human_answers,
    )
    return router.run_planning(request)


def finalize_plan(
    session: PlanningSession,
    routed: RoutedPlanResult,
) -> tuple[tuple[PlanStepPermission, ...], PersistedPlan]:
    """Classify a successful plan's steps and build its durable record.

    Callers must only call this when `routed.success` and `routed.plan` is
    set -- this never fabricates a plan. Permission classification is
    always freshly derived from Orch's own `PermissionEngine` (see
    `orch.plan_permissions.classify_plan_steps`), never from anything a
    provider claimed. Does not save anything to disk -- see
    `orch.state.save_plan`, called separately so a caller can decide
    whether/when to persist (e.g. skip persistence during a read-only
    self-repository run).
    """
    assert routed.success and routed.plan is not None
    plan: ProjectPlan = routed.plan

    decisions = classify_plan_steps(plan, session.loaded_project.root)
    fingerprint = compute_snapshot_fingerprint(session.snapshot, session.loaded_project.profile)
    persisted = build_persisted_plan(
        project_name=session.loaded_project.profile.project_name,
        project_root=str(session.loaded_project.root),
        goal=session.goal,
        provider_used=routed.provider_name or "",
        plan=plan,
        permissions=decisions,
        fingerprint=fingerprint,
        project_rules=session.loaded_project.profile.project_rules,
    )
    return decisions, persisted

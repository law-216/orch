"""Generic, provider-agnostic AI analyzer abstraction for Orch.

This module defines the small interface a "project analyzer" provider must
implement so Orch's initialization flow can ask an AI to produce a
structured, read-only analysis of an existing project -- without Orch's
core code depending on any single provider (Claude, Codex, or otherwise).

Claude Code (see `orch.providers.claude`) is the first implementation of
this interface. It is not a permanent hard dependency: a future Codex (or
other) provider implements the same `ProjectAnalyzer` interface and can be
selected instead, without changing `orch.project_init` or the CLI.

This module intentionally stays small -- just enough abstraction for a
second provider to slot in next milestone, not a general plugin framework.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum

from orch.permissions import ActionType
from orch.plan_model import ProjectPlan
from orch.project_analysis import ProjectAnalysis
from orch.project_profile import HumanAnswer, ProjectProfile
from orch.project_snapshot import ProjectSnapshot


class ProviderStatus(str, Enum):
    """The outcome of a single provider analysis attempt."""

    SUCCESS = "success"
    UNAVAILABLE = "unavailable"
    USAGE_LIMITED = "usage_limited"
    AUTH_REQUIRED = "auth_required"
    INVALID_RESPONSE = "invalid_response"
    FAILED = "failed"

    # The provider appears installed and authenticated, but Orch cannot
    # confidently confirm (see `orch.billing.BillingCategory`) that the next
    # request would draw only on usage already included in the user's
    # subscription rather than paid/flexible credits or an automatic credit
    # purchase. Distinct from AUTH_REQUIRED (not a login problem),
    # USAGE_LIMITED (not "out of quota"), UNAVAILABLE (the CLI IS available),
    # and FAILED (nothing was attempted or went wrong -- Orch deliberately
    # declined to try). In strict subscription-only mode this is a
    # human-approval-required condition, not a transient failure to retry.
    BILLING_UNCERTAIN = "billing_uncertain"


@dataclass(frozen=True)
class ProviderAvailability:
    """Whether a provider appears usable right now, and why not if not."""

    available: bool
    reason: str = ""


@dataclass(frozen=True)
class AnalysisRequest:
    """Input to a provider's project analysis.

    `snapshot` is the *only* project-derived input a provider may use --
    providers must not go back to disk and independently inspect the
    target project (note there is deliberately no project root path here).
    `timeout_seconds` bounds how long Orch waits for a single analysis
    attempt.
    """

    snapshot: ProjectSnapshot
    timeout_seconds: float = 120.0


@dataclass(frozen=True)
class ReconciliationRequest:
    """Input to a provider's second-pass reconciliation of human answers.

    Produced after a successful initial analysis and a completed human
    question round (see `orch.interactive_init`). Mirrors `AnalysisRequest`'s
    snapshot-only project-content boundary: `snapshot` is the only
    project-derived input a provider may use here either -- reconciliation
    must never re-read the target project independently. `original_analysis`
    is the AI's first-pass structured analysis; `human_answers` are the
    structured, human-provided factual clarifications gathered from the
    questionnaire. Both are Orch-controlled/human-provided structured data,
    not untrusted project content -- see `orch.providers.prompt` for how the
    reconciliation prompt keeps that boundary explicit anyway.
    """

    original_analysis: ProjectAnalysis
    human_answers: tuple[HumanAnswer, ...]
    snapshot: ProjectSnapshot
    timeout_seconds: float = 120.0


@dataclass(frozen=True)
class PlanRequest:
    """Input to a provider's read-only task planning.

    Mirrors `AnalysisRequest`/`ReconciliationRequest`'s snapshot-only
    project-content boundary: `snapshot` is the only project-derived input
    a provider may use -- providers must not go back to disk and
    independently inspect the target project. `goal` is the direct,
    trusted human task goal (see `orch.plan_model`'s module docstring for
    why it is never treated as untrusted). `project` is the already
    human-reviewed `ProjectProfile` loaded from `.orch/project.yaml` (see
    `orch.project_loader`) -- trusted, human-confirmed context, including
    `project.project_rules`, which may only ever *restrict* what a
    provider proposes, never grant it anything project rules cannot
    already do under Orch's global policy (see
    `orch.providers.prompt.build_planning_prompt`).

    `advisory_decomposition` is a SEPARATE, LOWER-TRUST channel from
    `goal` -- optional, empty (`""`) by default for every ordinary human
    `orch plan` call. It exists for `orch.orchestrator`'s manager/worker
    foundation: an orchestration manager is an AI, not the human, and its
    `orch.manager_decision.ManagerDecision` output must never be promoted
    to the SAME trust level as `goal` merely by being copied into the same
    string (see that module's "HUMAN GOAL MUST REMAIN AUTHORITATIVE").
    When non-empty, `orch.providers.prompt.build_planning_prompt` renders
    it in its own clearly delimited, explicitly-advisory block with its
    own security rules -- `goal` itself is NEVER modified to include it.
    """

    goal: str
    project: ProjectProfile
    snapshot: ProjectSnapshot
    timeout_seconds: float = 120.0
    advisory_decomposition: str = ""
    # OPTIONAL, empty by default -- see `orch.providers.prompt.build_planning_prompt`'s
    # `human_answers` parameter. Set by `orch.orchestrator` when re-planning
    # after a human answered a `human_decision_required` plan question this
    # SAME worker task previously raised (see `orch.question_classification`).
    # Never set for an ordinary `orch plan` call.
    human_answers: tuple[HumanAnswer, ...] = ()
    # OPTIONAL, `None` by default -- when a caller (see `orch.orchestrator`,
    # both freeform and roadmap modes) knows the plan will actually be
    # EXECUTED, it supplies the executor's real capability manifest (see
    # `orch.executor_capabilities.EXECUTOR_SUPPORTED_ACTION_TYPES`) here so
    # `orch.providers.prompt.build_planning_prompt` can advertise ONLY
    # those action types instead of the full `orch.permissions.ActionType`
    # vocabulary -- see that module's "SUPPORTED ACTION TYPES" for why this
    # directly addresses a worker repeatedly proposing action types the
    # executor refuses at execution time. `None` (a plain `orch plan` call,
    # never executed automatically) preserves today's full-vocabulary
    # prompt text byte-for-byte.
    supported_action_types: frozenset[ActionType] | None = None


@dataclass(frozen=True)
class PlanResponse:
    """The outcome of a provider task-planning attempt.

    Mirrors `AnalysisResponse` exactly, but for `ProjectPlan` instead of
    `ProjectAnalysis` -- see that class's docstring for field meanings.
    `plan` is only set when `status` is SUCCESS.
    """

    status: ProviderStatus
    provider_name: str = ""
    plan: ProjectPlan | None = None
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""

    @property
    def is_success(self) -> bool:
        return self.status is ProviderStatus.SUCCESS


@dataclass(frozen=True)
class AnalysisResponse:
    """The outcome of a provider analysis attempt.

    `analysis` is only set when `status` is SUCCESS. `session_id` is
    captured when the provider exposes one, for future layers (e.g.
    persistent coding sessions) to use -- this milestone does not act on
    it. `message` is safe to show to a human; `diagnostic` may hold
    additional raw detail for future logging and is not guaranteed to be
    presentable.
    """

    status: ProviderStatus
    provider_name: str = ""
    analysis: ProjectAnalysis | None = None
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""

    @property
    def is_success(self) -> bool:
        return self.status is ProviderStatus.SUCCESS


class ProjectAnalyzer(ABC):
    """A provider capable of producing a structured project analysis.

    Implementations must never execute anything in the target project and
    must only use the snapshot given in `AnalysisRequest` -- never read the
    target project from disk independently. `analyze` should not raise for
    ordinary, expected provider conditions (unavailable, usage-limited,
    unauthenticated, invalid response, other failure); those are all
    represented in the returned `AnalysisResponse.status` so callers can
    branch on data rather than catch a menu of exception types.
    """

    name: str

    @abstractmethod
    def check_availability(self) -> ProviderAvailability:
        """Return whether this provider appears installed/usable right now."""

    @abstractmethod
    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        """Run a single analysis attempt against `request.snapshot`."""

    @abstractmethod
    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        """Run a single reconciliation attempt, revising the original analysis.

        Implementations must incorporate `request.human_answers` as
        authoritative project facts (never as permission grants -- see
        `orch.providers.prompt.build_reconciliation_prompt`) and return an
        `AnalysisResponse` using the same `ProjectAnalysis` schema `analyze`
        uses. Like `analyze`, this must never execute anything in the target
        project and must only use `request.snapshot` -- never read the
        target project from disk independently.
        """

    @abstractmethod
    def plan(self, request: PlanRequest) -> PlanResponse:
        """Run a single read-only task-planning attempt.

        Implementations must never execute anything in the target project,
        must only use `request.snapshot` (never read the target project
        from disk independently), and must return a `PlanResponse` whose
        `plan` (when successful) validates via
        `orch.plan_model.parse_project_plan`. Implementations must NOT
        decide permission outcomes -- `PlanStep.proposed_action_type` is a
        proposal only; classification is Orch's exclusive responsibility
        (see `orch.plan_permissions`).
        """

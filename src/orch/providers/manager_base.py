"""Generic, provider-agnostic manager abstraction for Orch's orchestration layer.

Mirrors `orch.providers.base.ProjectAnalyzer` exactly, but for the MANAGER
role rather than the worker/analyzer role -- see `orch.orchestrator`'s
"SEPARATE ROLES". A `ManagerProvider` decides WHAT should happen next (via
a strict `orch.manager_decision.ManagerDecision`); it never itself mutates
a project file, runs a command, grants a permission, or approves a
`HUMAN_APPROVAL_REQUIRED` action -- there is no method on this interface
that could do any of those things, and `ManagerDecision`'s own closed
schema has no field for one either (see that module's docstring).

Reuses `orch.providers.base.ProviderAvailability`/`ProviderStatus`
directly rather than defining parallel manager-specific versions: both are
already fully generic over what kind of AI capability produced them (see
`ProviderStatus`'s own docstring), so a manager response can be told apart
from a worker/analyzer response by TYPE (`ManagerResponse` vs
`AnalysisResponse`/`PlanResponse`), not by needing a second status
vocabulary.

OpenAI/ChatGPT (`orch.providers.openai_manager.OpenAIManagerProvider`) is
the first implementation of this interface. Nothing about
`orch.orchestrator` depends on that specific implementation -- a future
second manager provider only needs to implement this interface, exactly
like a future third `ProjectAnalyzer` would.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from orch.manager_decision import ManagerDecision
from orch.orchestration_session import ExecutionSummary
from orch.project_profile import HumanAnswer, ProjectProfile
from orch.project_snapshot import ProjectSnapshot
from orch.providers.base import ProviderAvailability, ProviderStatus
from orch.worker_result import WorkerResult
from orch.worker_task import WorkerTask


@dataclass(frozen=True)
class ManagerGoalRequest:
    """Input to a manager's first decision: interpret a high-level goal.

    Mirrors `orch.providers.base.PlanRequest`'s exact trust boundaries:
    `goal` is the direct, trusted human goal; `project` is Orch's already
    human-reviewed project metadata; `snapshot` is the only project-derived
    input a provider may use (never re-read the target project from disk
    independently) and remains untrusted third-party content (see
    `orch.providers.manager_prompt`).

    `human_answers` is OPTIONAL, empty by default -- populated only when
    this is a RESUMED call after a human answered a `NEEDS_HUMAN_INPUT`
    question (see `orch.orchestrator`'s "HUMAN INPUT AUTHORITY"). Reuses
    `orch.project_profile.HumanAnswer` -- the same structurally-preserved,
    non-authority-escalating shape `orch init`'s reconciliation flow
    already uses (see `orch.providers.prompt.build_reconciliation_prompt`'s
    identical framing: authoritative facts, never permission grants).
    """

    goal: str
    project: ProjectProfile
    snapshot: ProjectSnapshot
    timeout_seconds: float = 120.0
    human_answers: tuple[HumanAnswer, ...] = ()


@dataclass(frozen=True)
class ManagerEvaluationRequest:
    """Input to a manager's second decision: evaluate a completed worker/execution result.

    `execution_summary` is Orch's OWN bounded, structured account of what
    actually happened (see `orch.orchestration_session.ExecutionSummary`)
    -- never raw unlimited logs (see this milestone's "MANAGER RESULT
    EVALUATION" requirement). `delegated_task`/`worker_result` are Orch's
    own already-validated records, not re-derived from anything the
    manager or worker claimed outside them. `human_answers` mirrors
    `ManagerGoalRequest.human_answers` exactly -- populated only when
    resuming after a human answered a mid-loop `NEEDS_HUMAN_INPUT`.
    """

    original_goal: str
    delegated_task: WorkerTask
    worker_result: WorkerResult
    execution_summary: ExecutionSummary
    project: ProjectProfile
    timeout_seconds: float = 120.0
    human_answers: tuple[HumanAnswer, ...] = ()


@dataclass(frozen=True)
class ManagerResponse:
    """The outcome of one manager decision attempt.

    Mirrors `orch.providers.base.PlanResponse`/`AnalysisResponse` exactly:
    `decision` is only set when `status` is `SUCCESS`, and is ALWAYS the
    result of `orch.manager_decision.parse_manager_decision`'s own strict
    parsing -- never a hand-built object trusting unvalidated provider
    JSON.
    """

    status: ProviderStatus
    provider_name: str = ""
    decision: ManagerDecision | None = None
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""

    @property
    def is_success(self) -> bool:
        return self.status is ProviderStatus.SUCCESS


class ManagerProvider(ABC):
    """A provider capable of producing strategic `ManagerDecision`s.

    Implementations must never execute anything in the target project,
    must never mutate a project file, run a command, or interpret/return
    anything resembling a permission or approval decision. `analyze_goal`/
    `evaluate_result` should not raise for ordinary, expected provider
    conditions (unavailable, usage-limited, unauthenticated, invalid
    response, billing-uncertain, other failure); those are all represented
    in the returned `ManagerResponse.status`, exactly like `ProjectAnalyzer`.
    """

    name: str

    @abstractmethod
    def check_availability(self) -> ProviderAvailability:
        """Return whether this manager provider appears usable right now."""

    @abstractmethod
    def analyze_goal(self, request: ManagerGoalRequest) -> ManagerResponse:
        """Interpret a high-level goal and decide the first bounded next step."""

    @abstractmethod
    def evaluate_result(self, request: ManagerEvaluationRequest) -> ManagerResponse:
        """Evaluate a completed worker/execution result and decide what happens next."""

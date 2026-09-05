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
from orch.orchestration_evidence import OrchestrationEvidence
from orch.orchestration_session import ExecutionSummary
from orch.project_profile import HumanAnswer, ProjectProfile
from orch.project_snapshot import ProjectSnapshot
from orch.providers.base import ProviderAvailability, ProviderStatus
from orch.roadmap_model import RoadmapDefinition
from orch.stage_decision import StageManagerDecision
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
    # See `orch.orchestration_evidence`'s module docstring -- Orch's own
    # computed, bounded account of everything it already knows about this
    # session (worker questions, human answers, file/command/rollback
    # evidence). Empty by construction for a session's FIRST goal call
    # (nothing has happened yet); non-empty on a resume.
    evidence: OrchestrationEvidence = OrchestrationEvidence()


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
    evidence: OrchestrationEvidence = OrchestrationEvidence()
    # See `orch.convergence`/this milestone's "STAGE CONVERGENCE": True
    # exactly when Orch itself has detected no material evidence progress
    # across the last several iterations for the SAME delegated objective.
    # When True, the prompt tells the manager explicitly that it may NOT
    # delegate another equivalent task -- see
    # `orch.providers.manager_prompt`'s "CONVERGENCE NOTICE". `False`
    # (default) renders byte-identical prompt output to before this field
    # existed.
    force_convergence_notice: bool = False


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


@dataclass(frozen=True)
class StageManagerGoalRequest:
    """Input to a stage-scoped manager's first decision for the CURRENT
    stage of a roadmap run -- the roadmap-mode counterpart of
    `ManagerGoalRequest`. See `orch.stage_decision` module docstring for
    why stage completion is a distinct, closed decision schema rather than
    a reinterpretation of `ManagerGoalRequest`/`ManagerDecision`.

    `roadmap` is the COMPLETE, immutable `orch.roadmap_model.RoadmapDefinition`
    -- read-only situational context (see `orch.providers.roadmap_prompt`,
    which renders every OTHER stage as `[COMPLETE]`/`[CURRENT]`/`[PENDING]`
    by id/title/objective only, never advisory text). A stage manager
    cannot act on any stage but `current_stage_id`: nothing in
    `StageManagerDecision`'s schema can reference another stage, skip
    ahead, or reorder anything -- see that module's docstring.

    `capability_manifest` is the executor's supported `ActionType` values
    (see `orch.executor_capabilities.executor_capability_values`) as a
    STRUCTURED field, not prose-only -- this milestone's "structured
    executor capability propagation" requirement. `prior_stage_summaries`/
    `prior_attempt_notes` are bounded, Orch-composed text (never AI output
    concatenated into `goal`-equivalent trust) -- see
    `orch.roadmap_state.StageRunRecord.completion_summary`/
    `StageAttempt.outcome_note`.
    """

    roadmap: RoadmapDefinition
    current_stage_id: str
    stage_index: int
    project: ProjectProfile
    snapshot: ProjectSnapshot
    capability_manifest: tuple[str, ...] = ()
    prior_stage_summaries: tuple[str, ...] = ()
    prior_attempt_notes: tuple[str, ...] = ()
    timeout_seconds: float = 120.0
    human_answers: tuple[HumanAnswer, ...] = ()
    evidence: OrchestrationEvidence = OrchestrationEvidence()


@dataclass(frozen=True)
class StageManagerEvaluationRequest:
    """Input to a stage-scoped manager's second decision -- the roadmap-mode
    counterpart of `ManagerEvaluationRequest`. Same "Orch's own observed
    ground truth" posture for `execution_summary` -- see that class's
    docstring.
    """

    roadmap: RoadmapDefinition
    current_stage_id: str
    stage_index: int
    original_goal: str
    delegated_task: WorkerTask
    worker_result: WorkerResult
    execution_summary: ExecutionSummary
    project: ProjectProfile
    capability_manifest: tuple[str, ...] = ()
    timeout_seconds: float = 120.0
    human_answers: tuple[HumanAnswer, ...] = ()
    evidence: OrchestrationEvidence = OrchestrationEvidence()
    force_convergence_notice: bool = False


@dataclass(frozen=True)
class StageManagerResponse:
    """The outcome of one stage-scoped manager decision attempt -- mirrors
    `ManagerResponse` field-for-field, `decision: StageManagerDecision | None`.
    """

    status: ProviderStatus
    provider_name: str = ""
    decision: StageManagerDecision | None = None
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""

    @property
    def is_success(self) -> bool:
        return self.status is ProviderStatus.SUCCESS


class ManagerProvider(ABC):
    """A provider capable of producing strategic `ManagerDecision`s (and,
    for stage-driven roadmap orchestration, `StageManagerDecision`s).

    Implementations must never execute anything in the target project,
    must never mutate a project file, run a command, or interpret/return
    anything resembling a permission or approval decision. No method here
    should raise for ordinary, expected provider conditions (unavailable,
    usage-limited, unauthenticated, invalid response, billing-uncertain,
    other failure); those are all represented in the returned response's
    `status`, exactly like `ProjectAnalyzer`.

    `analyze_stage_goal`/`evaluate_stage_result` share the SAME transport
    (billing preflight, subprocess invocation, CLI-capability checks,
    output parsing) as `analyze_goal`/`evaluate_result` in every
    implementation -- only the prompt built and the decision schema parsed
    differ; see `orch.providers.openai_manager`'s "SHARED TRANSPORT,
    DISTINCT DECISION SCHEMAS".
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

    @abstractmethod
    def analyze_stage_goal(self, request: StageManagerGoalRequest) -> StageManagerResponse:
        """Interpret the CURRENT roadmap stage and decide the first bounded next step for it."""

    @abstractmethod
    def evaluate_stage_result(self, request: StageManagerEvaluationRequest) -> StageManagerResponse:
        """Evaluate a completed stage-scoped worker/execution result and decide what happens next."""

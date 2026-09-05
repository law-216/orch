"""Durable, GUI-ready state for one manager/worker orchestration conversation.

`OrchestrationSession` is the single durable record `orch.orchestrator`
builds up over the course of ONE controlled manager -> worker -> execution
-> manager cycle (see that module's module docstring). It is designed so a
future dashboard can display what the manager decided, what the worker was
asked, what the worker returned, what Orch actually executed, and why --
without parsing console logs (see this milestone's requirement "GUI-ready").

REFERENCES, NOT DUPLICATION: `plan_ids`/`run_ids` are references into the
SAME durable stores `orch plan`/`orch start` already use
(`.orch/state/plans/`, `.orch/state/runs/`) -- a `orch.run_model.RunRecord`
remains the one authoritative record of what actually happened during
execution; this session never duplicates its step-by-step detail, only
points at it (see this milestone's requirement "use references where
appropriate"; mirrors `orch.crash_recovery.RecoveryOutcome`'s identical
posture toward `RunRecord`).

ORCH'S OBSERVED STATE IS AUTHORITATIVE: `status` is always derived from
Orch's own observation of what actually happened (a run's real
`RunStatus`, a rollback's real completeness) -- never from what a manager
merely CLAIMS happened. A manager saying `GOAL_COMPLETE` is recorded
faithfully in `manager_decisions` as data, but never by itself turns
`status` into a value that would misrepresent an unresolved failed run,
incomplete rollback, or pending approval as done. See
`orch.orchestrator`'s "MANAGER RESULT EVALUATION" for exactly how `status`
is computed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from orch.errors import (
    InvalidManagerDecisionError,
    InvalidStageManagerDecisionError,
    OrchestrationStateCorruptionError,
    ProjectProfileCorruptionError,
)
from orch.convergence import ConvergenceRecord
from orch.manager_decision import ManagerDecision, parse_manager_decision
from orch.project_profile import HumanAnswer
from orch.question_classification import QuestionClassification
from orch.stage_decision import StageManagerDecision, parse_stage_manager_decision
from orch.worker_result import WorkerResult
from orch.worker_task import WorkerTask

# The two closed decision schemas `OrchestrationSession.manager_decisions`
# may contain -- see `orch.decision_kind` module docstring "SHARED DRIVE,
# DISTINCT DECISION SCHEMAS". A session's `decision_schema` field picks
# which one `from_dict` parses every entry as; the two are NEVER mixed
# within one session.
DECISION_SCHEMA_FREEFORM = "freeform"
DECISION_SCHEMA_STAGE = "stage"
_DECISION_SCHEMAS: frozenset[str] = frozenset({DECISION_SCHEMA_FREEFORM, DECISION_SCHEMA_STAGE})

# v2 (current) adds `plan_questions`/`convergence_log` -- see this
# milestone's "SCHEMA VERSIONING STRATEGY". A v1 session on disk is
# upgraded on load (`_upgrade_session_dict`) by inserting empty lists for
# both, never guessed at semantically -- an old session simply has no
# question-classification/convergence history for iterations that predate
# this milestone, which is always a safe, honest default.
ORCHESTRATION_STATE_SCHEMA_VERSION = 2
_PREVIOUS_ORCHESTRATION_STATE_SCHEMA_VERSION = 1

DEFAULT_MAX_ITERATIONS = 5


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_orchestration_id() -> str:
    return uuid.uuid4().hex


class OrchestrationStatus(str, Enum):
    """Where one orchestration session currently stands.

    Deliberately more granular than a bare success/failure boolean -- see
    module docstring and this milestone's "FAILURE MODEL" requirement:
    a future GUI needs to tell a manager-provider failure apart from a
    worker-provider failure, an invalid manager schema, an execution
    failure, an incomplete rollback, a pending approval, or a genuinely
    finished cycle.
    """

    RUNNING = "running"
    GOAL_ALREADY_COMPLETE = "goal_already_complete"
    AWAITING_HUMAN_INPUT = "awaiting_human_input"
    CANNOT_PROCEED = "cannot_proceed"
    MANAGER_DECISION_INVALID = "manager_decision_invalid"
    MANAGER_PROVIDER_FAILED = "manager_provider_failed"
    WORKER_PROVIDER_FAILED = "worker_provider_failed"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    EXECUTION_FAILED = "execution_failed"
    ROLLBACK_INCOMPLETE = "rollback_incomplete"
    CYCLE_COMPLETE = "cycle_complete"
    # Bounded multi-iteration additions -- see `orch.orchestrator`'s "BOUNDED
    # ITERATION"/"PROVIDER WAIT"/"DUPLICATE TASK PROTECTION".
    WAITING_FOR_PROVIDER = "waiting_for_provider"
    ITERATION_LIMIT_REACHED = "iteration_limit_reached"
    DUPLICATE_TASK_DETECTED = "duplicate_task_detected"
    # Stage-mode analogues of GOAL_ALREADY_COMPLETE/CYCLE_COMPLETE -- see
    # `orch.stage_decision` module docstring. A session only ever reaches
    # these when `decision_schema == DECISION_SCHEMA_STAGE`; a freeform
    # session never produces them, and a stage session never produces
    # GOAL_ALREADY_COMPLETE/CYCLE_COMPLETE -- `orch.orchestrator._drive`
    # picks the pair based on `_DriveEnv.decision_schema`, never both.
    STAGE_ALREADY_COMPLETE = "stage_already_complete"
    STAGE_CYCLE_COMPLETE = "stage_cycle_complete"
    # Shared by both modes -- see `orch.orchestrator`'s "BOUNDED CAPABILITY
    # BLOCKING": the SAME unsupported capability was needed on two
    # consecutive iterations; Orch stops rather than asking the manager a
    # third time. Not resumable -- retrying the identical stuck session
    # cannot help; a human must address the missing capability (or the
    # goal/stage itself) and start fresh.
    BLOCKED_CAPABILITY = "blocked_capability"
    # See `orch.convergence`/this milestone's "STAGE CONVERGENCE": Orch
    # itself detected `NO_PROGRESS_THRESHOLD` consecutive iterations with
    # the same delegated objective and no material evidence delta, issued
    # one forced convergence-notice evaluation, and the manager STILL
    # returned an equivalent delegation. Not resumable -- retrying the
    # identical stuck session cannot help; see
    # `orch.orchestrator._do_evaluate`'s "CONVERGENCE ENFORCEMENT, NOT
    # INFERENCE" for why this is never inferred, only reached after an
    # actual manager decision.
    CONVERGENCE_BLOCKED = "convergence_blocked"

    @property
    def is_resumable(self) -> bool:
        """Whether `orch.orchestrator.resume_orchestration_cycle` may ever
        act on a session in this status -- see that function's docstring.
        Every other status is final for this session: a human must start a
        NEW orchestration, not resume this one.

        `RUNNING` is deliberately included: it is not just the initial
        pre-first-decision state, it is ALSO exactly what an
        orchestration-driver-process crash leaves on disk mid-iteration
        (see `orch.orchestrator`'s "ITERATION STATE MODEL" -- only
        `_finish`/`_enter_provider_wait` ever change `status` away from
        `RUNNING`, so a crash between two durable stage saves leaves
        `RUNNING` behind). Resuming a `RUNNING` session is exactly as safe
        as resuming any other -- `_drive`'s dispatch depends only on
        `IterationRecord.stage` (or its absence), never on `status`, for
        every stage-advancing decision.
        """
        return self in (
            OrchestrationStatus.RUNNING,
            OrchestrationStatus.WAITING_FOR_PROVIDER,
            OrchestrationStatus.WAITING_FOR_APPROVAL,
            OrchestrationStatus.AWAITING_HUMAN_INPUT,
        )


class OrchestrationEventType(str, Enum):
    """One entry in an `OrchestrationSession`'s `events` history. See module
    docstring and this milestone's "SESSION EVENT HISTORY" requirement.
    """

    MANAGER_REQUESTED = "manager_requested"
    MANAGER_DECISION_RECEIVED = "manager_decision_received"
    MANAGER_DECISION_INVALID = "manager_decision_invalid"
    MANAGER_PROVIDER_FAILED = "manager_provider_failed"
    WORKER_TASK_CREATED = "worker_task_created"
    WORKER_REQUESTED = "worker_requested"
    WORKER_RESULT_RECEIVED = "worker_result_received"
    PLAN_PERSISTED = "plan_persisted"
    RUN_REFUSED = "run_refused"
    RUN_STARTED = "run_started"
    RUN_SUCCEEDED = "run_succeeded"
    RUN_FAILED = "run_failed"
    RUN_WAITING_FOR_APPROVAL = "run_waiting_for_approval"
    MANAGER_EVALUATION_REQUESTED = "manager_evaluation_requested"
    MANAGER_EVALUATION_RECEIVED = "manager_evaluation_received"
    ORCHESTRATION_STOPPED = "orchestration_stopped"
    ITERATION_STARTED = "iteration_started"
    ITERATION_COMPLETED = "iteration_completed"
    ORCHESTRATION_RESUMED = "orchestration_resumed"
    PROVIDER_WAIT_STARTED = "provider_wait_started"
    PROVIDER_WAIT_RESOLVED = "provider_wait_resolved"
    HUMAN_INPUT_RECEIVED = "human_input_received"
    ITERATION_LIMIT_REACHED = "iteration_limit_reached"
    DUPLICATE_TASK_STOPPED = "duplicate_task_stopped"
    CAPABILITY_BLOCKED = "capability_blocked"
    # See `orch.providers.codex_account.NoPaidFallbackContext` / `orch
    # orchestrate --confirm-auto-reload-off`: recorded ONCE, at the start
    # of a drive that received this flag, so a human confirmation is
    # visible in this session's own audit trail -- never a substitute for
    # re-supplying it on every real-provider-invoking call; the flag
    # itself is never persisted anywhere, only the FACT that it was given.
    AUTO_RELOAD_CONFIRMATION_SUPPLIED = "auto_reload_confirmation_supplied"


_EVENT_ALLOWED_KEYS: frozenset[str] = frozenset({"event_type", "at", "summary", "detail"})


@dataclass(frozen=True)
class OrchestrationEvent:
    """One durable, GUI-renderable history entry.

    `detail` is a small, bounded mapping of reference IDs and short labels
    (e.g. `{"run_id": "...", "status": "failed"}`) -- never raw provider
    output or unbounded prose (see module docstring "no raw unlimited
    logs").
    """

    event_type: OrchestrationEventType
    at: str
    summary: str
    detail: dict[str, str]

    def to_dict(self) -> dict[str, object]:
        return {
            "event_type": self.event_type.value,
            "at": self.at,
            "summary": self.summary,
            "detail": dict(self.detail),
        }

    @staticmethod
    def from_dict(data: object) -> "OrchestrationEvent":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed orchestration event entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _EVENT_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in orchestration event: {', '.join(unexpected)}.")

        raw_type = data.get("event_type")
        if not isinstance(raw_type, str) or raw_type not in {t.value for t in OrchestrationEventType}:
            raise OrchestrationStateCorruptionError(f"Orchestration event has an unrecognized event_type {raw_type!r}.")
        at = data.get("at")
        if not isinstance(at, str) or not at:
            raise OrchestrationStateCorruptionError("Orchestration event is missing a non-empty 'at'.")
        summary = data.get("summary")
        if not isinstance(summary, str):
            raise OrchestrationStateCorruptionError("Orchestration event field 'summary' must be a string.")
        detail = data.get("detail", {})
        if not isinstance(detail, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in detail.items()
        ):
            raise OrchestrationStateCorruptionError("Orchestration event field 'detail' must be a mapping of strings.")

        return OrchestrationEvent(event_type=OrchestrationEventType(raw_type), at=at, summary=summary, detail=dict(detail))


def new_event(event_type: OrchestrationEventType, summary: str, **detail: str) -> OrchestrationEvent:
    return OrchestrationEvent(event_type=event_type, at=_utc_now_iso(), summary=summary, detail=dict(detail))


_USAGE_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"provider", "role", "invocation_type", "at", "outcome", "model"}
)


@dataclass(frozen=True)
class ProviderUsageRecord:
    """Structured provider-usage metadata for a future usage dashboard.

    See this milestone's "PROVIDER USAGE RECORDING" requirement: only
    fields a provider actually exposes are ever recorded -- `model`
    defaults to `""` (unknown) rather than a guess, and no token count is
    ever invented. Never carries a secret/credential.
    """

    provider: str
    role: str
    invocation_type: str
    at: str
    outcome: str
    model: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "role": self.role,
            "invocation_type": self.invocation_type,
            "at": self.at,
            "outcome": self.outcome,
            "model": self.model,
        }

    @staticmethod
    def from_dict(data: object) -> "ProviderUsageRecord":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed provider usage entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _USAGE_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in provider usage record: {', '.join(unexpected)}.")

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Provider usage record is missing a non-empty '{key}'.")
            return value

        return ProviderUsageRecord(
            provider=_string("provider"),
            role=_string("role"),
            invocation_type=_string("invocation_type"),
            at=_string("at"),
            outcome=_string("outcome"),
            model=_string("model", required=False),
        )


_SUMMARY_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "run_id",
        "status",
        "changed_paths",
        "command_outcomes",
        "rollback_status",
        "approvals_encountered",
        "unresolved_issues",
        "refusal_reasons",
        "unsupported_action_types",
    }
)


@dataclass(frozen=True)
class ExecutionSummary:
    """A bounded, structured summary of what Orch actually did while
    acting on a `WorkerResult` -- see this milestone's "MANAGER RESULT
    EVALUATION" requirement: never raw unlimited logs, just enough for a
    manager (or a GUI) to understand the real outcome.

    `run_id` is `None` when `orch.executor.start_run` refused outright
    before creating any `RunRecord` (see `refusal_reasons`) -- there is
    nothing to reference in that case. `command_outcomes` is a short
    `"argv -- passed/failed"`-style list, never raw stdout/stderr.

    `unsupported_action_types` is populated ONLY when a refusal was
    `orch.executor.StartRefusalCode.UNSUPPORTED_ACTION_TYPE` -- the exact
    `orch.permissions.ActionType.value` strings the plan proposed that the
    executor does not support (see this milestone's "structured executor
    capability propagation"). A manager evaluating this summary sees
    EXACTLY which capability was missing, never a free-text sentence it
    would have to parse.
    """

    run_id: str | None
    status: str
    changed_paths: tuple[str, ...] = ()
    command_outcomes: tuple[str, ...] = ()
    rollback_status: str = ""
    approvals_encountered: tuple[str, ...] = ()
    unresolved_issues: tuple[str, ...] = ()
    refusal_reasons: tuple[str, ...] = ()
    unsupported_action_types: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "changed_paths": list(self.changed_paths),
            "command_outcomes": list(self.command_outcomes),
            "rollback_status": self.rollback_status,
            "approvals_encountered": list(self.approvals_encountered),
            "unresolved_issues": list(self.unresolved_issues),
            "refusal_reasons": list(self.refusal_reasons),
            "unsupported_action_types": list(self.unsupported_action_types),
        }

    @staticmethod
    def from_dict(data: object) -> "ExecutionSummary":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed execution summary: {data!r}")
        unexpected = sorted(set(data.keys()) - _SUMMARY_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in execution summary: {', '.join(unexpected)}.")

        run_id = data.get("run_id")
        if run_id is not None and not isinstance(run_id, str):
            raise OrchestrationStateCorruptionError("Execution summary field 'run_id' must be a string or null.")
        status = data.get("status")
        if not isinstance(status, str) or not status:
            raise OrchestrationStateCorruptionError("Execution summary is missing a non-empty 'status'.")

        def _string_tuple(key: str) -> tuple[str, ...]:
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise OrchestrationStateCorruptionError(f"Execution summary field '{key}' must be a list of strings.")
            return tuple(value)

        rollback_status = data.get("rollback_status", "")
        if not isinstance(rollback_status, str):
            raise OrchestrationStateCorruptionError("Execution summary field 'rollback_status' must be a string.")

        return ExecutionSummary(
            run_id=run_id,
            status=status,
            changed_paths=_string_tuple("changed_paths"),
            command_outcomes=_string_tuple("command_outcomes"),
            rollback_status=rollback_status,
            approvals_encountered=_string_tuple("approvals_encountered"),
            unresolved_issues=_string_tuple("unresolved_issues"),
            refusal_reasons=_string_tuple("refusal_reasons"),
            unsupported_action_types=_string_tuple("unsupported_action_types"),
        )


class IterationStage(str, Enum):
    """Exactly where one bounded orchestration iteration durably stands --
    see `orch.orchestrator`'s "ITERATION STATE MODEL". A LATER resume must
    be able to tell precisely which stages already completed (and must
    therefore never repeat) from this alone, without inferring anything
    from `current_iteration` or from `events` (audit/UI history only).

    Stages are strictly ordered: `DELEGATED` -> `WORKER_TASK_CREATED` ->
    `WORKER_COMPLETED` -> `RUN_STARTED` -> (`RUN_WAITING_FOR_APPROVAL` |
    `RUN_TERMINAL`) -> `EVALUATED`. `RUN_WAITING_FOR_APPROVAL` is itself
    resolved (by the EXISTING `orch approve`/`orch resume` commands,
    unchanged) into `RUN_TERMINAL` before an iteration can ever reach
    `EVALUATED` -- see `orch.orchestrator`'s "APPROVAL -> ORCHESTRATION
    RESUME".
    """

    DELEGATED = "delegated"
    WORKER_TASK_CREATED = "worker_task_created"
    WORKER_COMPLETED = "worker_completed"
    RUN_STARTED = "run_started"
    RUN_WAITING_FOR_APPROVAL = "run_waiting_for_approval"
    RUN_TERMINAL = "run_terminal"
    EVALUATED = "evaluated"


_ITERATION_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "iteration_number",
        "stage",
        "task_id",
        "plan_id",
        "run_id",
        "started_at",
        "updated_at",
        "execution_refusal_reasons",
        "execution_refusal_codes",
        "unsupported_action_types",
    }
)


@dataclass(frozen=True)
class IterationRecord:
    """Durable, exactly-once progress marker for ONE bounded orchestration
    iteration -- see `IterationStage`. `task_id`/`plan_id`/`run_id` are
    references only (into `worker_tasks`/`plan_ids`/`run_ids` and, via
    those, into `.orch/state/plans/`/`.orch/state/runs/`) -- never a copy
    of the referenced data (see module docstring "REFERENCES, NOT
    DUPLICATION").

    `run_id`, once this iteration reaches `RUN_STARTED`, is a RESERVATION
    generated by Orch itself (never by a provider) BEFORE `start_run` is
    ever called with it -- see `orch.orchestrator`'s "DURABLY RESERVE RUN
    ID BEFORE EXECUTION". It is cleared back to `None` only if `start_run`
    refuses outright (no `RunRecord` was ever created for it); in every
    other case it stays set for the rest of this iteration's life,
    including after evaluation, so it always unambiguously identifies
    which `RunRecord` (if any) this iteration's execution attempt used.

    `execution_refusal_reasons` is the bounded (never raw-log), short list
    of refusal messages `orch.executor.start_run` returned when it refused
    OUTRIGHT for this iteration -- `None` when execution never refused
    (either it has not been attempted yet, or it produced a real
    `RunRecord`). Persisted at the SAME time `run_id` is cleared, BEFORE
    manager evaluation is ever asked for this refusal, so a later resume
    (e.g. after `orch orchestrate-answer`, see `orch.orchestrator`'s
    "HUMAN INPUT AFTER EXECUTION REFUSAL") can re-derive the EXACT same
    `ExecutionSummary` without a `run_id` to load and without ever
    re-attempting `start_run`, worker planning, or a fabricated `RunRecord`.
    """

    iteration_number: int
    stage: IterationStage
    task_id: str = ""
    plan_id: str | None = None
    run_id: str | None = None
    started_at: str = ""
    updated_at: str = ""
    execution_refusal_reasons: tuple[str, ...] | None = None
    # `orch.executor.StartRefusalCode` values for this iteration's
    # execution refusal(s), if any -- `None` exactly when
    # `execution_refusal_reasons` is `None`. Lets `orch.orchestrator`
    # detect a specific refusal CODE (e.g. `unsupported_action_type`)
    # reliably, without string-matching `execution_refusal_reasons`.
    execution_refusal_codes: tuple[str, ...] | None = None
    # `orch.permissions.ActionType.value` strings this iteration's refusal
    # was about, populated ONLY when `execution_refusal_codes` contains
    # `"unsupported_action_type"` -- see this milestone's "BOUNDED
    # CAPABILITY BLOCKING": two consecutive iterations whose
    # `unsupported_action_types` sets intersect trigger
    # `OrchestrationStatus.BLOCKED_CAPABILITY` instead of a third manager call.
    unsupported_action_types: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "iteration_number": self.iteration_number,
            "stage": self.stage.value,
            "task_id": self.task_id,
            "plan_id": self.plan_id,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "execution_refusal_reasons": (
                list(self.execution_refusal_reasons) if self.execution_refusal_reasons is not None else None
            ),
            "execution_refusal_codes": (
                list(self.execution_refusal_codes) if self.execution_refusal_codes is not None else None
            ),
            "unsupported_action_types": (
                list(self.unsupported_action_types) if self.unsupported_action_types is not None else None
            ),
        }

    @staticmethod
    def from_dict(data: object) -> "IterationRecord":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed iteration record entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _ITERATION_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in iteration record: {', '.join(unexpected)}.")

        iteration_number = data.get("iteration_number")
        if not isinstance(iteration_number, int) or isinstance(iteration_number, bool) or iteration_number < 1:
            raise OrchestrationStateCorruptionError("Iteration record field 'iteration_number' must be a positive integer.")

        raw_stage = data.get("stage")
        if not isinstance(raw_stage, str) or raw_stage not in {s.value for s in IterationStage}:
            raise OrchestrationStateCorruptionError(f"Iteration record has an unrecognized stage {raw_stage!r}.")

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Iteration record is missing a non-empty '{key}'.")
            return value

        def _optional_string(key: str) -> str | None:
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                raise OrchestrationStateCorruptionError(f"Iteration record field '{key}' must be a string or null.")
            return value

        def _optional_string_tuple(key: str) -> tuple[str, ...] | None:
            raw = data.get(key)
            if raw is None:
                return None
            if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
                raise OrchestrationStateCorruptionError(f"Iteration record field '{key}' must be a list of strings or null.")
            return tuple(raw)

        execution_refusal_reasons = _optional_string_tuple("execution_refusal_reasons")
        execution_refusal_codes = _optional_string_tuple("execution_refusal_codes")
        unsupported_action_types = _optional_string_tuple("unsupported_action_types")

        return IterationRecord(
            iteration_number=iteration_number,
            stage=IterationStage(raw_stage),
            task_id=_string("task_id", required=False),
            plan_id=_optional_string("plan_id"),
            run_id=_optional_string("run_id"),
            started_at=_string("started_at", required=False),
            updated_at=_string("updated_at", required=False),
            execution_refusal_reasons=execution_refusal_reasons,
            execution_refusal_codes=execution_refusal_codes,
            unsupported_action_types=unsupported_action_types,
        )


_PROVIDER_WAIT_ALLOWED_KEYS: frozenset[str] = frozenset({"role", "provider", "invocation_type", "status", "reason"})


@dataclass(frozen=True)
class ProviderWaitInfo:
    """Exactly which provider call is durably pending -- see
    `orch.orchestrator`'s "PROVIDER USAGE LIMIT / UNAVAILABILITY". `role`
    is `"manager"` or `"worker"`; `invocation_type` is `"analyze_goal"`,
    `"plan"`, or `"evaluate_result"` -- together these tell
    `resume_orchestration_cycle` EXACTLY which call to retry, without
    guessing from `current_iteration` alone. `status` is the triggering
    `orch.providers.base.ProviderStatus` value (e.g. `"usage_limited"`,
    `"billing_uncertain"`, `"unavailable"`, `"auth_required"`).
    """

    role: str
    provider: str
    invocation_type: str
    status: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "provider": self.provider,
            "invocation_type": self.invocation_type,
            "status": self.status,
            "reason": self.reason,
        }

    @staticmethod
    def from_dict(data: object) -> "ProviderWaitInfo":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed provider wait entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _PROVIDER_WAIT_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in provider wait info: {', '.join(unexpected)}.")

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Provider wait info is missing a non-empty '{key}'.")
            return value

        return ProviderWaitInfo(
            role=_string("role"),
            provider=_string("provider", required=False),
            invocation_type=_string("invocation_type"),
            status=_string("status"),
            reason=_string("reason", required=False),
        )


_ROADMAP_STAGE_REF_ALLOWED_KEYS: frozenset[str] = frozenset({"roadmap_run_id", "stage_id"})


@dataclass(frozen=True)
class RoadmapStageRef:
    """A durable back-reference from a stage-mode `OrchestrationSession` to
    the roadmap run/stage that created it -- purely informational (e.g.
    for a GUI to navigate from a session to its owning roadmap run); NEVER
    consulted by `orch.orchestrator._drive` for control flow, which is why
    it is safe for this to be `None` for every freeform session.
    """

    roadmap_run_id: str
    stage_id: str

    def to_dict(self) -> dict[str, object]:
        return {"roadmap_run_id": self.roadmap_run_id, "stage_id": self.stage_id}

    @staticmethod
    def from_dict(data: object) -> "RoadmapStageRef":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed roadmap stage ref: {data!r}")
        unexpected = sorted(set(data.keys()) - _ROADMAP_STAGE_REF_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in roadmap stage ref: {', '.join(unexpected)}.")
        roadmap_run_id = data.get("roadmap_run_id")
        if not isinstance(roadmap_run_id, str) or not roadmap_run_id:
            raise OrchestrationStateCorruptionError("Roadmap stage ref is missing a non-empty 'roadmap_run_id'.")
        stage_id = data.get("stage_id")
        if not isinstance(stage_id, str) or not stage_id:
            raise OrchestrationStateCorruptionError("Roadmap stage ref is missing a non-empty 'stage_id'.")
        return RoadmapStageRef(roadmap_run_id=roadmap_run_id, stage_id=stage_id)


_PLAN_QUESTION_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "question_id",
        "text",
        "classification",
        "task_id",
        "plan_id",
        "iteration",
        "created_at",
        "resolved",
        "resolution_source",
        "resolution_text",
    }
)


@dataclass(frozen=True)
class PersistedPlanQuestion:
    """One worker-raised, classified plan question's durable history entry
    -- see `orch.question_classification.PlanQuestion` for the plan-schema
    (v3+) shape this is built from, and `orch.orchestrator` for where it is
    appended (on plan creation) and later updated (a new tuple entry with
    `resolved=True`, never mutated in place) as it is resolved.

    `question_id` is namespaced to `(task_id, plan_id)`, not globally
    unique -- see `orch.question_classification.PlanQuestion.question_id`'s
    docstring; a durable, session-scoped identity is never needed beyond
    "which plan raised this."

    `resolution_source` is one of `"manager"`, `"human"`,
    `"capability_handling"`, or `"orch_conservative_default"` -- a plain
    string, not an enum, so a future resolution source can be added without
    another schema version bump (this field is descriptive evidence, never
    itself a control-flow input).
    """

    question_id: str
    text: str
    classification: QuestionClassification
    task_id: str
    plan_id: str
    iteration: int
    created_at: str
    resolved: bool
    resolution_source: str = ""
    resolution_text: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "question_id": self.question_id,
            "text": self.text,
            "classification": self.classification.value,
            "task_id": self.task_id,
            "plan_id": self.plan_id,
            "iteration": self.iteration,
            "created_at": self.created_at,
            "resolved": self.resolved,
            "resolution_source": self.resolution_source,
            "resolution_text": self.resolution_text,
        }

    @staticmethod
    def from_dict(data: object) -> "PersistedPlanQuestion":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed plan question record: {data!r}")
        unexpected = sorted(set(data.keys()) - _PLAN_QUESTION_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in plan question record: {', '.join(unexpected)}.")

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Plan question record is missing a non-empty '{key}'.")
            return value

        raw_classification = data.get("classification")
        if not isinstance(raw_classification, str) or raw_classification not in {c.value for c in QuestionClassification}:
            raise OrchestrationStateCorruptionError(
                f"Plan question record has an unrecognized classification {raw_classification!r}."
            )

        iteration = data.get("iteration")
        if not isinstance(iteration, int) or isinstance(iteration, bool):
            raise OrchestrationStateCorruptionError("Plan question record field 'iteration' must be an integer.")

        resolved = data.get("resolved")
        if not isinstance(resolved, bool):
            raise OrchestrationStateCorruptionError("Plan question record field 'resolved' must be a boolean.")

        return PersistedPlanQuestion(
            question_id=_string("question_id"),
            text=_string("text"),
            classification=QuestionClassification(raw_classification),
            task_id=_string("task_id"),
            plan_id=_string("plan_id"),
            iteration=iteration,
            created_at=_string("created_at"),
            resolved=resolved,
            resolution_source=_string("resolution_source", required=False),
            resolution_text=_string("resolution_text", required=False),
        )


_SESSION_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "orchestration_id",
        "schema_version",
        "project_name",
        "project_root",
        "original_goal",
        "status",
        "created_at",
        "updated_at",
        "current_iteration",
        "max_iterations",
        "decision_schema",
        "roadmap_stage_ref",
        "manager_decisions",
        "worker_tasks",
        "worker_results",
        "plan_ids",
        "run_ids",
        "pending_run_id",
        "pending_approval_id",
        "human_questions",
        "human_answers",
        "iterations",
        "pending_provider_wait",
        "events",
        "provider_usage",
        "error_message",
        "plan_questions",
        "convergence_log",
    }
)


@dataclass(frozen=True)
class OrchestrationSession:
    """One durable manager/worker orchestration conversation. See module docstring."""

    orchestration_id: str
    schema_version: int
    project_name: str
    project_root: str
    original_goal: str
    status: OrchestrationStatus
    created_at: str
    updated_at: str
    current_iteration: int = 0
    max_iterations: int = DEFAULT_MAX_ITERATIONS
    # `DECISION_SCHEMA_FREEFORM` (default) or `DECISION_SCHEMA_STAGE` --
    # see module docstring above `_DECISION_SCHEMAS`. Fixed at session
    # creation; never changes over a session's lifetime.
    decision_schema: str = DECISION_SCHEMA_FREEFORM
    roadmap_stage_ref: RoadmapStageRef | None = None
    manager_decisions: tuple[ManagerDecision | StageManagerDecision, ...] = ()
    worker_tasks: tuple[WorkerTask, ...] = ()
    worker_results: tuple[WorkerResult, ...] = ()
    plan_ids: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    pending_run_id: str | None = None
    pending_approval_id: str | None = None
    human_questions: tuple[str, ...] = ()
    # Cumulative, authoritative human answers for THIS session -- distinct
    # from `original_goal` (the one true human goal) and from any
    # manager-generated `ManagerDecision` (advisory only). See
    # `orch.orchestrator`'s "HUMAN INPUT AUTHORITY": reused
    # `orch.project_profile.HumanAnswer` deliberately -- the same
    # question/answer/skipped shape `orch init`'s human-answer channel
    # already uses, and the same non-authority-escalating framing
    # `orch.providers.prompt.build_reconciliation_prompt` already applies
    # to it.
    human_answers: tuple[HumanAnswer, ...] = ()
    iterations: tuple[IterationRecord, ...] = ()
    pending_provider_wait: ProviderWaitInfo | None = None
    events: tuple[OrchestrationEvent, ...] = ()
    provider_usage: tuple[ProviderUsageRecord, ...] = ()
    error_message: str = ""
    # v2+ (see `ORCHESTRATION_STATE_SCHEMA_VERSION`) -- durable, structured
    # worker-question and convergence history, see `PersistedPlanQuestion`/
    # `orch.convergence.ConvergenceRecord`. Both empty for a session created
    # (or, on load, upgraded from) before this milestone.
    plan_questions: tuple[PersistedPlanQuestion, ...] = ()
    convergence_log: tuple[ConvergenceRecord, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "orchestration_id": self.orchestration_id,
            "schema_version": self.schema_version,
            "project_name": self.project_name,
            "project_root": self.project_root,
            "original_goal": self.original_goal,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "current_iteration": self.current_iteration,
            "max_iterations": self.max_iterations,
            "decision_schema": self.decision_schema,
            "roadmap_stage_ref": self.roadmap_stage_ref.to_dict() if self.roadmap_stage_ref is not None else None,
            "manager_decisions": [d.to_dict() for d in self.manager_decisions],
            "worker_tasks": [t.to_dict() for t in self.worker_tasks],
            "worker_results": [r.to_dict() for r in self.worker_results],
            "plan_ids": list(self.plan_ids),
            "run_ids": list(self.run_ids),
            "pending_run_id": self.pending_run_id,
            "pending_approval_id": self.pending_approval_id,
            "human_questions": list(self.human_questions),
            "human_answers": [a.to_dict() for a in self.human_answers],
            "iterations": [i.to_dict() for i in self.iterations],
            "pending_provider_wait": self.pending_provider_wait.to_dict() if self.pending_provider_wait is not None else None,
            "events": [e.to_dict() for e in self.events],
            "provider_usage": [u.to_dict() for u in self.provider_usage],
            "error_message": self.error_message,
            "plan_questions": [q.to_dict() for q in self.plan_questions],
            "convergence_log": [c.to_dict() for c in self.convergence_log],
        }

    @staticmethod
    def from_dict(data: object) -> "OrchestrationSession":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Orchestration session must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _SESSION_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in orchestration session: {', '.join(unexpected)}.")

        schema_version = data.get("schema_version")
        if schema_version == _PREVIOUS_ORCHESTRATION_STATE_SCHEMA_VERSION:
            # Upgrade-on-load: a v1 session never had `plan_questions`/
            # `convergence_log` -- both default to empty, never guessed at
            # semantically. See this milestone's "SCHEMA VERSIONING STRATEGY".
            data = dict(data)
            data.setdefault("plan_questions", [])
            data.setdefault("convergence_log", [])
            schema_version = ORCHESTRATION_STATE_SCHEMA_VERSION
        elif schema_version != ORCHESTRATION_STATE_SCHEMA_VERSION:
            raise OrchestrationStateCorruptionError(
                f"Orchestration session has schema_version {schema_version!r}, but this version of Orch only "
                f"understands orchestration-state schema_version {ORCHESTRATION_STATE_SCHEMA_VERSION} "
                f"(or {_PREVIOUS_ORCHESTRATION_STATE_SCHEMA_VERSION}, upgraded automatically on load)."
            )

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Orchestration session is missing a non-empty '{key}'.")
            return value

        def _optional_string(key: str) -> str | None:
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                raise OrchestrationStateCorruptionError(f"Orchestration session field '{key}' must be a string or null.")
            return value

        def _string_tuple(key: str) -> tuple[str, ...]:
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise OrchestrationStateCorruptionError(f"Orchestration session field '{key}' must be a list of strings.")
            return tuple(value)

        def _int(key: str) -> int:
            value = data.get(key)
            if not isinstance(value, int) or isinstance(value, bool):
                raise OrchestrationStateCorruptionError(f"Orchestration session field '{key}' must be an integer.")
            return value

        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in OrchestrationStatus}:
            raise OrchestrationStateCorruptionError(f"Orchestration session has an unrecognized status {raw_status!r}.")

        raw_decision_schema = data.get("decision_schema", DECISION_SCHEMA_FREEFORM)
        if not isinstance(raw_decision_schema, str) or raw_decision_schema not in _DECISION_SCHEMAS:
            raise OrchestrationStateCorruptionError(
                f"Orchestration session has an unrecognized decision_schema {raw_decision_schema!r}."
            )

        raw_roadmap_stage_ref = data.get("roadmap_stage_ref")
        roadmap_stage_ref = RoadmapStageRef.from_dict(raw_roadmap_stage_ref) if raw_roadmap_stage_ref is not None else None

        raw_decisions = data.get("manager_decisions", [])
        if not isinstance(raw_decisions, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'manager_decisions' must be a list.")
        try:
            if raw_decision_schema == DECISION_SCHEMA_STAGE:
                manager_decisions: tuple[ManagerDecision | StageManagerDecision, ...] = tuple(
                    parse_stage_manager_decision(d) for d in raw_decisions
                )
            else:
                manager_decisions = tuple(parse_manager_decision(d) for d in raw_decisions)
        except (InvalidManagerDecisionError, InvalidStageManagerDecisionError) as exc:
            raise OrchestrationStateCorruptionError(f"Orchestration session has a malformed manager decision: {exc}") from exc

        raw_tasks = data.get("worker_tasks", [])
        if not isinstance(raw_tasks, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'worker_tasks' must be a list.")
        worker_tasks = tuple(WorkerTask.from_dict(t) for t in raw_tasks)

        raw_results = data.get("worker_results", [])
        if not isinstance(raw_results, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'worker_results' must be a list.")
        worker_results = tuple(WorkerResult.from_dict(r) for r in raw_results)

        raw_events = data.get("events", [])
        if not isinstance(raw_events, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'events' must be a list.")
        events = tuple(OrchestrationEvent.from_dict(e) for e in raw_events)

        raw_usage = data.get("provider_usage", [])
        if not isinstance(raw_usage, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'provider_usage' must be a list.")
        provider_usage = tuple(ProviderUsageRecord.from_dict(u) for u in raw_usage)

        raw_answers = data.get("human_answers", [])
        if not isinstance(raw_answers, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'human_answers' must be a list.")
        try:
            human_answers = tuple(HumanAnswer.from_dict(a) for a in raw_answers)
        except ProjectProfileCorruptionError as exc:
            raise OrchestrationStateCorruptionError(f"Orchestration session has a malformed human answer: {exc}") from exc

        raw_iterations = data.get("iterations", [])
        if not isinstance(raw_iterations, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'iterations' must be a list.")
        iterations = tuple(IterationRecord.from_dict(i) for i in raw_iterations)

        raw_wait = data.get("pending_provider_wait")
        pending_provider_wait = ProviderWaitInfo.from_dict(raw_wait) if raw_wait is not None else None

        raw_plan_questions = data.get("plan_questions", [])
        if not isinstance(raw_plan_questions, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'plan_questions' must be a list.")
        plan_questions = tuple(PersistedPlanQuestion.from_dict(q) for q in raw_plan_questions)

        raw_convergence_log = data.get("convergence_log", [])
        if not isinstance(raw_convergence_log, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'convergence_log' must be a list.")
        convergence_log = tuple(ConvergenceRecord.from_dict(c) for c in raw_convergence_log)

        return OrchestrationSession(
            orchestration_id=_string("orchestration_id"),
            schema_version=schema_version,
            project_name=_string("project_name"),
            project_root=_string("project_root"),
            original_goal=_string("original_goal"),
            status=OrchestrationStatus(raw_status),
            created_at=_string("created_at"),
            updated_at=_string("updated_at"),
            current_iteration=_int("current_iteration"),
            max_iterations=_int("max_iterations"),
            decision_schema=raw_decision_schema,
            roadmap_stage_ref=roadmap_stage_ref,
            manager_decisions=manager_decisions,
            worker_tasks=worker_tasks,
            worker_results=worker_results,
            plan_ids=_string_tuple("plan_ids"),
            run_ids=_string_tuple("run_ids"),
            pending_run_id=_optional_string("pending_run_id"),
            pending_approval_id=_optional_string("pending_approval_id"),
            human_questions=_string_tuple("human_questions"),
            human_answers=human_answers,
            iterations=iterations,
            pending_provider_wait=pending_provider_wait,
            events=events,
            provider_usage=provider_usage,
            error_message=_string("error_message", required=False),
            plan_questions=plan_questions,
            convergence_log=convergence_log,
        )


def new_orchestration_session(
    *,
    orchestration_id: str | None = None,
    project_name: str,
    project_root: str,
    original_goal: str,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    decision_schema: str = DECISION_SCHEMA_FREEFORM,
    roadmap_stage_ref: RoadmapStageRef | None = None,
) -> OrchestrationSession:
    """`orchestration_id`, when given, is used VERBATIM instead of
    generating a fresh one -- this is how `orch.orchestrator.run_orchestration_cycle`
    can acquire the shared project-operation claim (identified by this
    exact ID) BEFORE ever constructing/persisting the session itself, so a
    claim failure never leaves a session behind at all (see that
    function's docstring "ORCHESTRATION-SESSION CONCURRENCY CLAIM").

    `decision_schema`/`roadmap_stage_ref` are set by
    `orch.roadmap_orchestrator` for a stage-driven session; every freeform
    caller leaves them at their defaults.
    """
    now = _utc_now_iso()
    return OrchestrationSession(
        orchestration_id=orchestration_id if orchestration_id is not None else new_orchestration_id(),
        schema_version=ORCHESTRATION_STATE_SCHEMA_VERSION,
        project_name=project_name,
        project_root=project_root,
        original_goal=original_goal,
        status=OrchestrationStatus.RUNNING,
        created_at=now,
        updated_at=now,
        max_iterations=max_iterations,
        decision_schema=decision_schema,
        roadmap_stage_ref=roadmap_stage_ref,
    )

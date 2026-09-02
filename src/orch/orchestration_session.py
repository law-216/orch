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

from orch.errors import InvalidManagerDecisionError, OrchestrationStateCorruptionError
from orch.manager_decision import ManagerDecision, parse_manager_decision
from orch.worker_result import WorkerResult
from orch.worker_task import WorkerTask

ORCHESTRATION_STATE_SCHEMA_VERSION = 1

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
    """

    run_id: str | None
    status: str
    changed_paths: tuple[str, ...] = ()
    command_outcomes: tuple[str, ...] = ()
    rollback_status: str = ""
    approvals_encountered: tuple[str, ...] = ()
    unresolved_issues: tuple[str, ...] = ()
    refusal_reasons: tuple[str, ...] = ()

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
        "manager_decisions",
        "worker_tasks",
        "worker_results",
        "plan_ids",
        "run_ids",
        "pending_run_id",
        "pending_approval_id",
        "human_questions",
        "events",
        "provider_usage",
        "error_message",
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
    manager_decisions: tuple[ManagerDecision, ...] = ()
    worker_tasks: tuple[WorkerTask, ...] = ()
    worker_results: tuple[WorkerResult, ...] = ()
    plan_ids: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    pending_run_id: str | None = None
    pending_approval_id: str | None = None
    human_questions: tuple[str, ...] = ()
    events: tuple[OrchestrationEvent, ...] = ()
    provider_usage: tuple[ProviderUsageRecord, ...] = ()
    error_message: str = ""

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
            "manager_decisions": [d.to_dict() for d in self.manager_decisions],
            "worker_tasks": [t.to_dict() for t in self.worker_tasks],
            "worker_results": [r.to_dict() for r in self.worker_results],
            "plan_ids": list(self.plan_ids),
            "run_ids": list(self.run_ids),
            "pending_run_id": self.pending_run_id,
            "pending_approval_id": self.pending_approval_id,
            "human_questions": list(self.human_questions),
            "events": [e.to_dict() for e in self.events],
            "provider_usage": [u.to_dict() for u in self.provider_usage],
            "error_message": self.error_message,
        }

    @staticmethod
    def from_dict(data: object) -> "OrchestrationSession":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Orchestration session must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _SESSION_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in orchestration session: {', '.join(unexpected)}.")

        schema_version = data.get("schema_version")
        if schema_version != ORCHESTRATION_STATE_SCHEMA_VERSION:
            raise OrchestrationStateCorruptionError(
                f"Orchestration session has schema_version {schema_version!r}, but this version of Orch only "
                f"understands orchestration-state schema_version {ORCHESTRATION_STATE_SCHEMA_VERSION}."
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

        raw_decisions = data.get("manager_decisions", [])
        if not isinstance(raw_decisions, list):
            raise OrchestrationStateCorruptionError("Orchestration session field 'manager_decisions' must be a list.")
        try:
            manager_decisions = tuple(parse_manager_decision(d) for d in raw_decisions)
        except InvalidManagerDecisionError as exc:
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
            manager_decisions=manager_decisions,
            worker_tasks=worker_tasks,
            worker_results=worker_results,
            plan_ids=_string_tuple("plan_ids"),
            run_ids=_string_tuple("run_ids"),
            pending_run_id=_optional_string("pending_run_id"),
            pending_approval_id=_optional_string("pending_approval_id"),
            human_questions=_string_tuple("human_questions"),
            events=events,
            provider_usage=provider_usage,
            error_message=_string("error_message", required=False),
        )


def new_orchestration_session(
    *, project_name: str, project_root: str, original_goal: str, max_iterations: int = DEFAULT_MAX_ITERATIONS
) -> OrchestrationSession:
    now = _utc_now_iso()
    return OrchestrationSession(
        orchestration_id=new_orchestration_id(),
        schema_version=ORCHESTRATION_STATE_SCHEMA_VERSION,
        project_name=project_name,
        project_root=project_root,
        original_goal=original_goal,
        status=OrchestrationStatus.RUNNING,
        created_at=now,
        updated_at=now,
        max_iterations=max_iterations,
    )

"""Durable runtime state for one stage-driven roadmap run.

`RoadmapRunState` is separate from `orch.roadmap_model.RoadmapDefinition`
(the human-authored, immutable `.orch/roadmap.yaml`) exactly the way
`orch.orchestration_session.OrchestrationSession` is separate from a
human's original goal string -- this module tracks WHERE Orch currently
stands (current stage, each stage's attempt history, pause reasons),
never WHAT the roadmap says (that always comes fresh from
`orch.roadmap_loader.load_roadmap_definition`).

REFERENCES, NOT DUPLICATION: a `StageAttempt.orchestration_id` is a
reference into the SAME durable store `orch.orchestrator` already uses
(`.orch/state/orchestrations/<id>.json`) -- the full manager-decision/
worker-task/worker-result/plan/run/execution-summary/human-Q&A/provider-
usage history for that attempt lives ENTIRELY in its
`orch.orchestration_session.OrchestrationSession`, never copied here. See
`orch.roadmap_orchestrator.describe_roadmap_run` for the one documented
aggregation contract over these references.

MULTIPLE ATTEMPTS PER STAGE: a stage's `attempts` tuple is permanent and
append-only -- a stage-local iteration-budget exhaustion
(`OrchestrationStatus.ITERATION_LIMIT_REACHED`) closes the current attempt
and starts a NEW one for the SAME stage (see `orch.roadmap_orchestrator`'s
state-transition table); nothing is ever overwritten or discarded, so a
stage's full history (every attempt, every underlying session) is always
reconstructable.

Saved under `<project_root>/.orch/state/roadmaps/<roadmap_run_id>.json` --
the same already-gitignored `.orch/state/` subdirectory every other local
Orch state file uses. Atomic tmp-write + `os.replace()`, identical to
`orch.orchestration_state.save_orchestration`.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from orch.errors import RoadmapRunNotFoundError, RoadmapStateCorruptionError, RoadmapStateWriteError
from orch.stage_evidence import StageEvidenceSummary

ROADMAP_STATE_SCHEMA_VERSION = 1
ROADMAPS_SUBDIR = "roadmaps"

DEFAULT_MAX_STAGE_ITERATIONS = 10
DEFAULT_MAX_TOTAL_ITERATIONS = 100
# Hard caps -- mirrors `orch.orchestrator.MAX_ITERATIONS_HARD_CAP`'s
# "applied only at creation time, never re-derived from anything the
# manager/human raises casually" posture; a human may still explicitly
# raise `max_total_iterations` on `resume_roadmap_run` up to this cap.
MAX_STAGE_ITERATIONS_HARD_CAP = 50
MAX_TOTAL_ITERATIONS_HARD_CAP = 500


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_roadmap_run_id() -> str:
    return uuid.uuid4().hex


def _clamp(value: int, *, minimum: int, maximum: int) -> int:
    return max(minimum, min(value, maximum))


class RoadmapStatus(str, Enum):
    """Where one roadmap run currently stands -- the roadmap-level analogue
    of `orch.orchestration_session.OrchestrationStatus`. See
    `orch.roadmap_orchestrator`'s state-transition table for exactly which
    inner `OrchestrationStatus` produces which of these.
    """

    RUNNING = "running"
    AWAITING_HUMAN_INPUT = "awaiting_human_input"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    WAITING_FOR_PROVIDER = "waiting_for_provider"
    STAGE_BLOCKED = "stage_blocked"
    STAGE_FAILED = "stage_failed"
    TOTAL_ITERATION_LIMIT_REACHED = "total_iteration_limit_reached"
    PROJECT_COMPLETE = "project_complete"
    # See `StageStatus.BLOCKED_CONVERGENCE` -- kept distinct from
    # `STAGE_BLOCKED` (a capability gap) so a human/GUI can tell the two
    # apart without inspecting session-level detail.
    STAGE_BLOCKED_CONVERGENCE = "stage_blocked_convergence"

    @property
    def is_resumable(self) -> bool:
        return self in (
            RoadmapStatus.RUNNING,
            RoadmapStatus.AWAITING_HUMAN_INPUT,
            RoadmapStatus.WAITING_FOR_APPROVAL,
            RoadmapStatus.WAITING_FOR_PROVIDER,
            RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED,
        )

    @property
    def blocker(self) -> str | None:
        """A single-word, GUI-renderable reason this status isn't
        automatically progressing -- `None` for `RUNNING`/`PROJECT_COMPLETE`/
        `TOTAL_ITERATION_LIMIT_REACHED` (resumable with a raised budget, not
        really "blocked"). The ONE source of truth for every status EXCEPT
        `STAGE_FAILED`, which this enum alone cannot sub-classify -- see
        `classify_stage_failure_blocker` below, which BOTH a bare
        `RoadmapRunState.status` caller (cheap, e.g. a project list page --
        see `orch.api.schemas.roadmap_run_summary_from_state`) and a full
        `describe_roadmap_run` view (`orch.roadmap_orchestrator.RoadmapRunView.blockers`)
        use for that one status. Deliberately returns `None` (not a guessed
        default) for `STAGE_FAILED` here -- see this milestone's "BLOCKER
        CLASSIFICATION": `STAGE_FAILED` collapses several genuinely distinct
        `OrchestrationStatus` causes (a real provider outage, an execution
        failure, an incomplete rollback, a manager `cannot_proceed` verdict),
        and this enum alone has no access to which one actually happened --
        guessing "provider" here (the pre-existing behavior) mislabeled a
        real live `cannot_proceed`/missing-verification-evidence case as a
        provider issue.
        """
        return {
            RoadmapStatus.STAGE_BLOCKED: "capability",
            RoadmapStatus.STAGE_BLOCKED_CONVERGENCE: "convergence",
            RoadmapStatus.WAITING_FOR_APPROVAL: "approval",
            RoadmapStatus.WAITING_FOR_PROVIDER: "provider",
            RoadmapStatus.AWAITING_HUMAN_INPUT: "human",
        }.get(self)


# Sub-classification of a `STAGE_FAILED` `RoadmapStatus` from the real
# `orch.orchestration_session.OrchestrationStatus` value that ended the
# stage's active attempt (`StageAttempt.ended_status`) -- NEVER inferred
# from the coarse `STAGE_FAILED` bucket alone, and never from the
# manager's own free-text `reason`. See `classify_stage_failure_blocker`.
_ENDED_STATUS_BLOCKER: dict[str, str] = {
    "manager_provider_failed": "provider",
    "worker_provider_failed": "provider",
    "execution_failed": "execution",
    "rollback_incomplete": "rollback",
}

# The GUI-renderable blocker value for a `cannot_proceed`/`manager_decision_invalid`/
# `duplicate_task_detected` ended attempt with no structured evidence of a
# MORE specific cause (see `classify_stage_failure_blocker`'s `verification_gap`
# parameter) -- deliberately NOT "provider": a generic manager `cannot_proceed`
# is not a provider failure and must never be presented as one.
MANAGER_CANNOT_PROCEED_BLOCKER = "manager_cannot_proceed"

# The GUI-renderable blocker value for a `cannot_proceed` ended attempt where
# Orch itself has STRUCTURED evidence (never a guess from the status string
# or the manager's free-text reason) that the stage had an unmet
# `orch.worker_task.WorkerTask.required_commands` entry -- see
# `classify_stage_failure_blocker`.
VERIFICATION_BLOCKER = "verification"


def classify_stage_failure_blocker(ended_status: str, *, verification_gap: bool = False) -> str:
    """Structured, GUI-renderable sub-classification of a `STAGE_FAILED`
    `RoadmapStatus`, from the real `OrchestrationStatus` value that ended
    the stage's active attempt.

    `verification_gap`, when `True`, must come from a caller that actually
    checked Orch's OWN observed evidence against the stage's delegated
    `WorkerTask.required_commands` (see
    `orch.roadmap_orchestrator.RoadmapRunView.blockers`) -- NEVER inferred
    merely from `ended_status == "cannot_proceed"` and NEVER from the
    manager's own free-text reason. A caller with only the bare
    `RoadmapRunState` (no per-stage evidence loaded -- e.g. a project list
    page) always passes the default `False`, so it never falsely claims
    "verification" without supporting evidence; a generic `cannot_proceed`
    (or `manager_decision_invalid`/`duplicate_task_detected`, which have no
    more specific bucket of their own) then classifies as
    `MANAGER_CANNOT_PROCEED_BLOCKER` -- a clean, provider-independent label,
    never "provider".
    """
    if ended_status == "cannot_proceed" and verification_gap:
        return VERIFICATION_BLOCKER
    return _ENDED_STATUS_BLOCKER.get(ended_status, MANAGER_CANNOT_PROCEED_BLOCKER)


class StageStatus(str, Enum):
    """Where one stage currently stands. `INCOMPLETE_ITERATION_LIMIT` is
    DELIBERATELY distinct from `BLOCKED`/`FAILED` -- see this milestone's
    "do not collapse ordinary bounded continuation into FAILED/BLOCKED":
    it means "this attempt ran out of its bounded iteration window", which
    is resolved by starting a new attempt on the SAME stage, never by
    human intervention on the stage's content.
    """

    PENDING = "pending"
    ACTIVE = "active"
    COMPLETE = "complete"
    WAITING_FOR_HUMAN = "waiting_for_human"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    WAITING_FOR_PROVIDER = "waiting_for_provider"
    INCOMPLETE_ITERATION_LIMIT = "incomplete_iteration_limit"
    BLOCKED = "blocked"
    FAILED = "failed"
    # See `orch.convergence`/this milestone's "STAGE CONVERGENCE": distinct
    # from `BLOCKED` (a capability gap) so a human/GUI can tell "stuck on a
    # missing capability" from "stuck repeating equivalent work with no new
    # evidence" at a glance.
    BLOCKED_CONVERGENCE = "blocked_convergence"


_STAGE_ATTEMPT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"orchestration_id", "attempt_number", "started_at", "ended_at", "ended_status", "outcome_note", "iterations_used"}
)


@dataclass(frozen=True)
class StageAttempt:
    """One bounded `orch.orchestrator` orchestration session driving one
    stage. See module docstring "MULTIPLE ATTEMPTS PER STAGE".

    `ended_at`/`ended_status` are both empty while this is the stage's
    CURRENT, still-open attempt (see `StageRunRecord.active_attempt`).
    `outcome_note` is a bounded (~2000 char) human/GUI-readable summary of
    why this attempt ended (e.g. "iteration limit reached after 10
    iterations; last objective: ...") -- carried forward into the NEXT
    attempt's stage-goal context (see
    `orch.providers.manager_base.StageManagerGoalRequest.prior_attempt_notes`)
    so a fresh attempt is not starting blind.
    """

    orchestration_id: str
    attempt_number: int
    started_at: str
    ended_at: str = ""
    ended_status: str = ""
    outcome_note: str = ""
    # The underlying `OrchestrationSession.current_iteration` last observed
    # for this attempt -- updated every time the roadmap driver touches it
    # (whether the attempt is still open or has just closed). Used to
    # compute `RoadmapRunState.total_iterations_used` as a fresh sum across
    # every attempt of every stage, rather than incremented ad hoc (which
    # would risk double-counting across a pause/resume).
    iterations_used: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "orchestration_id": self.orchestration_id,
            "attempt_number": self.attempt_number,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "ended_status": self.ended_status,
            "outcome_note": self.outcome_note,
            "iterations_used": self.iterations_used,
        }

    @staticmethod
    def from_dict(data: object) -> "StageAttempt":
        if not isinstance(data, dict):
            raise RoadmapStateCorruptionError(f"Malformed stage attempt entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _STAGE_ATTEMPT_ALLOWED_KEYS)
        if unexpected:
            raise RoadmapStateCorruptionError(f"Unexpected field(s) in stage attempt: {', '.join(unexpected)}.")

        orchestration_id = data.get("orchestration_id")
        if not isinstance(orchestration_id, str) or not orchestration_id:
            raise RoadmapStateCorruptionError("Stage attempt is missing a non-empty 'orchestration_id'.")
        attempt_number = data.get("attempt_number")
        if not isinstance(attempt_number, int) or isinstance(attempt_number, bool) or attempt_number < 1:
            raise RoadmapStateCorruptionError("Stage attempt field 'attempt_number' must be a positive integer.")

        def _string(key: str) -> str:
            value = data.get(key, "")
            if not isinstance(value, str):
                raise RoadmapStateCorruptionError(f"Stage attempt field '{key}' must be a string.")
            return value

        iterations_used = data.get("iterations_used", 0)
        if not isinstance(iterations_used, int) or isinstance(iterations_used, bool) or iterations_used < 0:
            raise RoadmapStateCorruptionError("Stage attempt field 'iterations_used' must be a non-negative integer.")

        return StageAttempt(
            orchestration_id=orchestration_id,
            attempt_number=attempt_number,
            started_at=_string("started_at"),
            ended_at=_string("ended_at"),
            ended_status=_string("ended_status"),
            outcome_note=_string("outcome_note"),
            iterations_used=iterations_used,
        )


_STAGE_RUN_RECORD_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"stage_id", "title", "status", "attempts", "completion_summary", "started_at", "completed_at", "evidence_summary"}
)


@dataclass(frozen=True)
class StageRunRecord:
    """Durable runtime record for ONE roadmap stage. See module docstring.

    `evidence_summary` is `None` until this stage's CURRENT attempt ends --
    set exactly once per ended attempt, by
    `orch.roadmap_orchestrator._advance_stage`, from that attempt's
    `orch.orchestration_evidence.OrchestrationEvidence` snapshot (see
    `orch.stage_evidence.StageEvidenceSummary`). Set on EVERY terminal
    outcome (`COMPLETE`, `BLOCKED`/`BLOCKED_CONVERGENCE`, `FAILED`
    including `cannot_proceed`), not only `COMPLETE` -- see this
    milestone's "VERIFICATION EVIDENCE": a `cannot_proceed` stage still had
    Orch observe real evidence, which must remain inspectable regardless
    of the manager's decision. Purely additive: a stage run record
    persisted before this milestone simply has no `"evidence_summary"` key
    on disk, which parses as `None` here -- no schema-version bump needed
    for this field (mirrors `orch.run_model.FileChangeRecord.content_changed`'s
    identical backward-compatible pattern).
    """

    stage_id: str
    title: str
    status: StageStatus
    attempts: tuple[StageAttempt, ...] = ()
    completion_summary: str = ""
    started_at: str = ""
    completed_at: str = ""
    evidence_summary: "StageEvidenceSummary | None" = None

    @property
    def active_attempt(self) -> StageAttempt | None:
        if not self.attempts:
            return None
        last = self.attempts[-1]
        return last if not last.ended_at else None

    def to_dict(self) -> dict[str, object]:
        return {
            "stage_id": self.stage_id,
            "title": self.title,
            "status": self.status.value,
            "attempts": [a.to_dict() for a in self.attempts],
            "completion_summary": self.completion_summary,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "evidence_summary": self.evidence_summary.to_dict() if self.evidence_summary is not None else None,
        }

    @staticmethod
    def from_dict(data: object) -> "StageRunRecord":
        if not isinstance(data, dict):
            raise RoadmapStateCorruptionError(f"Malformed stage run record: {data!r}")
        unexpected = sorted(set(data.keys()) - _STAGE_RUN_RECORD_ALLOWED_KEYS)
        if unexpected:
            raise RoadmapStateCorruptionError(f"Unexpected field(s) in stage run record: {', '.join(unexpected)}.")

        stage_id = data.get("stage_id")
        if not isinstance(stage_id, str) or not stage_id:
            raise RoadmapStateCorruptionError("Stage run record is missing a non-empty 'stage_id'.")
        title = data.get("title")
        if not isinstance(title, str):
            raise RoadmapStateCorruptionError(f"Stage run record '{stage_id}' field 'title' must be a string.")
        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in StageStatus}:
            raise RoadmapStateCorruptionError(f"Stage run record '{stage_id}' has an unrecognized status {raw_status!r}.")

        raw_attempts = data.get("attempts", [])
        if not isinstance(raw_attempts, list):
            raise RoadmapStateCorruptionError(f"Stage run record '{stage_id}' field 'attempts' must be a list.")
        attempts = tuple(StageAttempt.from_dict(a) for a in raw_attempts)

        completion_summary = data.get("completion_summary", "")
        if not isinstance(completion_summary, str):
            raise RoadmapStateCorruptionError(f"Stage run record '{stage_id}' field 'completion_summary' must be a string.")

        def _string(key: str) -> str:
            value = data.get(key, "")
            if not isinstance(value, str):
                raise RoadmapStateCorruptionError(f"Stage run record '{stage_id}' field '{key}' must be a string.")
            return value

        raw_evidence_summary = data.get("evidence_summary")
        evidence_summary = (
            StageEvidenceSummary.from_dict(raw_evidence_summary) if raw_evidence_summary is not None else None
        )

        return StageRunRecord(
            stage_id=stage_id,
            title=title,
            status=StageStatus(raw_status),
            attempts=attempts,
            completion_summary=completion_summary,
            started_at=_string("started_at"),
            completed_at=_string("completed_at"),
            evidence_summary=evidence_summary,
        )


_ROADMAP_EVENT_ALLOWED_KEYS: frozenset[str] = frozenset({"at", "summary", "detail"})


@dataclass(frozen=True)
class RoadmapEvent:
    """One durable, GUI-renderable roadmap-level history entry -- mirrors
    `orch.orchestration_session.OrchestrationEvent`'s bounded shape
    (`detail` is a small mapping of reference IDs/short labels, never raw
    provider output).
    """

    at: str
    summary: str
    detail: dict[str, str]

    def to_dict(self) -> dict[str, object]:
        return {"at": self.at, "summary": self.summary, "detail": dict(self.detail)}

    @staticmethod
    def from_dict(data: object) -> "RoadmapEvent":
        if not isinstance(data, dict):
            raise RoadmapStateCorruptionError(f"Malformed roadmap event entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _ROADMAP_EVENT_ALLOWED_KEYS)
        if unexpected:
            raise RoadmapStateCorruptionError(f"Unexpected field(s) in roadmap event: {', '.join(unexpected)}.")
        at = data.get("at")
        if not isinstance(at, str) or not at:
            raise RoadmapStateCorruptionError("Roadmap event is missing a non-empty 'at'.")
        summary = data.get("summary")
        if not isinstance(summary, str):
            raise RoadmapStateCorruptionError("Roadmap event field 'summary' must be a string.")
        detail = data.get("detail", {})
        if not isinstance(detail, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in detail.items()):
            raise RoadmapStateCorruptionError("Roadmap event field 'detail' must be a mapping of strings.")
        return RoadmapEvent(at=at, summary=summary, detail=dict(detail))


def new_roadmap_event(summary: str, **detail: str) -> RoadmapEvent:
    return RoadmapEvent(at=_utc_now_iso(), summary=summary, detail=dict(detail))


_ROADMAP_RUN_STATE_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "roadmap_run_id",
        "schema_version",
        "project_name",
        "project_root",
        "roadmap_name",
        "roadmap_fingerprint",
        "original_goal",
        "status",
        "current_stage_index",
        "max_stage_iterations",
        "max_total_iterations",
        "total_iterations_used",
        "stages",
        "events",
        "error_message",
        "created_at",
        "updated_at",
    }
)


@dataclass(frozen=True)
class RoadmapRunState:
    """One durable stage-driven roadmap run. See module docstring."""

    roadmap_run_id: str
    schema_version: int
    project_name: str
    project_root: str
    roadmap_name: str
    roadmap_fingerprint: str
    original_goal: str
    status: RoadmapStatus
    current_stage_index: int
    max_stage_iterations: int
    max_total_iterations: int
    total_iterations_used: int
    stages: tuple[StageRunRecord, ...]
    events: tuple[RoadmapEvent, ...] = ()
    error_message: str = ""
    created_at: str = ""
    updated_at: str = ""

    @property
    def current_stage(self) -> StageRunRecord:
        return self.stages[self.current_stage_index]

    @property
    def computed_total_iterations_used(self) -> int:
        """Fresh sum of every attempt's `iterations_used`, across every
        stage -- the authoritative way to check the total budget; never
        trust an incrementally-maintained running total, which would risk
        double-counting across a pause/resume of the SAME attempt.
        """
        return sum(a.iterations_used for stage in self.stages for a in stage.attempts)

    def to_dict(self) -> dict[str, object]:
        return {
            "roadmap_run_id": self.roadmap_run_id,
            "schema_version": self.schema_version,
            "project_name": self.project_name,
            "project_root": self.project_root,
            "roadmap_name": self.roadmap_name,
            "roadmap_fingerprint": self.roadmap_fingerprint,
            "original_goal": self.original_goal,
            "status": self.status.value,
            "current_stage_index": self.current_stage_index,
            "max_stage_iterations": self.max_stage_iterations,
            "max_total_iterations": self.max_total_iterations,
            "total_iterations_used": self.total_iterations_used,
            "stages": [s.to_dict() for s in self.stages],
            "events": [e.to_dict() for e in self.events],
            "error_message": self.error_message,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(data: object) -> "RoadmapRunState":
        if not isinstance(data, dict):
            raise RoadmapStateCorruptionError(f"Roadmap run state must be a mapping, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _ROADMAP_RUN_STATE_ALLOWED_KEYS)
        if unexpected:
            raise RoadmapStateCorruptionError(f"Unexpected field(s) in roadmap run state: {', '.join(unexpected)}.")

        schema_version = data.get("schema_version")
        if schema_version != ROADMAP_STATE_SCHEMA_VERSION:
            raise RoadmapStateCorruptionError(
                f"Roadmap run state has schema_version {schema_version!r}, but this version of Orch only "
                f"understands roadmap-state schema_version {ROADMAP_STATE_SCHEMA_VERSION}."
            )

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise RoadmapStateCorruptionError(f"Roadmap run state is missing a non-empty '{key}'.")
            return value

        def _int(key: str) -> int:
            value = data.get(key)
            if not isinstance(value, int) or isinstance(value, bool):
                raise RoadmapStateCorruptionError(f"Roadmap run state field '{key}' must be an integer.")
            return value

        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in RoadmapStatus}:
            raise RoadmapStateCorruptionError(f"Roadmap run state has an unrecognized status {raw_status!r}.")

        raw_stages = data.get("stages", [])
        if not isinstance(raw_stages, list) or not raw_stages:
            raise RoadmapStateCorruptionError("Roadmap run state field 'stages' must be a non-empty list.")
        stages = tuple(StageRunRecord.from_dict(s) for s in raw_stages)

        raw_events = data.get("events", [])
        if not isinstance(raw_events, list):
            raise RoadmapStateCorruptionError("Roadmap run state field 'events' must be a list.")
        events = tuple(RoadmapEvent.from_dict(e) for e in raw_events)

        current_stage_index = _int("current_stage_index")
        if not (0 <= current_stage_index < len(stages)):
            raise RoadmapStateCorruptionError(
                f"Roadmap run state field 'current_stage_index' ({current_stage_index}) is out of range "
                f"for {len(stages)} stage(s)."
            )

        return RoadmapRunState(
            roadmap_run_id=_string("roadmap_run_id"),
            schema_version=schema_version,
            project_name=_string("project_name"),
            project_root=_string("project_root"),
            roadmap_name=_string("roadmap_name"),
            roadmap_fingerprint=_string("roadmap_fingerprint"),
            original_goal=_string("original_goal", required=False),
            status=RoadmapStatus(raw_status),
            current_stage_index=current_stage_index,
            max_stage_iterations=_int("max_stage_iterations"),
            max_total_iterations=_int("max_total_iterations"),
            total_iterations_used=_int("total_iterations_used"),
            stages=stages,
            events=events,
            error_message=_string("error_message", required=False),
            created_at=_string("created_at", required=False),
            updated_at=_string("updated_at", required=False),
        )


def new_roadmap_run_state(
    *,
    roadmap_run_id: str | None = None,
    project_name: str,
    project_root: str,
    roadmap_name: str,
    roadmap_fingerprint_value: str,
    original_goal: str,
    stage_ids_and_titles: tuple[tuple[str, str], ...],
    max_stage_iterations: int = DEFAULT_MAX_STAGE_ITERATIONS,
    max_total_iterations: int = DEFAULT_MAX_TOTAL_ITERATIONS,
) -> RoadmapRunState:
    """Build a fresh `RoadmapRunState` with every stage `PENDING`.

    `roadmap_run_id`, when given, is used VERBATIM instead of generating a
    fresh one -- mirrors `orch.orchestration_session.new_orchestration_session`'s
    identical `orchestration_id` parameter: this is how
    `orch.roadmap_orchestrator.start_roadmap_run` can acquire the shared
    project-operation claim (identified by this exact ID) BEFORE the state
    itself is ever constructed/persisted.

    `max_stage_iterations`/`max_total_iterations` are clamped to their
    hard caps HERE, at creation time only -- never re-derived later from
    anything a manager/worker says (mirrors
    `orch.orchestrator._clamp_max_iterations`'s identical posture).
    """
    now = _utc_now_iso()
    stages = tuple(
        StageRunRecord(stage_id=stage_id, title=title, status=StageStatus.PENDING)
        for stage_id, title in stage_ids_and_titles
    )
    return RoadmapRunState(
        roadmap_run_id=roadmap_run_id if roadmap_run_id is not None else new_roadmap_run_id(),
        schema_version=ROADMAP_STATE_SCHEMA_VERSION,
        project_name=project_name,
        project_root=project_root,
        roadmap_name=roadmap_name,
        roadmap_fingerprint=roadmap_fingerprint_value,
        original_goal=original_goal,
        status=RoadmapStatus.RUNNING,
        current_stage_index=0,
        max_stage_iterations=_clamp(max_stage_iterations, minimum=1, maximum=MAX_STAGE_ITERATIONS_HARD_CAP),
        max_total_iterations=_clamp(max_total_iterations, minimum=1, maximum=MAX_TOTAL_ITERATIONS_HARD_CAP),
        total_iterations_used=0,
        stages=stages,
        created_at=now,
        updated_at=now,
    )


# ---------------------------------------------------------------------------
# Persistence -- mirrors `orch.orchestration_state` exactly.
# ---------------------------------------------------------------------------


def roadmaps_dir(orch_dir: Path | str) -> Path:
    """Return `<orch_dir>/state/roadmaps` -- never creates it."""
    return Path(orch_dir) / "state" / ROADMAPS_SUBDIR


def save_roadmap_run(orch_dir: Path | str, state: RoadmapRunState) -> Path:
    """Write `state` under `<orch_dir>/state/roadmaps/<roadmap_run_id>.json`, atomically."""
    directory = roadmaps_dir(orch_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{state.roadmap_run_id}.json"
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        raise RoadmapStateWriteError(f"Could not save roadmap run state under '{directory}': {exc}") from exc
    return path


def _validate_id(roadmap_run_id: str) -> None:
    if not roadmap_run_id or roadmap_run_id in (".", "..") or "/" in roadmap_run_id or "\\" in roadmap_run_id:
        raise RoadmapRunNotFoundError(f"'{roadmap_run_id}' is not a valid roadmap run ID.")


def load_roadmap_run(orch_dir: Path | str, roadmap_run_id: str) -> RoadmapRunState:
    """Load `<orch_dir>/state/roadmaps/<roadmap_run_id>.json`.

    Raises `RoadmapRunNotFoundError` if no such file exists (or
    `roadmap_run_id` is not a valid bare identifier), or
    `RoadmapStateCorruptionError` if it exists but fails strict validation.
    """
    _validate_id(roadmap_run_id)
    path = roadmaps_dir(orch_dir) / f"{roadmap_run_id}.json"
    if not path.is_file():
        raise RoadmapRunNotFoundError(
            f"No saved roadmap run with ID '{roadmap_run_id}' under '{roadmaps_dir(orch_dir)}'."
        )
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RoadmapStateCorruptionError(f"Could not read saved roadmap run '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RoadmapStateCorruptionError(f"Saved roadmap run '{path}' is not valid JSON: {exc}") from exc
    return RoadmapRunState.from_dict(data)


def list_roadmap_runs(orch_dir: Path | str) -> tuple[RoadmapRunState, ...]:
    """Return every saved roadmap run for this project, oldest first.

    Mirrors `orch.plan_loader.list_plans`/`orch.run_loader.list_runs`
    exactly -- the roadmap-run analogue neither of those two modules has.
    Exists so callers (a future GUI's API layer in particular) never need
    to scan `<orch_dir>/state/roadmaps/` directly; only this module knows
    that layout. Ordering is deterministic: by `updated_at` (an ISO-8601
    UTC timestamp, so lexicographic order is chronological order), with
    `roadmap_run_id` as a tiebreaker. Returns an empty tuple if the
    project has no saved roadmap runs yet -- never raises for that. Only
    ever reads `*.json` files directly inside `<orch_dir>/state/roadmaps/`;
    a `.tmp` file from an in-progress `save_roadmap_run` write is
    deliberately skipped. Deliberately returns the SHALLOW `RoadmapRunState`
    only (no per-stage `OrchestrationSession` loading, unlike
    `orch.roadmap_orchestrator.describe_roadmap_run`) -- cheap enough to
    call once per project on a list-style view.
    """
    directory = roadmaps_dir(orch_dir)
    if not directory.is_dir():
        return ()
    states = []
    for path in sorted(directory.glob("*.json")):
        if path.name.endswith(".tmp"):
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise RoadmapStateCorruptionError(f"Saved roadmap run '{path}' could not be read: {exc}") from exc
        states.append(RoadmapRunState.from_dict(data))
    return tuple(sorted(states, key=lambda s: (s.updated_at, s.roadmap_run_id)))


def get_most_recent_roadmap_run(orch_dir: Path | str) -> RoadmapRunState | None:
    """Return the most recently updated saved roadmap run, or `None` if none exist."""
    states = list_roadmap_runs(orch_dir)
    return states[-1] if states else None

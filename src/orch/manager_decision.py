"""Provider-independent, strictly-validated structured model of a manager's decision.

`ManagerDecision` is what a `ManagerProvider` (see `orch.providers.manager_base`)
returns in response to either a high-level goal (`analyze_goal`) or a
completed worker/execution result (`evaluate_result`). It is JSON-compatible,
deterministic in shape, and carries no provider-specific blob -- any manager
provider (OpenAI/ChatGPT today, potentially another later) must produce
exactly this schema.

MANAGER OUTPUT IS ADVISORY, NEVER EXECUTABLE AUTHORITY -- see
`orch.orchestrator`'s module docstring "MANAGER DECISION IS ADVISORY". A
`ManagerDecision` is never itself a `orch.plan_model.ProjectPlan` and is
never executed directly; `DELEGATE_TASK` only ever becomes a
`orch.worker_task.WorkerTask`, which Orch derives from a handful of
whitelisted fields (never raw manager prose concatenated verbatim) before
ever reaching a worker provider -- see `orch.worker_task.build_worker_task_from_decision`.

CRITICAL: nothing here is a permission decision. There is no field anywhere
in this schema for a permission/approval/execution-mode claim (no
"approved"/"execute_now"/"shell"/"permission" field exists in
`_ALLOWED_KEYS`) -- a manager response containing one fails validation as an
unrecognized field, exactly like `orch.plan_model`'s AI-response schema
handles the identical concern for `ProjectPlan`. Permission classification,
execution, approval, and billing policy remain exclusively Orch's own
(`orch.permissions`, `orch.executor`, `orch.billing`) -- see
`orch.orchestrator`'s "SEPARATE ROLES".

STRICT SCHEMA: a provider's JSON response may contain ONLY the fields
`_ALLOWED_KEYS` recognizes. Any other field fails validation rather than
being silently ignored (see `parse_manager_decision`).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.decision_kind import DecisionKind
from orch.errors import InvalidManagerDecisionError

_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "decision_type",
        "summary",
        "task_id",
        "objective",
        "instructions",
        "expected_outcome",
        "verification_expectations",
        "relevant_constraints",
        "questions",
        "reason",
    }
)


class ManagerDecisionType(str, Enum):
    """What kind of decision a manager reached. See module docstring."""

    DELEGATE_TASK = "delegate_task"
    GOAL_COMPLETE = "goal_complete"
    NEEDS_HUMAN_INPUT = "needs_human_input"
    CANNOT_PROCEED = "cannot_proceed"


_KIND_BY_TYPE: dict["ManagerDecisionType", DecisionKind] = {
    ManagerDecisionType.DELEGATE_TASK: DecisionKind.DELEGATE,
    ManagerDecisionType.GOAL_COMPLETE: DecisionKind.COMPLETE,
    ManagerDecisionType.NEEDS_HUMAN_INPUT: DecisionKind.NEEDS_HUMAN_INPUT,
    ManagerDecisionType.CANNOT_PROCEED: DecisionKind.CANNOT_PROCEED,
}


@dataclass(frozen=True)
class ManagerDecision:
    """One strictly-validated manager decision.

    `summary` is always required (a short, human-readable rationale) --
    every decision type needs a reason a GUI can show without inspecting
    the type-specific fields. Every OTHER field below is optional at the
    dataclass level but conditionally REQUIRED (non-empty) by
    `parse_manager_decision` depending on `decision_type` -- see that
    function's per-type validation rather than duplicating it here.

    `task_id` is the manager's own short identifier for a `DELEGATE_TASK`
    decision -- Orch never invents one on the manager's behalf, so the
    SAME manager can later recognize its own prior task in a follow-up
    evaluation. `objective`/`instructions`/`expected_outcome`/
    `verification_expectations`/`relevant_constraints` are the structured
    fields `orch.worker_task.build_worker_task_from_decision` copies,
    verbatim and individually, into a `WorkerTask` -- never a single
    concatenated blob.
    """

    decision_type: ManagerDecisionType
    summary: str
    task_id: str = ""
    objective: str = ""
    instructions: str = ""
    expected_outcome: str = ""
    verification_expectations: tuple[str, ...] = ()
    relevant_constraints: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()
    reason: str = ""

    @property
    def kind(self) -> DecisionKind:
        """Normalized shape used by `orch.orchestrator`'s shared `_drive`
        internals -- see `orch.decision_kind` module docstring. Satisfies
        `orch.decision_kind.ManagerDecisionLike` alongside
        `orch.stage_decision.StageManagerDecision`.
        """
        return _KIND_BY_TYPE[self.decision_type]

    def to_dict(self) -> dict[str, object]:
        return {
            "decision_type": self.decision_type.value,
            "summary": self.summary,
            "task_id": self.task_id,
            "objective": self.objective,
            "instructions": self.instructions,
            "expected_outcome": self.expected_outcome,
            "verification_expectations": list(self.verification_expectations),
            "relevant_constraints": list(self.relevant_constraints),
            "questions": list(self.questions),
            "reason": self.reason,
        }


# Defensive bounds applied to every manager-generated free-text field --
# see module docstring's sibling concern in `orch.orchestrator` "BOUNDED
# AI-GENERATED DATA": an oversized (malformed, runaway, or malicious)
# manager response must never balloon a persisted `OrchestrationSession`
# (a `ManagerDecision` is stored verbatim in `manager_decisions`, and a
# `DELEGATE_TASK` decision's fields flow, via
# `orch.worker_task.build_worker_task_from_decision`, into the persisted
# `WorkerTask` and any prompt built from it too). Applied here -- the
# single earliest ingestion point -- rather than separately at every
# downstream consumer, so bounding is enforced exactly once and cannot be
# bypassed by a caller that skips a later, redundant check. Truncation
# (with a visible marker), not rejection: an oversized field is a data-
# hygiene problem, not a structural validity problem, and rejecting the
# whole decision over one verbose field would be needlessly disruptive to
# an otherwise-usable response (contrast with
# `orch.providers.prompt.serialize_snapshot_for_analysis`, which rejects
# outright -- that guards Orch's OWN outbound snapshot construction, where
# silent truncation could silently misrepresent the project; this guards
# against unbounded AI OUTPUT instead).
_MAX_TEXT_FIELD_CHARS = 4000
_MAX_TASK_ID_CHARS = 200
_MAX_LIST_ITEMS = 20
_TRUNCATION_MARKER = " …(truncated)"


def _truncate(value: str, *, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + _TRUNCATION_MARKER


def _string(data: dict[str, object], key: str, *, required: bool, max_chars: int = _MAX_TEXT_FIELD_CHARS) -> str:
    value = data.get(key, "" if not required else None)
    if not isinstance(value, str):
        raise InvalidManagerDecisionError(f"Manager decision field '{key}' must be a string.")
    if required and not value:
        raise InvalidManagerDecisionError(f"Manager decision is missing a non-empty '{key}'.")
    return _truncate(value, max_chars=max_chars)


def _string_tuple(
    data: dict[str, object], key: str, *, max_items: int = _MAX_LIST_ITEMS, max_item_chars: int = _MAX_TEXT_FIELD_CHARS
) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InvalidManagerDecisionError(f"Manager decision field '{key}' must be a list of strings.")
    return tuple(_truncate(item, max_chars=max_item_chars) for item in value[:max_items])


def parse_manager_decision(data: object) -> ManagerDecision:
    """Strictly validate and convert a manager provider's raw JSON response.

    Raises `InvalidManagerDecisionError` for anything missing, mistyped,
    outside the closed schema, using an unrecognized `decision_type`, or
    missing a field that decision type requires:
      - `DELEGATE_TASK` requires non-empty `task_id`, `objective`, and
        `instructions`.
      - `NEEDS_HUMAN_INPUT` requires at least one non-empty `questions` entry.
      - `CANNOT_PROCEED` requires a non-empty `reason`.
      - `GOAL_COMPLETE` requires nothing beyond the always-required `summary`.
    Never guesses a missing field and never silently drops an unrecognized
    one -- exactly like `orch.plan_model.parse_project_plan`'s posture
    toward AI-shaped JSON.
    """
    if not isinstance(data, dict):
        raise InvalidManagerDecisionError(f"Manager decision must be a JSON object, got {type(data).__name__}.")
    unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
    if unexpected:
        raise InvalidManagerDecisionError(f"Unexpected field(s) in manager decision: {', '.join(unexpected)}.")

    raw_type = data.get("decision_type")
    if not isinstance(raw_type, str) or raw_type not in {t.value for t in ManagerDecisionType}:
        raise InvalidManagerDecisionError(f"Manager decision has an unrecognized decision_type {raw_type!r}.")
    decision_type = ManagerDecisionType(raw_type)

    summary = _string(data, "summary", required=True)
    task_id = _string(data, "task_id", required=False, max_chars=_MAX_TASK_ID_CHARS)
    objective = _string(data, "objective", required=False)
    instructions = _string(data, "instructions", required=False)
    expected_outcome = _string(data, "expected_outcome", required=False)
    verification_expectations = _string_tuple(data, "verification_expectations")
    relevant_constraints = _string_tuple(data, "relevant_constraints")
    questions = _string_tuple(data, "questions")
    reason = _string(data, "reason", required=False)

    if decision_type == ManagerDecisionType.DELEGATE_TASK:
        if not task_id:
            raise InvalidManagerDecisionError("A DELEGATE_TASK decision is missing a non-empty 'task_id'.")
        if not objective:
            raise InvalidManagerDecisionError("A DELEGATE_TASK decision is missing a non-empty 'objective'.")
        if not instructions:
            raise InvalidManagerDecisionError("A DELEGATE_TASK decision is missing a non-empty 'instructions'.")
    elif decision_type == ManagerDecisionType.NEEDS_HUMAN_INPUT:
        if not questions or not any(q.strip() for q in questions):
            raise InvalidManagerDecisionError("A NEEDS_HUMAN_INPUT decision requires at least one question.")
    elif decision_type == ManagerDecisionType.CANNOT_PROCEED:
        if not reason:
            raise InvalidManagerDecisionError("A CANNOT_PROCEED decision is missing a non-empty 'reason'.")

    return ManagerDecision(
        decision_type=decision_type,
        summary=summary,
        task_id=task_id,
        objective=objective,
        instructions=instructions,
        expected_outcome=expected_outcome,
        verification_expectations=verification_expectations,
        relevant_constraints=relevant_constraints,
        questions=questions,
        reason=reason,
    )

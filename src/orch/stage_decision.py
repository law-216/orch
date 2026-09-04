"""Strictly-validated structured model of a STAGE-SCOPED manager decision.

`StageManagerDecision` is what a `ManagerProvider` (see
`orch.providers.manager_base`) returns from `analyze_stage_goal`/
`evaluate_stage_result` -- the roadmap-mode counterpart of
`orch.manager_decision.ManagerDecision`. It exists as a SEPARATE, closed
schema (never a reinterpretation of `ManagerDecision`) because the
authority boundary between "the current human-defined stage is complete"
and "the overall project is complete" must live in code, not prompt
wording: see `StageManagerDecisionType` below -- there is NO
`project_complete`/`goal_complete` value anywhere in this schema's
vocabulary. A manager operating in stage mode is structurally unable to
declare the whole project done; only Orch's own roadmap driver
(`orch.roadmap_orchestrator`), observing that the LAST human-defined stage
reached `stage_complete`, may ever produce a `PROJECT_COMPLETE` outcome --
see that module's docstring.

Mirrors `orch.manager_decision`'s structure, trust posture, and strict
closed-schema validation exactly (same `_ALLOWED_KEYS` pattern, same
per-type required-field rules, same bounded-text truncation) so the two
schemas can never silently drift apart in how strict they are, even though
their `decision_type` vocabularies differ. See that module's docstring for
the full trust-hierarchy rationale ("MANAGER OUTPUT IS ADVISORY, NEVER
EXECUTABLE AUTHORITY", "no field for a permission/approval claim") --
identical here.

`StageManagerDecision.kind` (see `orch.decision_kind.DecisionKind`) is what
lets `orch.orchestrator`'s shared `_drive` internals treat this and
`ManagerDecision` uniformly for control flow, without ever confusing their
distinct `decision_type` vocabularies.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.decision_kind import DecisionKind
from orch.errors import InvalidStageManagerDecisionError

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


class StageManagerDecisionType(str, Enum):
    """What kind of decision a stage-scoped manager reached.

    Deliberately has NO member meaning "the whole project is complete" --
    see module docstring. `STAGE_COMPLETE` can only ever mean "the CURRENT
    stage, as Orch defined it in this request, is complete".
    """

    DELEGATE_STAGE_TASK = "delegate_stage_task"
    STAGE_COMPLETE = "stage_complete"
    NEEDS_HUMAN_INPUT = "needs_human_input"
    CANNOT_PROCEED = "cannot_proceed"


_KIND_BY_TYPE: dict[StageManagerDecisionType, DecisionKind] = {
    StageManagerDecisionType.DELEGATE_STAGE_TASK: DecisionKind.DELEGATE,
    StageManagerDecisionType.STAGE_COMPLETE: DecisionKind.COMPLETE,
    StageManagerDecisionType.NEEDS_HUMAN_INPUT: DecisionKind.NEEDS_HUMAN_INPUT,
    StageManagerDecisionType.CANNOT_PROCEED: DecisionKind.CANNOT_PROCEED,
}


@dataclass(frozen=True)
class StageManagerDecision:
    """One strictly-validated stage-scoped manager decision. See module docstring.

    Field shapes mirror `orch.manager_decision.ManagerDecision` exactly --
    see that class's docstring for what each field means and how
    `orch.worker_task.build_worker_task_from_decision` consumes them
    (unchanged: it accepts anything satisfying
    `orch.decision_kind.ManagerDecisionLike`, this type included).
    """

    decision_type: StageManagerDecisionType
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


# Identical bounds to `orch.manager_decision` -- see that module's docstring
# "BOUNDED AI-GENERATED DATA" for the rationale; kept as separate constants
# (not imported) so the two schemas' bounds can be tuned independently in
# the future without coupling them.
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
        raise InvalidStageManagerDecisionError(f"Stage manager decision field '{key}' must be a string.")
    if required and not value:
        raise InvalidStageManagerDecisionError(f"Stage manager decision is missing a non-empty '{key}'.")
    return _truncate(value, max_chars=max_chars)


def _string_tuple(
    data: dict[str, object], key: str, *, max_items: int = _MAX_LIST_ITEMS, max_item_chars: int = _MAX_TEXT_FIELD_CHARS
) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InvalidStageManagerDecisionError(f"Stage manager decision field '{key}' must be a list of strings.")
    return tuple(_truncate(item, max_chars=max_item_chars) for item in value[:max_items])


def parse_stage_manager_decision(data: object) -> StageManagerDecision:
    """Strictly validate and convert a stage-mode manager provider's raw
    JSON response.

    Raises `InvalidStageManagerDecisionError` for anything missing,
    mistyped, outside the closed schema, using an unrecognized
    `decision_type` (including, critically, `"goal_complete"` or
    `"project_complete"` -- neither is a member of
    `StageManagerDecisionType`), or missing a field that decision type
    requires. Mirrors `orch.manager_decision.parse_manager_decision`'s
    per-type rules exactly:
      - `DELEGATE_STAGE_TASK` requires non-empty `task_id`, `objective`,
        `instructions`.
      - `NEEDS_HUMAN_INPUT` requires at least one non-empty `questions` entry.
      - `CANNOT_PROCEED` requires a non-empty `reason`.
      - `STAGE_COMPLETE` requires nothing beyond the always-required `summary`.
    """
    if not isinstance(data, dict):
        raise InvalidStageManagerDecisionError(
            f"Stage manager decision must be a JSON object, got {type(data).__name__}."
        )
    unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
    if unexpected:
        raise InvalidStageManagerDecisionError(f"Unexpected field(s) in stage manager decision: {', '.join(unexpected)}.")

    raw_type = data.get("decision_type")
    if not isinstance(raw_type, str) or raw_type not in {t.value for t in StageManagerDecisionType}:
        raise InvalidStageManagerDecisionError(
            f"Stage manager decision has an unrecognized decision_type {raw_type!r}."
        )
    decision_type = StageManagerDecisionType(raw_type)

    summary = _string(data, "summary", required=True)
    task_id = _string(data, "task_id", required=False, max_chars=_MAX_TASK_ID_CHARS)
    objective = _string(data, "objective", required=False)
    instructions = _string(data, "instructions", required=False)
    expected_outcome = _string(data, "expected_outcome", required=False)
    verification_expectations = _string_tuple(data, "verification_expectations")
    relevant_constraints = _string_tuple(data, "relevant_constraints")
    questions = _string_tuple(data, "questions")
    reason = _string(data, "reason", required=False)

    if decision_type == StageManagerDecisionType.DELEGATE_STAGE_TASK:
        if not task_id:
            raise InvalidStageManagerDecisionError("A DELEGATE_STAGE_TASK decision is missing a non-empty 'task_id'.")
        if not objective:
            raise InvalidStageManagerDecisionError("A DELEGATE_STAGE_TASK decision is missing a non-empty 'objective'.")
        if not instructions:
            raise InvalidStageManagerDecisionError(
                "A DELEGATE_STAGE_TASK decision is missing a non-empty 'instructions'."
            )
    elif decision_type == StageManagerDecisionType.NEEDS_HUMAN_INPUT:
        if not questions or not any(q.strip() for q in questions):
            raise InvalidStageManagerDecisionError("A NEEDS_HUMAN_INPUT decision requires at least one question.")
    elif decision_type == StageManagerDecisionType.CANNOT_PROCEED:
        if not reason:
            raise InvalidStageManagerDecisionError("A CANNOT_PROCEED decision is missing a non-empty 'reason'.")

    return StageManagerDecision(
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

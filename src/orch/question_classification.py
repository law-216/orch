"""Provider-independent classification of a worker-raised plan question.

See `orch.plan_model`'s "SCHEMA VERSIONING" (`PLAN_SCHEMA_VERSION_V3`) for
where `PlanQuestion` is actually produced, and `orch.orchestration_session`'s
`PersistedPlanQuestion` for the durable, session-scoped record built from
one.

CRITICAL: this classification is a worker-PROPOSED signal, never itself a
routing decision -- exactly like `PlanStep.rationale`/`proposed_action_type`
are proposals `orch.plan_permissions` alone turns into an actual outcome
(see that module's docstring). Here, the deterministic mapping from
classification to outcome (never pause the human for a routine question,
never let anything but `HUMAN_DECISION_REQUIRED` pause the human) lives in
`orch.orchestrator` -- a worker cannot downgrade a genuinely consequential
question by mislabeling it, because Orch's own fail-closed defaults (an
unrecognized/legacy question is always treated as `HUMAN_DECISION_REQUIRED`)
mean the classification can only ever be trusted to DE-escalate for the one
class explicitly defined as safe (`ROUTINE_IMPLEMENTATION`).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.errors import InvalidPlanResponseError

_MAX_QUESTION_TEXT_CHARS = 2000
_MAX_RATIONALE_CHARS = 2000


class QuestionClassification(str, Enum):
    """What kind of question a worker raised while producing a plan.

    ROUTINE_IMPLEMENTATION: an ordinary implementation choice (filenames,
    module layout, CLI flag-vs-subcommand, test layout, standard-library
    choices, ordinary refactoring) -- never pauses the human.

    CAPABILITY_LIMITATION: the worker believes Orch/the executor lacks a
    capability the task needs -- routed as evidence alongside Orch's own
    capability manifest / execution-refusal evidence, never relayed to the
    human as a product question.

    HUMAN_DECISION_REQUIRED: genuinely consequential (credentials, paid
    usage, deployment, remote push, destructive actions, security-sensitive
    permission changes, materially ambiguous product requirements) -- always
    pauses the human, durably.
    """

    ROUTINE_IMPLEMENTATION = "routine_implementation"
    CAPABILITY_LIMITATION = "capability_limitation"
    HUMAN_DECISION_REQUIRED = "human_decision_required"


_KNOWN_CLASSIFICATION_VALUES: frozenset[str] = frozenset(c.value for c in QuestionClassification)

_ALLOWED_QUESTION_KEYS: frozenset[str] = frozenset({"question_id", "text", "classification", "rationale"})


@dataclass(frozen=True)
class PlanQuestion:
    """One structured, classified question a worker raised for a `ProjectPlan`
    (schema v3+ -- see `orch.plan_model`). `question_id` is worker-supplied
    and only required to be unique WITHIN one plan's `structured_questions`
    -- never globally unique, never used as a lookup key outside that plan
    (see `orch.orchestration_session.PersistedPlanQuestion.question_id` for
    the durable, session-scoped identifier derived from this one).
    """

    question_id: str
    text: str
    classification: QuestionClassification
    rationale: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "question_id": self.question_id,
            "text": self.text,
            "classification": self.classification.value,
            "rationale": self.rationale,
        }

    @staticmethod
    def from_dict(data: object, *, index: int) -> "PlanQuestion":
        if not isinstance(data, dict):
            raise InvalidPlanResponseError(f"Question at index {index} must be a JSON object.")
        unexpected = sorted(set(data.keys()) - _ALLOWED_QUESTION_KEYS)
        if unexpected:
            raise InvalidPlanResponseError(
                f"Unexpected field(s) in question at index {index}: {', '.join(unexpected)}."
            )

        question_id = data.get("question_id")
        if not isinstance(question_id, str) or not question_id.strip():
            raise InvalidPlanResponseError(f"Question at index {index} is missing a non-empty 'question_id'.")

        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise InvalidPlanResponseError(f"Question '{question_id}' is missing non-empty 'text'.")
        if len(text) > _MAX_QUESTION_TEXT_CHARS:
            raise InvalidPlanResponseError(
                f"Question '{question_id}' field 'text' exceeds {_MAX_QUESTION_TEXT_CHARS} characters."
            )

        raw_classification = data.get("classification")
        if not isinstance(raw_classification, str) or raw_classification not in _KNOWN_CLASSIFICATION_VALUES:
            raise InvalidPlanResponseError(
                f"Question '{question_id}' has an unrecognized classification {raw_classification!r}. "
                f"Known classifications: {', '.join(sorted(_KNOWN_CLASSIFICATION_VALUES))}."
            )

        rationale = data.get("rationale", "")
        if not isinstance(rationale, str):
            raise InvalidPlanResponseError(f"Question '{question_id}' field 'rationale' must be a string.")
        if len(rationale) > _MAX_RATIONALE_CHARS:
            raise InvalidPlanResponseError(
                f"Question '{question_id}' field 'rationale' exceeds {_MAX_RATIONALE_CHARS} characters."
            )

        return PlanQuestion(
            question_id=question_id,
            text=text,
            classification=QuestionClassification(raw_classification),
            rationale=rationale,
        )

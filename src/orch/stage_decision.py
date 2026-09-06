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
from orch.errors import InvalidStageManagerDecisionError, OrchestrationStateCorruptionError
from orch.verification_requirement import RequiredVerificationCommand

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
        "acceptance_criteria_evidence",
        "required_commands",
        "mutation_allowed",
    }
)

_MAX_ACCEPTANCE_CRITERIA_CLAIMS = 20
_MAX_REQUIRED_COMMANDS = 10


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


_CLAIM_ALLOWED_KEYS: frozenset[str] = frozenset({"criterion", "evidence_refs"})
_MAX_CRITERION_CHARS = 2000
_MAX_EVIDENCE_REFS_PER_CLAIM = 20
_MAX_REF_CHARS = 500


@dataclass(frozen=True)
class AcceptanceCriterionClaim:
    """One manager-PROPOSED (never Orch-trusted) claim that a roadmap
    stage's acceptance criterion is satisfied, plus the evidence references
    it believes support that -- see `orch.stage_evidence`'s module
    docstring for how Orch deterministically verifies (never trusts) this.
    Defined here, not in `orch.stage_evidence`, purely to avoid a circular
    import (`orch.stage_evidence` depends on `orch.orchestration_evidence`,
    which depends on `orch.orchestration_session`, which already depends on
    THIS module for `StageManagerDecision` itself).
    """

    criterion: str
    evidence_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {"criterion": self.criterion, "evidence_refs": list(self.evidence_refs)}

    @staticmethod
    def from_dict(data: object) -> "AcceptanceCriterionClaim":
        if not isinstance(data, dict):
            raise InvalidStageManagerDecisionError(f"Malformed acceptance-criterion claim: {data!r}")
        unexpected = sorted(set(data.keys()) - _CLAIM_ALLOWED_KEYS)
        if unexpected:
            raise InvalidStageManagerDecisionError(
                f"Unexpected field(s) in acceptance-criterion claim: {', '.join(unexpected)}."
            )
        criterion = data.get("criterion")
        if not isinstance(criterion, str) or not criterion.strip():
            raise InvalidStageManagerDecisionError("Acceptance-criterion claim is missing a non-empty 'criterion'.")
        if len(criterion) > _MAX_CRITERION_CHARS:
            raise InvalidStageManagerDecisionError(
                f"Acceptance-criterion claim 'criterion' exceeds {_MAX_CRITERION_CHARS} characters."
            )
        raw_refs = data.get("evidence_refs", [])
        if not isinstance(raw_refs, list) or not all(isinstance(r, str) for r in raw_refs):
            raise InvalidStageManagerDecisionError("Acceptance-criterion claim field 'evidence_refs' must be a list of strings.")
        if len(raw_refs) > _MAX_EVIDENCE_REFS_PER_CLAIM:
            raise InvalidStageManagerDecisionError(
                f"Acceptance-criterion claim has {len(raw_refs)} evidence_refs, exceeding the maximum of "
                f"{_MAX_EVIDENCE_REFS_PER_CLAIM}."
            )
        refs = tuple(r[:_MAX_REF_CHARS] for r in raw_refs)
        return AcceptanceCriterionClaim(criterion=criterion, evidence_refs=refs)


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
    # Only meaningful when `decision_type == STAGE_COMPLETE` -- see
    # `AcceptanceCriterionClaim`/`orch.stage_evidence.evaluate_acceptance_criteria`.
    # Always empty for every other decision type (never required, never
    # validated against the stage's real acceptance criteria here -- that
    # cross-check, and the actual VERIFIED/PARTIALLY_VERIFIED/UNVERIFIED
    # determination, happens in `orch.stage_evidence`, not here).
    acceptance_criteria_evidence: tuple[AcceptanceCriterionClaim, ...] = ()
    # Only meaningful when `decision_type == DELEGATE_STAGE_TASK` -- see
    # `orch.verification_requirement`'s module docstring. Copied verbatim
    # onto the resulting `orch.worker_task.WorkerTask` (never Orch- or
    # AI-authored beyond what the manager proposed here) and deterministically
    # enforced against the worker's plan by `orch.orchestrator._advance_worker_completed`
    # BEFORE execution -- never executed as a result of this decision alone.
    required_commands: tuple[RequiredVerificationCommand, ...] = ()
    # Only meaningful when `decision_type == DELEGATE_STAGE_TASK`. `True`
    # (default) preserves today's behavior exactly. `False` marks this a
    # read-only verification task: the worker's plan may only contain
    # read/test/project-verification actions -- any create/edit/delete/
    # directory-mutation step is deterministically stripped before
    # execution (see `orch.orchestrator._advance_worker_completed`), never
    # merely discouraged by prose.
    mutation_allowed: bool = True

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
            "acceptance_criteria_evidence": [c.to_dict() for c in self.acceptance_criteria_evidence],
            "required_commands": [c.to_dict() for c in self.required_commands],
            "mutation_allowed": self.mutation_allowed,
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

    raw_claims = data.get("acceptance_criteria_evidence", [])
    if not isinstance(raw_claims, list):
        raise InvalidStageManagerDecisionError("Stage manager decision field 'acceptance_criteria_evidence' must be a list.")
    if len(raw_claims) > _MAX_LIST_ITEMS:
        raise InvalidStageManagerDecisionError(
            f"Stage manager decision has {len(raw_claims)} acceptance_criteria_evidence entries, exceeding the "
            f"maximum of {_MAX_LIST_ITEMS}."
        )
    acceptance_criteria_evidence = tuple(AcceptanceCriterionClaim.from_dict(c) for c in raw_claims)

    raw_required_commands = data.get("required_commands", [])
    if not isinstance(raw_required_commands, list):
        raise InvalidStageManagerDecisionError("Stage manager decision field 'required_commands' must be a list.")
    if len(raw_required_commands) > _MAX_REQUIRED_COMMANDS:
        raise InvalidStageManagerDecisionError(
            f"Stage manager decision has {len(raw_required_commands)} required_commands entries, exceeding the "
            f"maximum of {_MAX_REQUIRED_COMMANDS}."
        )
    try:
        required_commands = tuple(RequiredVerificationCommand.from_dict(c) for c in raw_required_commands)
    except OrchestrationStateCorruptionError as exc:
        raise InvalidStageManagerDecisionError(str(exc)) from exc

    mutation_allowed = data.get("mutation_allowed", True)
    if not isinstance(mutation_allowed, bool):
        raise InvalidStageManagerDecisionError("Stage manager decision field 'mutation_allowed' must be a boolean.")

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
        acceptance_criteria_evidence=acceptance_criteria_evidence,
        required_commands=required_commands,
        mutation_allowed=mutation_allowed,
    )

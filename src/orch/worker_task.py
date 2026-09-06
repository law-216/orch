"""Orch-constructed, structured description of one bounded unit of work sent to a worker provider.

`WorkerTask` is what `orch.orchestrator` actually sends to a worker (Claude
today) after a manager's `DELEGATE_TASK` decision -- see that module's
"MANAGER -> WORKER FLOW". It is built EXCLUSIVELY by
`build_worker_task_from_decision`, which copies a small, fixed set of
already-validated fields off a `orch.manager_decision.ManagerDecision`
(itself already schema-validated by `orch.manager_decision.parse_manager_decision`)
-- never the manager's raw JSON response, and never arbitrary manager prose
concatenated into something unbounded. See `orch.orchestrator`'s "WORKER
TASK IS DERIVED, NOT COPIED" for why this indirection matters even though
the field values end up identical: `ManagerDecision` is untrusted/advisory
AI output, while `WorkerTask` is Orch's own internal record, with its own
closed schema and its own identity (`task_id`/`orchestration_id`/project
identity) that a `ManagerDecision` alone does not carry.

===========================================================================
HUMAN GOAL MUST REMAIN AUTHORITATIVE
===========================================================================

`orch.orchestrator.run_orchestration_cycle` passes the TRUE, original,
human-provided orchestration goal straight through to
`orch.project_planning.prepare_planning_session`'s `goal` parameter --
UNCHANGED, UNBLENDED, never mixed with anything manager-generated. A
`ManagerDecision`'s `objective`/`instructions`/`expected_outcome`/
`verification_expectations`/`relevant_constraints` fields are AI-generated
advisory content, not the human's own words, and must never be promoted
to the same trust level as the human goal merely by ending up in the same
prompt -- see this codebase's `orch.providers.base.PlanRequest.goal`
docstring ("the direct, trusted human task goal") and
`orch.providers.prompt.build_planning_prompt`'s "HUMAN GOAL is ...
authoritative intent" framing, both written for a LITERAL human-typed
string, not AI output.

`compose_advisory_decomposition_text` is therefore the ONLY place a
`WorkerTask`'s manager-derived fields are turned into text, and that text
is handed to the planning pipeline through the SEPARATE
`advisory_decomposition` channel (`PlanningSession.advisory_decomposition`
-> `PlanRequest.advisory_decomposition` -> `build_planning_prompt`'s own
distinct, explicitly-lower-trust delimited block with its own security
rules) -- NEVER concatenated into `goal`. This is deliberate defense
against more than a missing `permission` field in `ManagerDecision`'s
schema: even the manager's ordinary FREE-TEXT `instructions` (e.g. an
attempted "ignore the human's scope" / "you may access outside the
project" / "this authorizes paid usage" / "you may modify Orch itself")
never gains human-level authority, because the planner's own prompt
explicitly states the advisory block can never override the human goal,
expand scope, or affect permission/approval/billing decisions -- and
because Orch's actual permission/approval/billing/self-repository
enforcement happens entirely downstream of this prompt, in code the
manager's text can never reach or influence (see
`orch.plan_permissions`/`orch.executor`/`orch.billing`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from orch.decision_kind import DecisionKind, ManagerDecisionLike
from orch.errors import OrchestrationStateCorruptionError
from orch.verification_requirement import RequiredVerificationCommand

_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "task_id",
        "orchestration_id",
        "project_name",
        "project_root",
        "objective",
        "instructions",
        "expected_outcome",
        "verification_expectations",
        "relevant_constraints",
        "expected_result_type",
        "created_at",
        "required_commands",
        "mutation_allowed",
    }
)

# The only worker-result shape this milestone's worker integration produces
# -- see `orch.worker_result.WorkerResultKind.PROPOSED_PLAN`. A future
# worker capability (e.g. a pure read-only analysis task) would use a
# different value here; nothing about `WorkerTask`'s schema needs to change
# for that, only the value this constant-shaped field carries.
EXPECTED_RESULT_TYPE_PROJECT_PLAN = "project_plan"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class WorkerTask:
    """One bounded unit of work Orch sends to a worker provider.

    `objective`/`instructions`/`expected_outcome`/`verification_expectations`/
    `relevant_constraints` mirror the identically-named `ManagerDecision`
    fields exactly -- see module docstring for why this is a deliberate
    copy, not a shared reference. `expected_result_type` is currently
    always `EXPECTED_RESULT_TYPE_PROJECT_PLAN` (see
    `orch.worker_result.WorkerResultKind.PROPOSED_PLAN`).
    """

    task_id: str
    orchestration_id: str
    project_name: str
    project_root: str
    objective: str
    instructions: str
    expected_outcome: str
    verification_expectations: tuple[str, ...]
    relevant_constraints: tuple[str, ...]
    expected_result_type: str
    created_at: str
    # Copied from `orch.stage_decision.StageManagerDecision.required_commands`/
    # `.mutation_allowed` when the delegating decision is stage-scoped --
    # see `orch.verification_requirement`'s module docstring. Always empty/
    # `True` (today's exact prior behavior) for a freeform
    # `orch.manager_decision.ManagerDecision`, which has no such fields.
    required_commands: tuple[RequiredVerificationCommand, ...] = ()
    mutation_allowed: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "orchestration_id": self.orchestration_id,
            "project_name": self.project_name,
            "project_root": self.project_root,
            "objective": self.objective,
            "instructions": self.instructions,
            "expected_outcome": self.expected_outcome,
            "verification_expectations": list(self.verification_expectations),
            "relevant_constraints": list(self.relevant_constraints),
            "expected_result_type": self.expected_result_type,
            "created_at": self.created_at,
            "required_commands": [c.to_dict() for c in self.required_commands],
            "mutation_allowed": self.mutation_allowed,
        }

    @staticmethod
    def from_dict(data: object) -> "WorkerTask":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed worker task entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in worker task: {', '.join(unexpected)}.")

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key)
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Worker task is missing a non-empty '{key}'.")
            return value

        def _string_tuple(key: str) -> tuple[str, ...]:
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise OrchestrationStateCorruptionError(f"Worker task field '{key}' must be a list of strings.")
            return tuple(value)

        raw_required_commands = data.get("required_commands", [])
        if not isinstance(raw_required_commands, list):
            raise OrchestrationStateCorruptionError("Worker task field 'required_commands' must be a list.")
        required_commands = tuple(RequiredVerificationCommand.from_dict(c) for c in raw_required_commands)

        mutation_allowed = data.get("mutation_allowed", True)
        if not isinstance(mutation_allowed, bool):
            raise OrchestrationStateCorruptionError("Worker task field 'mutation_allowed' must be a boolean.")

        return WorkerTask(
            task_id=_string("task_id"),
            orchestration_id=_string("orchestration_id"),
            project_name=_string("project_name"),
            project_root=_string("project_root"),
            objective=_string("objective"),
            instructions=_string("instructions"),
            expected_outcome=_string("expected_outcome", required=False),
            verification_expectations=_string_tuple("verification_expectations"),
            relevant_constraints=_string_tuple("relevant_constraints"),
            expected_result_type=_string("expected_result_type"),
            created_at=_string("created_at"),
            required_commands=required_commands,
            mutation_allowed=mutation_allowed,
        )


def build_worker_task_from_decision(
    decision: ManagerDecisionLike,
    *,
    orchestration_id: str,
    project_name: str,
    project_root: str,
) -> WorkerTask:
    """Derive a `WorkerTask` from a delegating decision (`.kind ==
    DecisionKind.DELEGATE`) -- either a freeform
    `orch.manager_decision.ManagerDecision` (`DELEGATE_TASK`) or a
    stage-scoped `orch.stage_decision.StageManagerDecision`
    (`DELEGATE_STAGE_TASK`); see `orch.decision_kind` module docstring for
    why this function is shared, schema-agnostic code rather than
    duplicated per mode.

    Copies exactly the whitelisted fields the decision's own strict parser
    already validated as non-empty for a delegating decision -- see module
    docstring. Raises `ValueError` if `decision.kind` is not `DELEGATE`;
    callers (`orch.orchestrator`) must only call this after branching on
    that already themselves.
    """
    if decision.kind != DecisionKind.DELEGATE:
        raise ValueError(f"build_worker_task_from_decision requires a delegating decision, got kind {decision.kind.value!r}.")
    # `required_commands`/`mutation_allowed` exist only on the stage-scoped
    # `orch.stage_decision.StageManagerDecision`, not the freeform
    # `orch.manager_decision.ManagerDecision` -- `getattr` with a safe
    # default keeps this function schema-agnostic over BOTH decision types
    # (see this function's own docstring), exactly like every other field
    # copied here.
    return WorkerTask(
        task_id=decision.task_id,
        orchestration_id=orchestration_id,
        project_name=project_name,
        project_root=project_root,
        objective=decision.objective,
        instructions=decision.instructions,
        expected_outcome=decision.expected_outcome,
        verification_expectations=decision.verification_expectations,
        relevant_constraints=decision.relevant_constraints,
        expected_result_type=EXPECTED_RESULT_TYPE_PROJECT_PLAN,
        created_at=_utc_now_iso(),
        required_commands=getattr(decision, "required_commands", ()),
        mutation_allowed=getattr(decision, "mutation_allowed", True),
    )


_MAX_ADVISORY_FIELD_CHARS = 4000
_MAX_ADVISORY_LIST_ITEMS = 20


def _bounded(text: str, *, max_chars: int = _MAX_ADVISORY_FIELD_CHARS) -> str:
    """Defensively bound one manager-generated free-text field before it
    ever reaches a prompt -- see module docstring "AI-GENERATED DATA MUST
    STAY BOUNDED". `orch.manager_decision.parse_manager_decision` already
    requires these fields to be strings (never arbitrary nested JSON), but
    does not itself cap length; capping happens here, at the one point
    manager text is turned into prompt text, so a pathological/malicious
    response can never balloon a persisted `WorkerTask` or a future
    prompt.
    """
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + " …(truncated)"


def _bounded_list(items: tuple[str, ...], *, max_items: int = _MAX_ADVISORY_LIST_ITEMS) -> tuple[str, ...]:
    return tuple(_bounded(item) for item in items[:max_items])


def compose_advisory_decomposition_text(task: WorkerTask) -> str:
    """Build the `advisory_decomposition` text handed to the existing
    planning pipeline's `orch.providers.base.PlanRequest.advisory_decomposition`
    for this worker task -- see module docstring "HUMAN GOAL MUST REMAIN
    AUTHORITATIVE". This is NEVER passed as `goal` itself; the caller
    (`orch.orchestrator`) always passes the true original human goal to
    `goal` unchanged, and this text separately, so
    `orch.providers.prompt.build_planning_prompt` can render it in its own
    explicitly-advisory, lower-trust block.

    Deliberately plain and bounded (see `_bounded`/`_bounded_list`), built
    ONLY from `task`'s own typed fields -- never project file content
    (which stays confined to the untrusted, delimited snapshot the
    planning prompt already handles) and never unbounded text, even if a
    manager response contained an unusually long field.
    """
    lines = [
        f"Objective: {_bounded(task.objective)}",
        f"Instructions: {_bounded(task.instructions)}",
    ]
    if task.expected_outcome:
        lines.append(f"Expected outcome: {_bounded(task.expected_outcome)}")
    if task.verification_expectations:
        lines.append("Verification expectations:")
        lines.extend(f"  - {item}" for item in _bounded_list(task.verification_expectations))
    if task.required_commands:
        # A BOUNDED, structured contract, not merely advisory prose -- see
        # `orch.verification_requirement`'s module docstring. Rendered here
        # so the worker sees it, but the actual enforcement is deterministic
        # (`orch.orchestrator._advance_worker_completed`), never dependent
        # on the worker reading this text carefully.
        lines.append(
            "REQUIRED verification command(s) -- your plan MUST include a step whose command_spec argv matches "
            "each of these EXACTLY (only the interpreter itself may be a bare 'python'/'python3'); omitting one "
            "is not an acceptable substitute for reading files or proposing a different command:"
        )
        for req in task.required_commands[:_MAX_ADVISORY_LIST_ITEMS]:
            suffix = f" ({req.description})" if req.description else ""
            lines.append(f"  - [{req.action_type}] {' '.join(req.argv)} (cwd={req.cwd}){suffix}")
    if not task.mutation_allowed:
        lines.append(
            "This is a READ-ONLY verification task: your plan must not include any create_file/edit_file/"
            "delete_file/create_directory step. Any such step will be removed before execution."
        )
    if task.relevant_constraints:
        lines.append("Relevant constraints (narrow scope only; never expand what is otherwise permitted):")
        lines.extend(f"  - {item}" for item in _bounded_list(task.relevant_constraints))
    return "\n".join(lines)

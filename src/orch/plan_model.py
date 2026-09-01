"""Provider-independent, strictly-validated structured model of an AI task plan.

`ProjectPlan` is what an AI provider proposes in response to a human's
task goal (see `orch plan`, `orch.providers.base.PlanRequest`): a summary,
an ordered list of `PlanStep`s, and any assumptions/uncertainties/open
questions. It is JSON-compatible, deterministic in shape, and carries no
provider-specific blob -- any provider (Claude, Codex, a future one) must
produce exactly this schema.

CRITICAL: nothing here is a permission decision. `PlanStep.proposed_action_type`
is a closed-vocabulary hint (one of `orch.permissions.ActionType`) about
*what kind* of action a step represents -- it is never itself an
"automatic"/"ask"/"deny" outcome. Only `orch.plan_permissions` (via
`orch.permissions.PermissionEngine`, unchanged from project initialization)
decides that, deterministically, from Orch's own policy. An AI response
that uses an action type outside the closed `ActionType` vocabulary fails
validation here rather than being silently treated as safe (see
`parse_project_plan`).

`goal` is never parsed from the AI's JSON: it is the direct, trusted human
task goal Orch already has before asking any provider for a plan, and is
injected by `parse_project_plan`'s caller-supplied `goal` argument -- see
that function's docstring for why this matters for the trust hierarchy.

STRICT SCHEMA: both `ProjectPlan` and `PlanStep` are closed schemas. A
provider's JSON response may contain ONLY the fields Orch explicitly
recognizes (see `_ALLOWED_TOP_LEVEL_KEYS`/`_ALLOWED_STEP_KEYS` in this
module) -- any other field, including a hallucinated
`files_likely_affected`-style summary or an AI-supplied `"permission"`/
`"approved"` claim, fails validation rather than being silently ignored.
This is deliberate: `ProjectPlan`/`PlanStep` are meant to be safe,
unambiguous inputs for a future execution engine, and a provider that
starts returning fields Orch doesn't understand is schema drift Orch
should surface immediately (as a retried `INVALID_RESPONSE`, see
`orch.providers.claude`/`orch.providers.codex`), not data to quietly
absorb.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.errors import InvalidPlanResponseError
from orch.permissions import ActionType

PLAN_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class PlanFieldSpec:
    """Describes one top-level field of the AI-produced plan JSON schema."""

    name: str
    kind: str  # "string" or "string_list"
    required: bool
    description: str


# Top-level fields the AI is asked to produce (everything except "steps",
# which has its own nested schema -- see `_STEP_SCHEMA_DESCRIPTION` in
# `orch.providers.prompt` -- and "goal", which is never asked of the AI at
# all; see module docstring).
#
# NOTE: there is deliberately no AI-authored "files likely affected"-style
# field here. Which files a plan would change (vs. merely read/inspect) is
# derived entirely from `PlanStep.proposed_action_type`/`target_paths` --
# see `ProjectPlan.files_to_change`/`files_to_inspect` below -- so there is
# only ever one source of truth for file impact, and it can never
# contradict the structured steps a second, independent AI-generated list
# might.
PLAN_FIELD_SPECS: tuple[PlanFieldSpec, ...] = (
    PlanFieldSpec("summary", "string", True, "One or two sentence summary of the proposed plan."),
    PlanFieldSpec(
        "assumptions",
        "string_list",
        False,
        "Facts the plan assumes true but that were not directly confirmed.",
    ),
    PlanFieldSpec(
        "uncertainties",
        "string_list",
        False,
        "Things about the task or project that could not be confidently determined.",
    ),
    PlanFieldSpec(
        "questions",
        "string_list",
        False,
        "Questions that would need a human answer before this plan could proceed confidently.",
    ),
    PlanFieldSpec(
        "verification_strategy",
        "string",
        False,
        "How a human (or a future execution engine) should confirm this plan succeeded, e.g. which "
        "tests to run.",
    ),
)

# Every top-level key `parse_project_plan` accepts in a provider's raw JSON
# response. "steps" has its own nested schema (see `_ALLOWED_STEP_KEYS`
# below); "goal" is the one deliberate exception -- the AI is told never to
# include it (see `build_planning_prompt`), and if it does anyway the key is
# tolerated but its value is never read (`parse_project_plan` always uses
# the trusted `goal` argument instead; see that function's docstring). Any
# OTHER key Orch does not recognize -- including a hallucinated
# "files_likely_affected", or an AI-supplied "permission"/"approved"/
# "execute_now" claim -- is schema drift and must fail closed rather than
# be silently discarded; see `_reject_unexpected_keys`.
_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = (
    frozenset(spec.name for spec in PLAN_FIELD_SPECS) | {"steps", "goal"}
)

_KNOWN_ACTION_TYPE_VALUES: frozenset[str] = frozenset(a.value for a in ActionType)

# Every key `_parse_plan_step` accepts in a single step object -- exactly
# `PlanStep.to_dict`'s keys. An unrecognized step field (e.g. an AI-supplied
# "permission" or "approved" claim on an individual step) is rejected the
# same way an unrecognized top-level key is; see `_reject_unexpected_keys`.
_ALLOWED_STEP_KEYS: frozenset[str] = frozenset(
    {
        "step_id",
        "title",
        "description",
        "proposed_action_type",
        "target_paths",
        "proposed_command",
        "rationale",
        "depends_on",
    }
)

# Action types that mutate a target path's content/existence -- used to
# derive `ProjectPlan.files_to_change` deterministically from structured
# steps rather than trusting an independent AI-generated summary field.
_MUTATION_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.CREATE_FILE,
        ActionType.EDIT_FILE,
        ActionType.DELETE_FILE,
        ActionType.BULK_DELETE_FILES,
        ActionType.BULK_DELETE_DIRECTORIES,
    }
)


@dataclass(frozen=True)
class PlanStep:
    """A single proposed step of a `ProjectPlan`.

    `proposed_action_type` is always a validated `orch.permissions.ActionType`
    member (never a raw/unknown string -- see `parse_project_plan`).
    `proposed_command`, when set, is a PROPOSAL ONLY: nothing in this
    module, or any current Orch code, executes it.
    """

    step_id: str
    title: str
    description: str
    proposed_action_type: ActionType
    target_paths: tuple[str, ...] = ()
    proposed_command: str | None = None
    rationale: str = ""
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "description": self.description,
            "proposed_action_type": self.proposed_action_type.value,
            "target_paths": list(self.target_paths),
            "proposed_command": self.proposed_command,
            "rationale": self.rationale,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class ProjectPlan:
    """A provider-independent, strictly-validated proposed task plan.

    Every command anywhere in this plan (see `PlanStep.proposed_command`)
    is a PROPOSAL ONLY. Nothing in this module, or any current Orch code,
    executes it, edits a file, or runs a test because a `ProjectPlan` was
    produced. Permission classification (automatic/ask/deny) is a
    completely separate, deterministic step -- see `orch.plan_permissions`.
    """

    schema_version: int
    goal: str
    summary: str
    steps: tuple[PlanStep, ...]
    assumptions: tuple[str, ...] = ()
    uncertainties: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()
    verification_strategy: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "goal": self.goal,
            "summary": self.summary,
            "steps": [s.to_dict() for s in self.steps],
            "assumptions": list(self.assumptions),
            "uncertainties": list(self.uncertainties),
            "questions": list(self.questions),
            "verification_strategy": self.verification_strategy,
        }

    @property
    def has_blocking_questions(self) -> bool:
        return bool(self.questions)

    @property
    def files_to_change(self) -> tuple[str, ...]:
        """Project-relative paths some step actually proposes to create,
        edit, or delete -- derived from `PlanStep.proposed_action_type` and
        `target_paths`, never from a separate AI-authored summary field.
        Order-preserving, de-duplicated across steps.
        """
        seen: dict[str, None] = {}
        for step in self.steps:
            if step.proposed_action_type in _MUTATION_ACTION_TYPES:
                for path in step.target_paths:
                    seen.setdefault(path, None)
        return tuple(seen)

    @property
    def files_to_inspect(self) -> tuple[str, ...]:
        """Every project-relative path referenced by any step (read or
        changed), de-duplicated in first-seen order. A superset of
        `files_to_change` -- a file being changed was necessarily
        referenced too.
        """
        seen: dict[str, None] = {}
        for step in self.steps:
            for path in step.target_paths:
                seen.setdefault(path, None)
        return tuple(seen)


def _require_dict(data: object) -> dict[str, object]:
    if not isinstance(data, dict):
        raise InvalidPlanResponseError(
            f"Expected a JSON object for the task plan, got {type(data).__name__}."
        )
    return data


def _reject_unexpected_keys(data: dict[str, object], allowed: frozenset[str], *, context: str) -> None:
    """Fail closed on any key of `data` outside `allowed`.

    `ProjectPlan`/`PlanStep` are strict, closed schemas: a provider's JSON
    response may contain ONLY the fields Orch explicitly recognizes.
    Unrecognized fields are never silently dropped as harmless extra data
    -- that would let provider schema drift, a hallucinated field, or (most
    importantly) an AI-supplied permission/approval claim such as
    `"permission": "automatic"` or `"approved": true` pass through
    unnoticed. Orch alone decides permission classification (see
    `orch.plan_permissions`); nothing in the AI's structured response is
    ever allowed to look like it decided that instead.
    """
    unexpected = sorted(set(data.keys()) - allowed)
    if unexpected:
        raise InvalidPlanResponseError(
            f"Unexpected field(s) in {context}: {', '.join(unexpected)}. Only the following are "
            f"recognized: {', '.join(sorted(allowed))}. Orch rejects unrecognized fields instead of "
            "silently ignoring them -- an unrecognized field is never accepted as a permission or "
            "approval claim."
        )


def _validate_string(data: dict[str, object], spec: PlanFieldSpec) -> str:
    if spec.name not in data:
        if spec.required:
            raise InvalidPlanResponseError(f"Missing required field '{spec.name}'.")
        return ""
    value = data[spec.name]
    if not isinstance(value, str):
        raise InvalidPlanResponseError(f"Field '{spec.name}' must be a string, got {type(value).__name__}.")
    if spec.required and not value.strip():
        raise InvalidPlanResponseError(f"Field '{spec.name}' must not be empty.")
    return value


def _validate_string_list(data: dict[str, object], spec: PlanFieldSpec) -> tuple[str, ...]:
    if spec.name not in data:
        if spec.required:
            raise InvalidPlanResponseError(f"Missing required field '{spec.name}'.")
        return ()
    value = data[spec.name]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InvalidPlanResponseError(f"Field '{spec.name}' must be a list of strings.")
    return tuple(value)


def _parse_plan_step(data: object, *, index: int) -> PlanStep:
    if not isinstance(data, dict):
        raise InvalidPlanResponseError(f"Step at index {index} must be a JSON object.")

    _reject_unexpected_keys(data, _ALLOWED_STEP_KEYS, context=f"step at index {index}")

    step_id = data.get("step_id")
    if not isinstance(step_id, str) or not step_id.strip():
        raise InvalidPlanResponseError(f"Step at index {index} is missing a non-empty 'step_id'.")

    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        raise InvalidPlanResponseError(f"Step '{step_id}' is missing a non-empty 'title'.")

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise InvalidPlanResponseError(f"Step '{step_id}' is missing a non-empty 'description'.")

    raw_action_type = data.get("proposed_action_type")
    if not isinstance(raw_action_type, str) or raw_action_type not in _KNOWN_ACTION_TYPE_VALUES:
        raise InvalidPlanResponseError(
            f"Step '{step_id}' has an unrecognized proposed_action_type {raw_action_type!r}. "
            f"Known action types: {', '.join(sorted(_KNOWN_ACTION_TYPE_VALUES))}."
        )
    action_type = ActionType(raw_action_type)

    target_paths_raw = data.get("target_paths", [])
    if not isinstance(target_paths_raw, list) or not all(isinstance(p, str) for p in target_paths_raw):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'target_paths' must be a list of strings.")

    proposed_command = data.get("proposed_command")
    if proposed_command is not None and not isinstance(proposed_command, str):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'proposed_command' must be a string or null.")
    if isinstance(proposed_command, str) and not proposed_command.strip():
        proposed_command = None

    rationale = data.get("rationale", "")
    if not isinstance(rationale, str):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'rationale' must be a string.")

    depends_on_raw = data.get("depends_on", [])
    if not isinstance(depends_on_raw, list) or not all(isinstance(d, str) for d in depends_on_raw):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'depends_on' must be a list of strings.")

    return PlanStep(
        step_id=step_id,
        title=title,
        description=description,
        proposed_action_type=action_type,
        target_paths=tuple(target_paths_raw),
        proposed_command=proposed_command,
        rationale=rationale,
        depends_on=tuple(depends_on_raw),
    )


def _parse_steps(data: dict[str, object]) -> tuple[PlanStep, ...]:
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise InvalidPlanResponseError("Field 'steps' must be a non-empty list of step objects.")

    steps = tuple(_parse_plan_step(item, index=i) for i, item in enumerate(raw_steps))

    seen_ids: set[str] = set()
    for step in steps:
        if step.step_id in seen_ids:
            raise InvalidPlanResponseError(f"Duplicate step_id '{step.step_id}'.")
        seen_ids.add(step.step_id)

    for step in steps:
        for dep in step.depends_on:
            if dep not in seen_ids:
                raise InvalidPlanResponseError(
                    f"Step '{step.step_id}' depends_on unknown step_id '{dep}'."
                )
            if dep == step.step_id:
                raise InvalidPlanResponseError(f"Step '{step.step_id}' cannot depend on itself.")

    return steps


def parse_project_plan(data: object, *, goal: str) -> ProjectPlan:
    """Strictly validate and convert a provider's raw plan-response JSON object.

    `goal` is always the direct, trusted human task goal Orch already had
    before calling the provider -- never anything read from `data`. Any
    "goal" key the AI's JSON happens to include is ignored: the human goal
    is authoritative and provider-independent of what the AI echoes back
    (see module docstring and `orch.providers.prompt.build_planning_prompt`'s
    trust-hierarchy documentation).

    Raises `InvalidPlanResponseError` if `data` is not a JSON object, is
    missing a required field, has a field of the wrong type, has a step
    with an unrecognized `proposed_action_type`, has a duplicate
    `step_id`, has a `depends_on` referencing an unknown/self step_id, OR
    -- unlike `orch.project_analysis.parse_project_analysis`, which still
    ignores unknown top-level keys -- `data` (or any step within it)
    contains a field outside the closed schema described by
    `_ALLOWED_TOP_LEVEL_KEYS`/`_ALLOWED_STEP_KEYS`. `ProjectPlan`/`PlanStep`
    are strict, provider-independent schemas meant to be safe inputs for a
    future execution engine, so an unrecognized field (schema drift, a
    hallucinated field, or an AI-supplied "permission"/"approved" claim) is
    treated as an invalid response rather than silently discarded -- see
    `_reject_unexpected_keys`.
    """
    obj = _require_dict(data)
    _reject_unexpected_keys(obj, _ALLOWED_TOP_LEVEL_KEYS, context="top-level plan")

    values: dict[str, object] = {}
    for spec in PLAN_FIELD_SPECS:
        if spec.kind == "string":
            values[spec.name] = _validate_string(obj, spec)
        else:
            values[spec.name] = _validate_string_list(obj, spec)

    steps = _parse_steps(obj)

    return ProjectPlan(
        schema_version=PLAN_SCHEMA_VERSION,
        goal=goal,
        steps=steps,
        **values,
    )

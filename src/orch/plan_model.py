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
`parse_project_plan_v1`/`parse_project_plan_v2`).

`goal` is never parsed from the AI's JSON: it is the direct, trusted human
task goal Orch already has before asking any provider for a plan, and is
injected by the parser's caller-supplied `goal` argument -- see each
parser's docstring for why this matters for the trust hierarchy.

STRICT SCHEMA: both `ProjectPlan` and `PlanStep` are closed schemas. A
provider's JSON response may contain ONLY the fields Orch explicitly
recognizes for that schema version -- any other field, including a
hallucinated `files_likely_affected`-style summary or an AI-supplied
`"permission"`/`"approved"` claim, fails validation rather than being
silently ignored. This is deliberate: `ProjectPlan`/`PlanStep` are meant
to be safe, unambiguous inputs for a future execution engine, and a
provider that starts returning fields Orch doesn't understand is schema
drift Orch should surface immediately (as a retried `INVALID_RESPONSE`,
see `orch.providers.claude`/`orch.providers.codex`), not data to quietly
absorb.

===========================================================================
SCHEMA VERSIONING (read before adding a v3)
===========================================================================

`ProjectPlan.schema_version` distinguishes two closed, INDEPENDENT wire
schemas for how a step's command-execution intent is represented:

  PLAN_SCHEMA_VERSION_V1 (legacy, READ-ONLY / historical):
      PlanStep.proposed_command: str | None
      A raw, human-readable free-text command proposal with no defined
      tokenization boundary -- see `orch.command_spec`'s "SCHEMA-VERSION
      DECISION". `parse_project_plan_v1` is kept permanently, unchanged
      from before this milestone, ONLY so a previously-saved v1 plan can
      still be loaded and displayed (see `orch.plan_loader`). Nothing in
      Orch ever calls `parse_project_plan_v1` for a FRESH provider
      response anymore -- see `parse_project_plan` below. A v1 plan
      containing any command-bearing step remains permanently
      execution-ineligible (see `orch.execution_preflight`); re-planning
      is required to get a structured `CommandSpec`, never a silent
      upgrade of the old string.

  PLAN_SCHEMA_VERSION_V2 (current):
      PlanStep.command_spec: orch.command_spec.CommandSpec | None
      A structured, shell-free argument vector, required exactly when
      `proposed_action_type` is one of `COMMAND_BEARING_ACTION_TYPES`
      (see below) and forbidden otherwise. `proposed_command` is REJECTED
      as an unrecognized field in a v2 response -- it would be redundant
      with `command_spec` and reintroducing it would recreate the exact
      raw-string ambiguity v2 exists to remove. `parse_project_plan_v2`
      is what every current provider adapter and `orch plan` call uses
      (via the `parse_project_plan` alias below).

Both versions produce the SAME `ProjectPlan`/`PlanStep` dataclasses (not
separate per-version classes): the two step schemas differ in exactly one
field (`proposed_command` vs. `command_spec`), and every other consumer
of `PlanStep` (permission classification, the CLI preview, `ChangeSet`
validation, run creation) already only cares about
`proposed_action_type`/`target_paths`, which are identical across both
versions. A `PlanStep` produced by `parse_project_plan_v1` always has
`command_spec=None`; one produced by `parse_project_plan_v2` always has
`proposed_command=None`. Keeping one shared type -- rather than
`PlanStepV1`/`PlanStepV2` with a shared interface -- avoids forcing every
downstream consumer to branch on version for no behavioral reason. A
future `parse_project_plan_v3` is expected to follow exactly this
pattern: a new parser function, a new `PLAN_SCHEMA_VERSION_V3` constant,
and (only if v3 genuinely adds a new field) a new optional dataclass
field -- never a silent reinterpretation of an older version's data.

`parse_project_plan` (no version suffix) is the single name provider
adapters and `orch plan` import -- it always means "parse a FRESH
response under the CURRENT schema version" and is simply
`parse_project_plan_v2` today. When a v3 ships, only this alias moves;
`parse_project_plan_v1`/`_v2` keep meaning exactly what they mean today,
forever, so `orch.plan_loader` can keep loading old plans without
guessing.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.command_spec import CommandSpec
from orch.errors import InvalidCommandSpecError, InvalidPlanResponseError
from orch.permissions import ActionType
from orch.question_classification import PlanQuestion, QuestionClassification

PLAN_SCHEMA_VERSION_V1 = 1
PLAN_SCHEMA_VERSION_V2 = 2
# PLAN_SCHEMA_VERSION_V3 (current): identical step schema to v2 (steps still
# use `command_spec`, never `proposed_command` -- see `_STEP_COMMAND_KEY_TO_DROP`
# below), but the top-level `questions` field is replaced by
# `structured_questions`: a list of classified `orch.question_classification.PlanQuestion`
# objects instead of raw strings. `ProjectPlan.questions` stays `tuple[str, ...]`
# and is simply always empty for a v3 plan -- `structured_questions` is where
# a v3 plan's questions live; the two are mutually exclusive by version,
# exactly like `PlanStep.proposed_command`/`command_spec` are. See
# `has_blocking_questions` for the version-aware blocking rule.
PLAN_SCHEMA_VERSION_V3 = 3

# The schema version every FRESH provider response / new `orch plan` call
# produces. Bump this (and add a new parse_project_plan_vN) when a v4
# ships; never repoint it at an older version.
CURRENT_PLAN_SCHEMA_VERSION = PLAN_SCHEMA_VERSION_V3

# Retained only for any external code still importing the old unversioned
# name; equal to CURRENT_PLAN_SCHEMA_VERSION, never a separate value.
PLAN_SCHEMA_VERSION = CURRENT_PLAN_SCHEMA_VERSION

# Which of PlanStep's two command fields `ProjectPlan.to_dict()` must strip
# for each schema version -- see that method's docstring. A future v3
# adds a third entry here (and to `_NESTED_PLAN_PARSERS` in
# `orch.plan_loader`); it never repurposes an existing one.
_STEP_COMMAND_KEY_TO_DROP: dict[int, str] = {
    PLAN_SCHEMA_VERSION_V1: "command_spec",
    PLAN_SCHEMA_VERSION_V2: "proposed_command",
    PLAN_SCHEMA_VERSION_V3: "proposed_command",
}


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
# might. Shared identically by both schema versions.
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

# Every top-level key a parser accepts in a provider's raw JSON response.
# "steps" has its own nested schema; "goal" is the one deliberate
# exception -- the AI is told never to include it (see
# `build_planning_prompt`), and if it does anyway the key is tolerated but
# its value is never read (both parsers always use the trusted `goal`
# argument instead). Any OTHER key Orch does not recognize -- including a
# hallucinated "files_likely_affected", or an AI-supplied
# "permission"/"approved"/"execute_now" claim -- is schema drift and must
# fail closed rather than be silently discarded; see `_reject_unexpected_keys`.
_ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = (
    frozenset(spec.name for spec in PLAN_FIELD_SPECS) | {"steps", "goal"}
)

# The v3 top-level key set: identical to `_ALLOWED_TOP_LEVEL_KEYS` except
# "questions" (raw strings) is replaced by "structured_questions" (classified
# `PlanQuestion` objects) -- see this module's docstring "SCHEMA VERSIONING".
# A v3 response containing "questions" is unrecognized-field schema drift,
# exactly like a v2 response containing "proposed_command".
_ALLOWED_TOP_LEVEL_KEYS_V3: frozenset[str] = (
    frozenset(spec.name for spec in PLAN_FIELD_SPECS if spec.name != "questions")
    | {"steps", "goal", "structured_questions"}
)

_KNOWN_ACTION_TYPE_VALUES: frozenset[str] = frozenset(a.value for a in ActionType)

# Every key `_parse_plan_step_v1` accepts in a single v1 step object --
# exactly the v1 wire shape, unchanged since before this milestone.
_ALLOWED_STEP_KEYS_V1: frozenset[str] = frozenset(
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

# Every key `_parse_plan_step_v2` accepts in a single v2 step object.
# "proposed_command" is deliberately absent -- see module docstring
# "SCHEMA VERSIONING": v2 represents a command exclusively via the
# structured "command_spec", so an AI response that still includes
# "proposed_command" is unrecognized-field schema drift, not a harmless
# legacy echo.
_ALLOWED_STEP_KEYS_V2: frozenset[str] = frozenset(
    {
        "step_id",
        "title",
        "description",
        "proposed_action_type",
        "target_paths",
        "command_spec",
        "rationale",
        "depends_on",
    }
)

# Action types whose action genuinely requires running a command, one
# single, provider-independent source of truth for "is this ActionType
# command-bearing under ProjectPlan v2" -- consulted by `_parse_plan_step_v2`
# (structural validation), `orch.providers.prompt` (prompt schema
# description), and nowhere else; see this module's docstring "SCHEMA
# VERSIONING". Deliberately narrow: `git_push`/`git_commit`/`deploy`/
# `cloud_infrastructure_change`/`financial_transaction`/`live_trade`/etc.
# are NOT included here even though a shell command could theoretically
# perform them -- see `orch.command_spec`'s module docstring and this
# milestone's design notes ("do not pretend everything is a shell
# command"); those action types keep their normal permission
# classification but have no structured execution contract yet, reserved
# for their own future structured action payloads rather than being
# force-fit into `CommandSpec`.
COMMAND_BEARING_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.RUN_TESTS,
        ActionType.RUN_BUILD,
        ActionType.RUN_LINTER,
        ActionType.RUN_COMMAND,
        ActionType.INSTALL_DEPENDENCY,
        ActionType.RUN_PROJECT_COMMAND,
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

# `create_directory` is deliberately NOT in `_MUTATION_ACTION_TYPES`: it
# has no file content and is derived separately via
# `ProjectPlan.directories_to_create` -- see that property. Not
# command-bearing either (see `COMMAND_BEARING_ACTION_TYPES` above): a v2
# `create_directory` step carries no `command_spec`, only `target_paths`,
# exactly like `read_file`.
_DIRECTORY_ACTION_TYPES: frozenset[ActionType] = frozenset({ActionType.CREATE_DIRECTORY})


@dataclass(frozen=True)
class PlanStep:
    """A single proposed step of a `ProjectPlan`.

    `proposed_action_type` is always a validated `orch.permissions.ActionType`
    member (never a raw/unknown string -- see the parsers below).

    Exactly one of `proposed_command`/`command_spec` is ever populated,
    determined entirely by which schema version parsed this step (see
    this module's docstring "SCHEMA VERSIONING") -- never both, never
    inferred from one to fill the other:
      - `proposed_command` (v1 only): a PROPOSAL-ONLY free-text string.
        Always `None` for a v2-parsed step.
      - `command_spec` (v2 only): a PROPOSAL-ONLY, structurally-validated
        `orch.command_spec.CommandSpec`. Always `None` for a v1-parsed
        step, and always `None` for a v2 step whose `proposed_action_type`
        is not in `COMMAND_BEARING_ACTION_TYPES`.
    Nothing in this module, or any current Orch code, executes either one.
    """

    step_id: str
    title: str
    description: str
    proposed_action_type: ActionType
    target_paths: tuple[str, ...] = ()
    proposed_command: str | None = None
    command_spec: CommandSpec | None = None
    rationale: str = ""
    depends_on: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Convert to a plain dict, always including BOTH `proposed_command`
        and `command_spec` (whichever is inapplicable simply serializes as
        `null`) -- a complete, self-describing representation of this step
        in isolation, matching every other dataclass's `to_dict()`
        convention in this codebase (a field is always present; `None`
        means `null`, never a missing key).

        `ProjectPlan.to_dict()` -- the form actually written to
        `.orch/state/plans/` and re-parsed on load -- strips whichever key
        does not belong to its own `schema_version` before serializing,
        so the two schema-version wire shapes never mix; see that
        method's docstring.
        """
        return {
            "step_id": self.step_id,
            "title": self.title,
            "description": self.description,
            "proposed_action_type": self.proposed_action_type.value,
            "target_paths": list(self.target_paths),
            "proposed_command": self.proposed_command,
            "command_spec": self.command_spec.to_dict() if self.command_spec is not None else None,
            "rationale": self.rationale,
            "depends_on": list(self.depends_on),
        }


@dataclass(frozen=True)
class ProjectPlan:
    """A provider-independent, strictly-validated proposed task plan.

    Every command anywhere in this plan (see `PlanStep.proposed_command`/
    `PlanStep.command_spec`) is a PROPOSAL ONLY. Nothing in this module, or
    any current Orch code, executes it, edits a file, or runs a test
    because a `ProjectPlan` was produced. Permission classification
    (automatic/ask/deny) is a completely separate, deterministic step --
    see `orch.plan_permissions`.
    """

    schema_version: int
    goal: str
    summary: str
    steps: tuple[PlanStep, ...]
    assumptions: tuple[str, ...] = ()
    uncertainties: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()
    verification_strategy: str = ""
    # v3+ only (see this module's docstring "SCHEMA VERSIONING") -- always
    # empty for a v1/v2 plan, which carries its questions in `questions`
    # instead. A v3 plan carries its questions HERE instead, leaving
    # `questions` always empty -- the two are mutually exclusive by
    # version, never both populated.
    structured_questions: tuple[PlanQuestion, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Convert to the exact JSON shape `orch.plan_loader` re-parses.

        Each step's dict is stripped down to the ONE command field that
        actually belongs to `self.schema_version` -- v1 keeps
        `proposed_command` and drops `command_spec` entirely; v2/v3 keep
        `command_spec` and drop `proposed_command` entirely. This is
        deliberate, not cosmetic: `orch.plan_loader` re-parses a saved
        plan's nested `"plan"` object through the SAME strict,
        closed-schema parser (`parse_project_plan_v1`/`_v2`/`_v3`) used for
        a fresh provider response (see `orch.plan_model`'s "SCHEMA
        VERSIONING"), and that parser's v2/v3 form rejects `proposed_command`
        as an unrecognized field on principle (a provider must never send
        it). Emitting both keys unconditionally (as `PlanStep.to_dict()`
        does in isolation) would make a saved v2/v3 plan fail to re-load
        through its own strict schema, and would silently drift v1's
        on-disk shape away from every plan saved before this milestone.

        Likewise, the top-level question field is version-exclusive: v1/v2
        emit `"questions"` (raw strings, `structured_questions` omitted
        entirely); v3 emits `"structured_questions"` (classified objects,
        `"questions"` omitted entirely) -- never both, mirroring the
        per-step command-field exclusivity above.
        """
        version_key_to_drop = _STEP_COMMAND_KEY_TO_DROP.get(self.schema_version)
        if version_key_to_drop is None:
            raise ValueError(
                f"ProjectPlan.to_dict() does not know how to serialize schema_version {self.schema_version!r}."
            )

        def _step_dict(step: PlanStep) -> dict[str, object]:
            data = step.to_dict()
            del data[version_key_to_drop]
            return data

        data: dict[str, object] = {
            "schema_version": self.schema_version,
            "goal": self.goal,
            "summary": self.summary,
            "steps": [_step_dict(s) for s in self.steps],
            "assumptions": list(self.assumptions),
            "uncertainties": list(self.uncertainties),
            "verification_strategy": self.verification_strategy,
        }
        if self.schema_version >= PLAN_SCHEMA_VERSION_V3:
            data["structured_questions"] = [q.to_dict() for q in self.structured_questions]
        else:
            data["questions"] = list(self.questions)
        return data

    @property
    def has_blocking_questions(self) -> bool:
        """True when this plan has at least one question that must pause
        for a human before it can proceed confidently.

        v1/v2 (legacy): ANY non-empty `questions` blocks -- unchanged,
        fail-closed behavior from before question classification existed.

        v3+: only a question classified `HUMAN_DECISION_REQUIRED` blocks --
        `ROUTINE_IMPLEMENTATION`/`CAPABILITY_LIMITATION` questions never do
        (see `orch.question_classification`).
        """
        if self.schema_version >= PLAN_SCHEMA_VERSION_V3:
            return any(
                q.classification == QuestionClassification.HUMAN_DECISION_REQUIRED
                for q in self.structured_questions
            )
        return bool(self.questions)

    @property
    def blocking_question_texts(self) -> tuple[str, ...]:
        """The exact question text(s) that make `has_blocking_questions` True
        -- version-aware, see that property. Used to pause the human with
        the worker's OWN words, never a paraphrase.
        """
        if self.schema_version >= PLAN_SCHEMA_VERSION_V3:
            return tuple(
                q.text
                for q in self.structured_questions
                if q.classification == QuestionClassification.HUMAN_DECISION_REQUIRED
            )
        return self.questions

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
    def directories_to_create(self) -> tuple[str, ...]:
        """Project-relative paths some step proposes to create as a
        directory -- derived from `PlanStep.proposed_action_type`/
        `target_paths`, mirroring `files_to_change`'s derivation exactly.
        """
        seen: dict[str, None] = {}
        for step in self.steps:
            if step.proposed_action_type in _DIRECTORY_ACTION_TYPES:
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
    response may contain ONLY the fields Orch explicitly recognizes for
    the schema version being parsed. Unrecognized fields are never
    silently dropped as harmless extra data -- that would let provider
    schema drift, a hallucinated field, or (most importantly) an
    AI-supplied permission/approval claim such as `"permission":
    "automatic"` or `"approved": true` pass through unnoticed. Orch alone
    decides permission classification (see `orch.plan_permissions`);
    nothing in the AI's structured response is ever allowed to look like
    it decided that instead.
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


_MAX_STRUCTURED_QUESTIONS = 20


def _validate_structured_questions(data: dict[str, object]) -> tuple[PlanQuestion, ...]:
    """Parse the v3 top-level `"structured_questions"` field -- a bounded
    list of classified `PlanQuestion` objects. Absent entirely means no
    questions (same "not required" convention as v1/v2's `"questions"`).
    """
    if "structured_questions" not in data:
        return ()
    value = data["structured_questions"]
    if not isinstance(value, list):
        raise InvalidPlanResponseError("Field 'structured_questions' must be a list.")
    if len(value) > _MAX_STRUCTURED_QUESTIONS:
        raise InvalidPlanResponseError(
            f"Field 'structured_questions' has {len(value)} entries, exceeding the maximum of "
            f"{_MAX_STRUCTURED_QUESTIONS}."
        )
    questions = tuple(PlanQuestion.from_dict(item, index=i) for i, item in enumerate(value))
    seen_ids: set[str] = set()
    for question in questions:
        if question.question_id in seen_ids:
            raise InvalidPlanResponseError(f"Duplicate question_id '{question.question_id}'.")
        seen_ids.add(question.question_id)
    return questions


def _parse_common_step_fields(
    data: dict[str, object], *, index: int
) -> tuple[str, str, str, ActionType, tuple[str, ...], str, tuple[str, ...]]:
    """Parse the fields common to both step schema versions.

    Returns `(step_id, title, description, action_type, target_paths,
    rationale, depends_on)`. Shared so v1/v2 step parsing can never drift
    apart on these fields' validation rules.
    """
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

    rationale = data.get("rationale", "")
    if not isinstance(rationale, str):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'rationale' must be a string.")

    depends_on_raw = data.get("depends_on", [])
    if not isinstance(depends_on_raw, list) or not all(isinstance(d, str) for d in depends_on_raw):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'depends_on' must be a list of strings.")

    return (
        step_id,
        title,
        description,
        action_type,
        tuple(target_paths_raw),
        rationale,
        tuple(depends_on_raw),
    )


def _parse_plan_step_v1(data: object, *, index: int) -> PlanStep:
    if not isinstance(data, dict):
        raise InvalidPlanResponseError(f"Step at index {index} must be a JSON object.")

    _reject_unexpected_keys(data, _ALLOWED_STEP_KEYS_V1, context=f"step at index {index}")

    step_id, title, description, action_type, target_paths, rationale, depends_on = (
        _parse_common_step_fields(data, index=index)
    )

    proposed_command = data.get("proposed_command")
    if proposed_command is not None and not isinstance(proposed_command, str):
        raise InvalidPlanResponseError(f"Step '{step_id}' field 'proposed_command' must be a string or null.")
    if isinstance(proposed_command, str) and not proposed_command.strip():
        proposed_command = None

    return PlanStep(
        step_id=step_id,
        title=title,
        description=description,
        proposed_action_type=action_type,
        target_paths=target_paths,
        proposed_command=proposed_command,
        command_spec=None,
        rationale=rationale,
        depends_on=depends_on,
    )


def _parse_plan_step_v2(data: object, *, index: int) -> PlanStep:
    if not isinstance(data, dict):
        raise InvalidPlanResponseError(f"Step at index {index} must be a JSON object.")

    _reject_unexpected_keys(data, _ALLOWED_STEP_KEYS_V2, context=f"step at index {index}")

    step_id, title, description, action_type, target_paths, rationale, depends_on = (
        _parse_common_step_fields(data, index=index)
    )

    raw_command_spec = data.get("command_spec")
    command_bearing = action_type in COMMAND_BEARING_ACTION_TYPES

    if raw_command_spec is None:
        if command_bearing:
            raise InvalidPlanResponseError(
                f"Step '{step_id}' has action type '{action_type.value}', which requires a "
                "'command_spec', but none was given. A command-bearing v2 step must supply a "
                "structured CommandSpec -- never leave it null and never fall back to a raw command "
                "string."
            )
        command_spec = None
    else:
        if not command_bearing:
            raise InvalidPlanResponseError(
                f"Step '{step_id}' has action type '{action_type.value}', which does not accept a "
                "'command_spec' (only "
                f"{', '.join(sorted(a.value for a in COMMAND_BEARING_ACTION_TYPES))} do). Attaching a "
                "command to an incompatible action type is not permitted."
            )
        try:
            command_spec = CommandSpec.from_dict(raw_command_spec)
        except InvalidCommandSpecError as exc:
            raise InvalidPlanResponseError(f"Step '{step_id}' has an invalid 'command_spec': {exc}") from exc

    return PlanStep(
        step_id=step_id,
        title=title,
        description=description,
        proposed_action_type=action_type,
        target_paths=target_paths,
        proposed_command=None,
        command_spec=command_spec,
        rationale=rationale,
        depends_on=depends_on,
    )


def _parse_steps(raw_steps: object, step_parser) -> tuple[PlanStep, ...]:
    if not isinstance(raw_steps, list) or not raw_steps:
        raise InvalidPlanResponseError("Field 'steps' must be a non-empty list of step objects.")

    steps = tuple(step_parser(item, index=i) for i, item in enumerate(raw_steps))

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


def _parse_project_plan(
    data: object, *, goal: str, schema_version: int, step_parser, allowed_top_level_keys: frozenset[str] = _ALLOWED_TOP_LEVEL_KEYS
) -> ProjectPlan:
    """Shared top-level parsing logic for v1/v2 (`questions` as raw strings).

    `goal` is always the direct, trusted human task goal Orch already had
    before calling the provider -- never anything read from `data`. Any
    "goal" key the AI's JSON happens to include is ignored: the human goal
    is authoritative and provider-independent of what the AI echoes back
    (see module docstring and `orch.providers.prompt.build_planning_prompt`'s
    trust-hierarchy documentation).
    """
    obj = _require_dict(data)
    _reject_unexpected_keys(obj, allowed_top_level_keys, context="top-level plan")

    values: dict[str, object] = {}
    for spec in PLAN_FIELD_SPECS:
        if spec.kind == "string":
            values[spec.name] = _validate_string(obj, spec)
        else:
            values[spec.name] = _validate_string_list(obj, spec)

    steps = _parse_steps(obj.get("steps"), step_parser)

    return ProjectPlan(
        schema_version=schema_version,
        goal=goal,
        steps=steps,
        **values,
    )


def parse_project_plan_v3(data: object, *, goal: str) -> ProjectPlan:
    """Strictly validate and convert a CURRENT (schema v3) plan response.

    Identical to `parse_project_plan_v2` except the top-level `questions`
    (raw strings) is replaced by `structured_questions` (classified
    `orch.question_classification.PlanQuestion` objects) -- see this
    module's docstring "SCHEMA VERSIONING". Steps use exactly the same v2
    step schema (`_parse_plan_step_v2`) -- only the top-level question
    representation differs.

    Raises `InvalidPlanResponseError` for everything `parse_project_plan_v2`
    does, PLUS: a `questions` field anywhere (v3 has no such top-level
    field -- see `_ALLOWED_TOP_LEVEL_KEYS_V3`), more than
    `_MAX_STRUCTURED_QUESTIONS` questions, a question missing/duplicating a
    `question_id`, or a question with an unrecognized `classification`.
    """
    obj = _require_dict(data)
    _reject_unexpected_keys(obj, _ALLOWED_TOP_LEVEL_KEYS_V3, context="top-level plan")

    values: dict[str, object] = {}
    for spec in PLAN_FIELD_SPECS:
        if spec.name == "questions":
            continue
        if spec.kind == "string":
            values[spec.name] = _validate_string(obj, spec)
        else:
            values[spec.name] = _validate_string_list(obj, spec)

    steps = _parse_steps(obj.get("steps"), _parse_plan_step_v2)
    structured_questions = _validate_structured_questions(obj)

    return ProjectPlan(
        schema_version=PLAN_SCHEMA_VERSION_V3,
        goal=goal,
        steps=steps,
        structured_questions=structured_questions,
        **values,
    )


def parse_project_plan_v1(data: object, *, goal: str) -> ProjectPlan:
    """Strictly validate and convert a HISTORICAL (schema v1) plan response.

    Kept permanently, unchanged, so a plan saved before this milestone can
    still be loaded and displayed by `orch.plan_loader` -- see this
    module's docstring "SCHEMA VERSIONING". Never called for a fresh
    provider response; see `parse_project_plan`/`parse_project_plan_v2`.

    Raises `InvalidPlanResponseError` if `data` is not a JSON object, is
    missing a required field, has a field of the wrong type, has a step
    with an unrecognized `proposed_action_type`, has a duplicate
    `step_id`, has a `depends_on` referencing an unknown/self step_id, or
    `data` (or any step within it) contains a field outside the closed v1
    schema (`_ALLOWED_TOP_LEVEL_KEYS`/`_ALLOWED_STEP_KEYS_V1`).
    """
    return _parse_project_plan(
        data, goal=goal, schema_version=PLAN_SCHEMA_VERSION_V1, step_parser=_parse_plan_step_v1
    )


def parse_project_plan_v2(data: object, *, goal: str) -> ProjectPlan:
    """Strictly validate and convert a CURRENT (schema v2) plan response.

    This is what every current provider adapter uses (via the
    `parse_project_plan` alias) for a FRESH planning response -- see this
    module's docstring "SCHEMA VERSIONING".

    Raises `InvalidPlanResponseError` for everything `parse_project_plan_v1`
    does, PLUS: a `proposed_command` field anywhere (v2 has no such
    field -- see `_ALLOWED_STEP_KEYS_V2`), a command-bearing step
    (`proposed_action_type` in `COMMAND_BEARING_ACTION_TYPES`) missing
    `command_spec`, a non-command-bearing step supplying one anyway, or a
    `command_spec` that fails `orch.command_spec.CommandSpec.from_dict`'s
    own strict validation.
    """
    return _parse_project_plan(
        data, goal=goal, schema_version=PLAN_SCHEMA_VERSION_V2, step_parser=_parse_plan_step_v2
    )


# The single name provider adapters (`orch.providers.claude`/`orch.providers.codex`)
# and any other caller building a plan from a FRESH provider response
# import -- always the CURRENT schema version's parser. See module
# docstring "SCHEMA VERSIONING".
parse_project_plan = parse_project_plan_v3

"""Deterministic, Orch-owned permission classification for a `ProjectPlan`.

CRITICAL: an AI provider proposes *what* a step does (`PlanStep.proposed_action_type`
and `target_paths`); it never decides whether that step may run
automatically. This module is the ONLY place that turns a `PlanStep` into
an automatic/ask/deny outcome, and it does so by reusing
`orch.permissions.PermissionEngine` completely unchanged from project
initialization -- no policy is duplicated or re-implemented here, and
nothing an AI writes into a plan (including free-text `rationale`) is ever
read as a permission grant.

Project-specific rules (`.orch/rules.md` / `ProjectProfile.project_rules`)
are deliberately NOT consulted here. They may only ever *restrict* Orch
further, and Orch's global policy always wins -- rather than build a
generic "rules can override classification" mechanism, or a natural-
language rule-matching engine (both explicitly out of scope for this
milestone), project rules currently influence planning only by shaping
what the AI proposes (see `orch.providers.prompt.build_planning_prompt`'s
PROJECT RULES block); they have no code path here that could weaken -- or
even change -- a classification decision.

HONESTY REQUIREMENT (read before changing `render_plan_preview`): because
project rules are free-form natural language, Orch CANNOT yet deterministically
verify that a step's `target_paths` actually complies with them (e.g. a
rule "Never modify files under migrations/." is never matched against a
step's `target_paths` here). A step that would violate such a rule can
still be classified AUTOMATIC by `PermissionEngine` alone, because that
engine has no concept of project rules at all -- it only knows the global
policy. `render_plan_preview` must therefore always surface any project
rules in effect as an explicit, separate caveat whenever they exist,
rather than let an "Automatic" label be mistaken for "fully authorized,
including this project's own rules." This is intentionally NOT solved by
matching rule text against paths (that would be exactly the
natural-language rule-execution engine this milestone must not build);
it is solved by never letting the structured/rendered output imply a
guarantee Orch cannot yet back up.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from orch.command_spec import CommandSpec
from orch.errors import PlanStateCorruptionError
from orch.permissions import ActionContext, ActionType, PermissionEngine, PermissionOutcome
from orch.plan_model import PlanStep, ProjectPlan
from orch.project_command import validate_project_command_spec, validate_test_command_spec
from orch.runtime_env import reference_python_executable

_OUTCOME_SEVERITY: dict[PermissionOutcome, int] = {
    PermissionOutcome.AUTOMATIC: 0,
    PermissionOutcome.HUMAN_APPROVAL_REQUIRED: 1,
    PermissionOutcome.DENIED: 2,
}

_OUTCOME_VALUES: frozenset[str] = frozenset(o.value for o in PermissionOutcome)
_KNOWN_ACTION_TYPE_VALUES: frozenset[str] = frozenset(a.value for a in ActionType)


@dataclass(frozen=True)
class TargetPermission:
    """Orch's classification of a single `target_paths` entry of a `PlanStep`.

    Every entry in `PlanStep.target_paths` gets exactly one of these --
    classification never evaluates only the first target and drops the
    rest. See `classify_plan_step`.
    """

    target_path: str
    outcome: PermissionOutcome
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "target_path": self.target_path,
            "outcome": self.outcome.value,
            "reason": self.reason,
        }

    @staticmethod
    def from_dict(data: object) -> "TargetPermission":
        """Strictly parse a saved `TargetPermission` (see `orch.plan_loader`).

        Raises `PlanStateCorruptionError` -- never guesses a missing field
        and never silently accepts an unrecognized key or outcome value,
        exactly like `orch.plan_model.parse_project_plan`'s closed schema.
        """
        if not isinstance(data, dict):
            raise PlanStateCorruptionError(f"Malformed target permission entry: {data!r}")
        allowed = {"target_path", "outcome", "reason"}
        unexpected = sorted(set(data.keys()) - allowed)
        if unexpected:
            raise PlanStateCorruptionError(f"Unexpected field(s) in target permission: {', '.join(unexpected)}.")
        target_path = data.get("target_path")
        if not isinstance(target_path, str) or not target_path:
            raise PlanStateCorruptionError("Target permission is missing a non-empty 'target_path'.")
        raw_outcome = data.get("outcome")
        if not isinstance(raw_outcome, str) or raw_outcome not in _OUTCOME_VALUES:
            raise PlanStateCorruptionError(f"Target permission has an unrecognized outcome {raw_outcome!r}.")
        reason = data.get("reason")
        if not isinstance(reason, str):
            raise PlanStateCorruptionError("Target permission's 'reason' must be a string.")
        return TargetPermission(target_path=target_path, outcome=PermissionOutcome(raw_outcome), reason=reason)


@dataclass(frozen=True)
class PlanStepPermission:
    """Orch's own, deterministic classification of a single `PlanStep`.

    `target_permissions` holds one `TargetPermission` per entry of
    `step.target_paths`, in the same order -- no target is ever silently
    dropped, and each keeps its own outcome/reason. For a pathless step
    (empty `target_paths`, e.g. `git_push`), `target_permissions` is empty
    and the step's classification comes from the action type alone.

    `outcome`/`reason`/`target_path` are the step's EFFECTIVE, most-
    restrictive classification (DENIED > HUMAN_APPROVAL_REQUIRED >
    AUTOMATIC across every target) -- convenient for callers that only
    care whether a step as a whole may run automatically. `target_path`
    is whichever target produced that effective outcome (the exact
    outside-project path that triggered escalation, for example), or
    `None` for a pathless step. An automatic target can never downgrade
    another target's stricter outcome: the effective outcome is always
    the single strictest one among `target_permissions`.
    """

    step_id: str
    action_type: str
    outcome: PermissionOutcome
    reason: str
    target_path: str | None = None
    target_permissions: tuple[TargetPermission, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "action_type": self.action_type,
            "outcome": self.outcome.value,
            "reason": self.reason,
            "target_path": self.target_path,
            "target_permissions": [tp.to_dict() for tp in self.target_permissions],
        }

    @staticmethod
    def from_dict(data: object) -> "PlanStepPermission":
        """Strictly parse a saved `PlanStepPermission` (see `orch.plan_loader`).

        Raises `PlanStateCorruptionError` for anything missing, mistyped,
        or outside the closed schema -- a saved permission record is
        historical Orch-owned data, never re-derived from this parse, but
        it must still never be silently accepted if corrupt (a corrupt
        historical record could otherwise mask real permission drift; see
        `orch.execution_preflight`).
        """
        if not isinstance(data, dict):
            raise PlanStateCorruptionError(f"Malformed plan step permission entry: {data!r}")
        allowed = {"step_id", "action_type", "outcome", "reason", "target_path", "target_permissions"}
        unexpected = sorted(set(data.keys()) - allowed)
        if unexpected:
            raise PlanStateCorruptionError(
                f"Unexpected field(s) in plan step permission: {', '.join(unexpected)}."
            )
        step_id = data.get("step_id")
        if not isinstance(step_id, str) or not step_id:
            raise PlanStateCorruptionError("Plan step permission is missing a non-empty 'step_id'.")
        action_type = data.get("action_type")
        if not isinstance(action_type, str) or action_type not in _KNOWN_ACTION_TYPE_VALUES:
            raise PlanStateCorruptionError(
                f"Plan step permission '{step_id}' has an unrecognized action_type {action_type!r}. "
                "A historical permission record's action_type must still be one of "
                "orch.permissions.ActionType's known values -- this field remains non-authoritative "
                "for execution (see orch.execution_preflight, which always recomputes fresh), but "
                "strict saved-state parsing must not accept a fabricated value here either."
            )
        raw_outcome = data.get("outcome")
        if not isinstance(raw_outcome, str) or raw_outcome not in _OUTCOME_VALUES:
            raise PlanStateCorruptionError(
                f"Plan step permission '{step_id}' has an unrecognized outcome {raw_outcome!r}."
            )
        reason = data.get("reason")
        if not isinstance(reason, str):
            raise PlanStateCorruptionError(f"Plan step permission '{step_id}' field 'reason' must be a string.")
        target_path = data.get("target_path")
        if target_path is not None and not isinstance(target_path, str):
            raise PlanStateCorruptionError(
                f"Plan step permission '{step_id}' field 'target_path' must be a string or null."
            )
        raw_targets = data.get("target_permissions", [])
        if not isinstance(raw_targets, list):
            raise PlanStateCorruptionError(
                f"Plan step permission '{step_id}' field 'target_permissions' must be a list."
            )
        target_permissions = tuple(TargetPermission.from_dict(item) for item in raw_targets)
        return PlanStepPermission(
            step_id=step_id,
            action_type=action_type,
            outcome=PermissionOutcome(raw_outcome),
            reason=reason,
            target_path=target_path,
            target_permissions=target_permissions,
        )


def _resolve_target_path(path: str, project_root: Path) -> Path:
    """Interpret `path` the way `PlanStep.target_paths` is documented: a
    project-relative path (see `orch.providers.prompt.build_planning_prompt`'s
    step schema). `orch.permissions.is_path_within_root` resolves a bare
    relative path against the current working directory, not any
    particular project -- so a relative `target_paths` entry must be
    joined onto `project_root` here first. An already-absolute path (e.g.
    a deliberately-crafted `../../secret.txt` that an AI resolved itself,
    or any other absolute path) is passed through unchanged and still
    caught by the project-root containment check either way.
    """
    candidate = Path(path)
    return candidate if candidate.is_absolute() else project_root / candidate


def _classify_run_project_command_step(step: PlanStep, engine: PermissionEngine) -> PlanStepPermission:
    """`run_project_command` gets a VALIDATION pre-check `orch.permissions.PermissionEngine`
    knows nothing about, BEFORE the normal policy lookup -- see
    `orch.project_command`'s module docstring and this milestone's
    "RUN_PROJECT_COMMAND PERMISSION POLICY". A proposal that fails
    validation NEVER falls through to `DEFAULT_ACTION_POLICY`'s
    `AUTOMATIC` entry for this action type; it is classified
    `DENIED`/`HUMAN_APPROVAL_REQUIRED` directly, here, regardless of what
    the default policy says. A proposal that passes validation still goes
    through the normal `PermissionEngine.evaluate` call below, so the
    generic bulk/remote/cost/production escalation checks still apply
    unchanged.
    """
    if step.command_spec is None:
        # Unreachable via any current schema version (v2/v3 both require a
        # `command_spec` for every `COMMAND_BEARING_ACTION_TYPES` member --
        # see `orch.plan_model`), but fail closed rather than assume.
        return PlanStepPermission(
            step_id=step.step_id, action_type=step.proposed_action_type.value, outcome=PermissionOutcome.DENIED,
            reason="A run_project_command step has no command_spec.", target_path=None, target_permissions=(),
        )

    validation = validate_project_command_spec(step.command_spec, engine.project_root, reference_python_executable())
    if not validation.ok:
        outcome = PermissionOutcome.DENIED if validation.dangerous else PermissionOutcome.HUMAN_APPROVAL_REQUIRED
        return PlanStepPermission(
            step_id=step.step_id, action_type=step.proposed_action_type.value, outcome=outcome,
            reason=f"run_project_command failed validation: {validation.reason}", target_path=None,
            target_permissions=(),
        )

    context = ActionContext(action_type=step.proposed_action_type, description=step.title)
    decision = engine.evaluate(context)
    return PlanStepPermission(
        step_id=step.step_id, action_type=step.proposed_action_type.value, outcome=decision.outcome,
        reason=decision.reason, target_path=None, target_permissions=(),
    )


def _classify_run_tests_step(step: PlanStep, engine: PermissionEngine) -> PlanStepPermission:
    """`run_tests` gets the SAME validation-before-policy treatment as
    `run_project_command` (see `_classify_run_project_command_step`'s
    docstring) -- previously `run_tests` had NO argv validation at all and
    fell straight through to `DEFAULT_ACTION_POLICY`'s blanket `AUTOMATIC`
    regardless of what command the worker proposed (see this milestone's
    "RUN_TESTS COMMAND FIDELITY", the root cause of a live Final
    Verification stage never being able to reliably run the project's
    pytest suite). A proposal that fails validation is NEVER `AUTOMATIC`,
    no matter what the default policy says.
    """
    if step.command_spec is None:
        # Unreachable via any current schema version (see
        # `_classify_run_project_command_step`'s identical note) -- fail
        # closed rather than assume.
        return PlanStepPermission(
            step_id=step.step_id, action_type=step.proposed_action_type.value, outcome=PermissionOutcome.DENIED,
            reason="A run_tests step has no command_spec.", target_path=None, target_permissions=(),
        )

    validation = validate_test_command_spec(step.command_spec, engine.project_root, reference_python_executable())
    if not validation.ok:
        outcome = PermissionOutcome.DENIED if validation.dangerous else PermissionOutcome.HUMAN_APPROVAL_REQUIRED
        return PlanStepPermission(
            step_id=step.step_id, action_type=step.proposed_action_type.value, outcome=outcome,
            reason=f"run_tests failed validation: {validation.reason}", target_path=None, target_permissions=(),
        )

    context = ActionContext(action_type=step.proposed_action_type, description=step.title)
    decision = engine.evaluate(context)
    return PlanStepPermission(
        step_id=step.step_id, action_type=step.proposed_action_type.value, outcome=decision.outcome,
        reason=decision.reason, target_path=None, target_permissions=(),
    )


def classify_plan_step(step: PlanStep, engine: PermissionEngine) -> PlanStepPermission:
    """Classify a single `PlanStep` using Orch's `PermissionEngine`.

    EVERY entry of `step.target_paths` is evaluated independently and
    recorded in the returned `target_permissions` -- no target is ever
    evaluated-then-discarded, regardless of how many other targets the
    step has or what order they appear in. The step's own `outcome`/
    `reason`/`target_path` are then derived as the single strictest result
    across all targets (DENIED > HUMAN_APPROVAL_REQUIRED > AUTOMATIC): a
    step that touches even one path outside the project root is never
    reported as automatic just because its other paths are fine, and an
    automatic target can never downgrade another target's stricter
    decision. No path is read or written during this evaluation; only
    string comparison against the project root (see
    `orch.permissions.is_path_within_root`).

    A pathless step (empty `target_paths`, e.g. `git_push`, `deploy`,
    `paid_api_usage`, `financial_transaction`) is still classified
    deterministically from its action type alone -- see
    `orch.permissions.PermissionEngine.evaluate`, which fails closed
    (HUMAN_APPROVAL_REQUIRED) for any action type without an explicit
    policy entry. `target_permissions` is empty in that case.
    """
    if step.proposed_action_type == ActionType.RUN_PROJECT_COMMAND:
        return _classify_run_project_command_step(step, engine)

    if step.proposed_action_type == ActionType.RUN_TESTS:
        return _classify_run_tests_step(step, engine)

    if not step.target_paths:
        context = ActionContext(action_type=step.proposed_action_type, description=step.title)
        decision = engine.evaluate(context)
        return PlanStepPermission(
            step_id=step.step_id,
            action_type=step.proposed_action_type.value,
            outcome=decision.outcome,
            reason=decision.reason,
            target_path=None,
            target_permissions=(),
        )

    target_permissions: list[TargetPermission] = []
    for path in step.target_paths:
        resolved_path = _resolve_target_path(path, engine.project_root)
        context = ActionContext(
            action_type=step.proposed_action_type, target_path=resolved_path, description=step.title
        )
        decision = engine.evaluate(context)
        target_permissions.append(
            TargetPermission(target_path=path, outcome=decision.outcome, reason=decision.reason)
        )

    worst = max(target_permissions, key=lambda tp: _OUTCOME_SEVERITY[tp.outcome])
    return PlanStepPermission(
        step_id=step.step_id,
        action_type=step.proposed_action_type.value,
        outcome=worst.outcome,
        reason=worst.reason,
        target_path=worst.target_path,
        target_permissions=tuple(target_permissions),
    )


def classify_plan_steps(
    plan: ProjectPlan,
    project_root: Path | str,
    *,
    engine: PermissionEngine | None = None,
) -> tuple[PlanStepPermission, ...]:
    """Classify every step of `plan` against Orch's permission policy.

    `engine` may be injected (e.g. for tests); it defaults to a fresh
    `PermissionEngine` bound to `project_root` using Orch's built-in
    default policy -- the same policy `orch init` records in
    `ProjectProfile.permissions`.
    """
    resolved_engine = engine if engine is not None else PermissionEngine(project_root)
    return tuple(classify_plan_step(step, resolved_engine) for step in plan.steps)


def _format_command_spec_for_display(command_spec: CommandSpec) -> str:
    """Render a `CommandSpec.argv` as a human-readable line for the CLI preview.

    DISPLAY ONLY: this is never re-parsed, never fed back into
    `CommandSpec.from_dict`, and never treated as copy-paste-safe shell
    syntax -- it exists purely so a human reading `orch plan`'s output can
    see what a command-bearing step proposes. An argument containing
    whitespace is wrapped in double quotes purely for readability (e.g. a
    commit message); this is cosmetic quoting, not shell-syntax
    reconstruction, and no argument is otherwise escaped or reinterpreted.
    """
    parts = [f'"{arg}"' if " " in arg else arg for arg in command_spec.argv]
    return " ".join(parts)


def render_plan_preview(
    plan: ProjectPlan,
    decisions: tuple[PlanStepPermission, ...],
    *,
    unverified_project_rules: tuple[str, ...] = (),
) -> str:
    """Render the friendly, human-readable plan preview shown by `orch plan`.

    A pure function of already-computed data (no I/O, no permission
    re-evaluation) so a future GUI can show the same structured
    `ProjectPlan`/`PlanStepPermission` data its own way instead of this
    text -- see this module's docstring and the CLI's role as a thin
    presentation adapter. Always ends by stating the plan has not been
    executed: nothing in this milestone runs anything a plan proposes.

    `unverified_project_rules`, when non-empty, is rendered as its own
    explicit caveat AFTER the Permissions section -- see this module's
    "HONESTY REQUIREMENT" docstring. It is never merged into the
    Automatic/Approval-required labels themselves: those always reflect
    `PermissionEngine`'s global-policy-only classification, exactly as
    computed, so a future GUI/execution engine reading the same structured
    data never has to guess whether a label was silently adjusted for
    rules Orch cannot yet verify.
    """
    by_step_id = {d.step_id: d for d in decisions}
    lines: list[str] = ["Orch Task Plan", ""]

    lines.append("Goal:")
    lines.append(f"  {plan.goal}")
    lines.append("")

    if plan.summary:
        lines.append("Summary:")
        lines.append(f"  {plan.summary}")
        lines.append("")

    lines.append("Plan:")
    for i, step in enumerate(plan.steps, start=1):
        lines.append(f"  {i}. {step.title}")
        if step.proposed_command:
            lines.append(f"     Proposed command (not executed): {step.proposed_command}")
        if step.command_spec is not None:
            lines.append(f"     Proposed command (not executed): {_format_command_spec_for_display(step.command_spec)}")
    lines.append("")

    lines.append("Files to change:")
    if plan.files_to_change:
        lines.extend(f"  - {item}" for item in plan.files_to_change)
    else:
        lines.append("  (none)")
    lines.append("")

    files_to_inspect_only = [p for p in plan.files_to_inspect if p not in plan.files_to_change]
    if files_to_inspect_only:
        lines.append("Files to inspect:")
        lines.extend(f"  - {item}" for item in files_to_inspect_only)
        lines.append("")

    automatic = [s for s in plan.steps if by_step_id[s.step_id].outcome == PermissionOutcome.AUTOMATIC]
    needs_approval = [
        s for s in plan.steps if by_step_id[s.step_id].outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED
    ]
    denied = [s for s in plan.steps if by_step_id[s.step_id].outcome == PermissionOutcome.DENIED]

    lines.append("Permissions:")
    lines.append("  Automatic:")
    if automatic:
        lines.extend(f"    - {s.title}" for s in automatic)
    else:
        lines.append("    (none)")
    lines.append("")
    lines.append("  Approval required:")
    if needs_approval:
        for s in needs_approval:
            reason = by_step_id[s.step_id].reason
            lines.append(f"    - {s.title} ({reason})")
    else:
        lines.append("    (none)")
    if denied:
        lines.append("")
        lines.append("  Denied:")
        for s in denied:
            reason = by_step_id[s.step_id].reason
            lines.append(f"    - {s.title} ({reason})")
    lines.append("")

    if unverified_project_rules:
        lines.append(
            "NOTE: This project has human-defined rule(s) that were given to the planner as "
            "guidance but are NOT automatically checked against the steps above. An "
            "\"Automatic\" step is only guaranteed to comply with Orch's global policy -- it is "
            "NOT guaranteed to comply with the project rules below. Review them yourself before "
            "treating any step as fully authorized:"
        )
        lines.extend(f"  - {rule}" for rule in unverified_project_rules)
        lines.append("")

    if plan.verification_strategy:
        lines.append("Verification:")
        lines.append(f"  {plan.verification_strategy}")
        lines.append("")

    if plan.assumptions:
        lines.append("Assumptions:")
        lines.extend(f"  - {item}" for item in plan.assumptions)
        lines.append("")

    if plan.uncertainties:
        lines.append("Uncertainties:")
        lines.extend(f"  - {item}" for item in plan.uncertainties)
        lines.append("")

    if plan.questions:
        lines.append("Questions needing clarification:")
        lines.extend(f"  - {item}" for item in plan.questions)
        lines.append("")

    lines.append("This plan has NOT been executed.")
    return "\n".join(lines)

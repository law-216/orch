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

from orch.permissions import ActionContext, PermissionEngine, PermissionOutcome
from orch.plan_model import PlanStep, ProjectPlan

_OUTCOME_SEVERITY: dict[PermissionOutcome, int] = {
    PermissionOutcome.AUTOMATIC: 0,
    PermissionOutcome.HUMAN_APPROVAL_REQUIRED: 1,
    PermissionOutcome.DENIED: 2,
}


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

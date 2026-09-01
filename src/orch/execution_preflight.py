"""Read-only execution-eligibility check for a `PersistedPlan`.

This is the gate a future `orch start` (not implemented yet) must pass
through before `orch.run_creation.create_run_from_plan` may build a
`RunRecord`. Nothing here executes anything, edits a project file, or
writes state -- `compute_execution_preflight` is a pure read+compute
function; see `orch.run_creation` for the only place its result is acted
on (by refusing to build a run when `eligible` is False).

Conceptual flow (see this milestone's design notes):

    PersistedPlan (orch.plan_loader)
        -> fresh ProjectSnapshot + fresh SnapshotFingerprint, compared
           against the plan's planning-time fingerprint (orch.snapshot_fingerprint)
        -> project identity check (this plan's project_root vs. the
           project currently being preflighted)
        -> permissions recomputed fresh from Orch's CURRENT PermissionEngine
           and merged with the persisted plan's historical permissions,
           more-restrictive-wins (orch.plan_permissions)
        -> project_rules block (any non-empty project_rules fails closed)
        -> ExecutionPreflight.eligible

PERMISSION RECOMPUTATION: persisted permissions (`PersistedPlan.permissions`)
are historical evidence only -- proof of what Orch decided at planning
time, not a grant that still holds. `compute_execution_preflight` always
reclassifies `persisted.plan` against a fresh `PermissionEngine` bound to
the CURRENT project root, then merges each step (and each of its
`target_permissions`) with its historical counterpart by taking whichever
of the two is more restrictive (DENIED > HUMAN_APPROVAL_REQUIRED >
AUTOMATIC). An old AUTOMATIC can therefore never bypass a policy that has
since tightened to HUMAN_APPROVAL_REQUIRED/DENIED; a pathless step (e.g.
`git_push`, `deploy`) goes through exactly the same recompute-and-merge,
never skipped just because it has no `target_paths`.

PROJECT RULE SAFETY: a non-empty `project_rules` (natural-language, and so
not deterministically enforceable -- see `orch.plan_permissions`'s
"HONESTY REQUIREMENT") always blocks automatic execution. This is
independent of, and in addition to, whatever `PermissionEngine` decided:
Orch cannot yet verify a step complies with a human-defined rule, so it
never treats "no code path currently checks this" as "safe to proceed."

FINGERPRINT: `MATCH` is required for eligibility; `CHANGED` and `UNKNOWN`
both block, exactly like `orch.snapshot_fingerprint.compare_snapshot_fingerprints`
documents (`UNKNOWN` is never treated as safe).

PROJECT IDENTITY: a plan's `PersistedPlan.project_root` is a machine-local
reference recorded at planning time (see `orch.state.PersistedPlan`'s
docstring) -- not a portable project identifier. If the saved plan file
were copied into a different project's `.orch/state/plans/`, its recorded
`project_root` would point elsewhere. `compute_execution_preflight` always
compares it against the project currently being preflighted and blocks on
any mismatch, so a plan from project A can never be preflighted as
eligible against project B.

COMMAND SCHEMA SAFETY (ProjectPlan v1 vs. a future v2): a `PlanStep.proposed_command`
is planning-only free text under the current ProjectPlan schema -- see
`orch.command_spec`'s "SCHEMA-VERSION DECISION" for why no code anywhere
converts it into a `CommandSpec`, no matter how simple or unambiguous it
looks. A step whose action genuinely requires running a command therefore
has no execution-safe contract yet whenever it only has a v1
`proposed_command`. `compute_execution_preflight` treats ANY step with a
non-null `proposed_command` as blocking: this is a foundation-level
concern discovered here, at preflight time, deliberately BEFORE
`orch.run_creation.create_run_from_plan` ever runs -- never something a
caller only discovers afterward by inspecting `RunStepState.command_requires_replan`
on an already-created `RunRecord`. `preflight.eligible = True` is meant to
mean every currently-known foundation-level blocker has been cleared, not
"eligible except for something the run will discover later."
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from orch.permissions import PermissionEngine, PermissionOutcome
from orch.plan_permissions import PlanStepPermission, TargetPermission, classify_plan_steps
from orch.project_loader import load_initialized_project
from orch.project_snapshot import build_project_snapshot
from orch.snapshot_fingerprint import (
    FingerprintComparison,
    SnapshotFingerprint,
    compare_snapshot_fingerprints,
    compute_snapshot_fingerprint,
)
from orch.state import PersistedPlan

_OUTCOME_SEVERITY: dict[PermissionOutcome, int] = {
    PermissionOutcome.AUTOMATIC: 0,
    PermissionOutcome.HUMAN_APPROVAL_REQUIRED: 1,
    PermissionOutcome.DENIED: 2,
}


def _normalize_path(path: Path | str) -> str:
    """Canonicalize a path for identity comparison, mirroring
    `orch.project_registry._normalize_root`/`orch.permissions.is_path_within_root`:
    Windows filesystem paths are case-insensitive, so comparisons there
    normalize case; other platforms compare resolved paths as-is.
    """
    resolved = Path(path).resolve()
    if os.name == "nt":
        return os.path.normcase(str(resolved))
    return str(resolved)


def _project_identity_matches(persisted_project_root: str, current_root: Path) -> bool:
    return _normalize_path(persisted_project_root) == _normalize_path(current_root)


def _stricter_target(current: TargetPermission, historical: TargetPermission | None) -> TargetPermission:
    if historical is not None and _OUTCOME_SEVERITY[historical.outcome] > _OUTCOME_SEVERITY[current.outcome]:
        return historical
    return current


def _merge_step_permission(
    current: PlanStepPermission, historical: PlanStepPermission | None
) -> PlanStepPermission:
    """Merge one freshly-classified step with its historical counterpart,
    more-restrictive-wins -- see module docstring "PERMISSION RECOMPUTATION".
    """
    if historical is None:
        return current

    if current.target_permissions or historical.target_permissions:
        historical_by_path = {t.target_path: t for t in historical.target_permissions}
        merged_targets = tuple(
            _stricter_target(t, historical_by_path.get(t.target_path)) for t in current.target_permissions
        )
        worst = max(merged_targets, key=lambda t: _OUTCOME_SEVERITY[t.outcome])
        return PlanStepPermission(
            step_id=current.step_id,
            action_type=current.action_type,
            outcome=worst.outcome,
            reason=worst.reason,
            target_path=worst.target_path,
            target_permissions=merged_targets,
        )

    # Pathless step (e.g. git_push, deploy): merge the step-level outcome directly.
    if _OUTCOME_SEVERITY[historical.outcome] > _OUTCOME_SEVERITY[current.outcome]:
        return historical
    return current


def merge_permissions_stricter(
    current: tuple[PlanStepPermission, ...], historical: tuple[PlanStepPermission, ...]
) -> tuple[PlanStepPermission, ...]:
    """Merge freshly-computed `current` permissions with `historical` ones,
    per step, more-restrictive-wins. Every entry of `current` is preserved
    (in order); a `historical` step with no matching `current` step_id
    contributes nothing (the plan itself, not permissions, is authoritative
    for which steps exist).
    """
    historical_by_id = {p.step_id: p for p in historical}
    return tuple(_merge_step_permission(c, historical_by_id.get(c.step_id)) for c in current)


@dataclass(frozen=True)
class ExecutionPreflight:
    """The complete, structured result of preflighting one `PersistedPlan`.

    `current_permissions` is always the fresh-recompute-merged-with-history
    result (see module docstring), never the raw persisted permissions --
    it is what a future executor and a future GUI must both treat as
    authoritative. `current_fingerprint` is the fresh fingerprint computed
    during this preflight; `orch.run_creation.create_run_from_plan` reuses
    it directly as `RunRecord.fingerprint_at_start` rather than
    recomputing (avoiding a second, possibly-different scan of a project
    that could be changing concurrently).
    """

    plan_id: str
    fingerprint_comparison: FingerprintComparison
    current_fingerprint: SnapshotFingerprint
    project_identity_matches: bool
    project_rules: tuple[str, ...]
    current_permissions: tuple[PlanStepPermission, ...]
    command_replan_step_ids: tuple[str, ...]
    eligible: bool
    blocking_reasons: tuple[str, ...]

    @property
    def project_rules_block_execution(self) -> bool:
        return bool(self.project_rules)

    @property
    def command_schema_blocks_execution(self) -> bool:
        """True if any step's action requires a command but only has a v1,
        planning-only `proposed_command` -- see module docstring "COMMAND
        SCHEMA SAFETY".
        """
        return bool(self.command_replan_step_ids)

    @property
    def steps_automatic(self) -> tuple[PlanStepPermission, ...]:
        return tuple(p for p in self.current_permissions if p.outcome == PermissionOutcome.AUTOMATIC)

    @property
    def steps_requiring_approval(self) -> tuple[PlanStepPermission, ...]:
        return tuple(
            p for p in self.current_permissions if p.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED
        )

    @property
    def steps_denied(self) -> tuple[PlanStepPermission, ...]:
        return tuple(p for p in self.current_permissions if p.outcome == PermissionOutcome.DENIED)


def compute_execution_preflight(
    persisted: PersistedPlan, project_root: Path | str, *, engine: PermissionEngine | None = None
) -> ExecutionPreflight:
    """Preflight `persisted` against the CURRENT state of the project at `project_root`.

    `engine`, when given, is used for the fresh permission recomputation
    instead of a default `PermissionEngine(current_root)` -- mirrors
    `orch.plan_permissions.classify_plan_steps`'s own injectable engine
    (e.g. for tests, or a future project-specific policy override). It
    never widens what a default engine would allow; it exists purely so
    the CURRENT classification can be computed with whatever policy is
    actually in effect right now.

    Raises `orch.errors.ProjectNotInitializedError` /
    `ProjectProfileCorruptionError` / `UnsupportedProfileSchemaVersionError`
    exactly like `orch.project_loader.load_initialized_project` -- a
    project that isn't even initialized (or whose profile is corrupt)
    cannot be preflighted at all, so those failures propagate rather than
    being folded into `blocking_reasons`. Every other condition -- a
    changed/unknown fingerprint, a project-identity mismatch, non-empty
    project rules, or any step resolving to DENIED after recomputation --
    is reported as data via `ExecutionPreflight.eligible`/
    `blocking_reasons`, never raised. Reads the project (a fresh snapshot,
    a fresh permission classification) but never writes or executes
    anything.
    """
    loaded = load_initialized_project(project_root)
    current_root = loaded.root

    identity_matches = _project_identity_matches(persisted.project_root, current_root)

    snapshot = build_project_snapshot(current_root)
    current_fingerprint = compute_snapshot_fingerprint(snapshot, loaded.profile)
    comparison = compare_snapshot_fingerprints(persisted.fingerprint, current_fingerprint)

    freshly_classified = classify_plan_steps(persisted.plan, current_root, engine=engine)
    current_permissions = merge_permissions_stricter(freshly_classified, persisted.permissions)
    denied_steps = tuple(p for p in current_permissions if p.outcome == PermissionOutcome.DENIED)

    project_rules = loaded.profile.project_rules

    command_replan_step_ids = tuple(
        step.step_id for step in persisted.plan.steps if step.proposed_command is not None
    )

    blocking_reasons: list[str] = []
    if comparison != FingerprintComparison.MATCH:
        blocking_reasons.append(
            f"Project fingerprint is '{comparison.value}', not 'match': the project has changed (or "
            "its state could not be fully verified) since this plan was created. Re-create the plan "
            "before it can be executed."
        )
    if not identity_matches:
        blocking_reasons.append(
            f"This plan was created for project root '{persisted.project_root}', which does not match "
            f"the current project root '{current_root}'. A plan cannot be executed against a different "
            "project than the one it was planned for."
        )
    if project_rules:
        blocking_reasons.append(
            f"This project has {len(project_rules)} human-defined rule(s) that are not yet "
            "deterministically enforceable, so automatic execution is blocked. Review them yourself "
            "before proceeding."
        )
    if denied_steps:
        step_titles = ", ".join(p.step_id for p in denied_steps)
        blocking_reasons.append(
            f"{len(denied_steps)} step(s) are denied by current permission policy and can never run: "
            f"{step_titles}."
        )
    if command_replan_step_ids:
        blocking_reasons.append(
            "This plan contains command steps created under ProjectPlan schema v1. Re-plan with an "
            "execution-safe command schema before execution."
        )

    return ExecutionPreflight(
        plan_id=persisted.plan_id,
        fingerprint_comparison=comparison,
        current_fingerprint=current_fingerprint,
        project_identity_matches=identity_matches,
        project_rules=project_rules,
        current_permissions=current_permissions,
        command_replan_step_ids=command_replan_step_ids,
        eligible=not blocking_reasons,
        blocking_reasons=tuple(blocking_reasons),
    )

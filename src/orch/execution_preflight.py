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
        -> command-schema readiness (version-aware -- see "COMMAND SCHEMA
           SAFETY" below)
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

UNRESOLVED PLAN QUESTIONS: a non-empty `ProjectPlan.questions` means the
provider itself flagged something as needing a human answer before this
plan could proceed confidently (see `orch.plan_model.PLAN_FIELD_SPECS`'s
"questions" field). Executing anyway would mean Orch silently deciding
those questions FOR the human -- exactly backwards from this product's
"automate execution, escalate consequential decisions" philosophy. This
always blocks eligibility, regardless of how automatic every step's
permission classification is; the only way to clear it is to re-plan
(typically after answering the question(s) via a refined goal) so the
resulting plan has no outstanding questions. Orch never answers a
question on the human's behalf, and never treats `assumptions`/
`uncertainties` (the plan's OTHER free-text fields) the same way --
only explicit `questions` fail closed here, see `ExecutionPreflight`'s
docstring for why those two are deliberately not conflated.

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

COMMAND SCHEMA SAFETY (ProjectPlan v1 vs. v2 -- see `orch.plan_model`'s
"SCHEMA VERSIONING" and `orch.command_spec`'s "SCHEMA-VERSION DECISION"):
this check is entirely version-aware, dispatched on `persisted.plan.schema_version`:

  v1 (`PLAN_SCHEMA_VERSION_V1`): `PlanStep.proposed_command` is
      planning-only free text with no execution-safe contract. ANY step
      with a non-null `proposed_command` blocks eligibility
      (`REPLAN_REQUIRED_COMMAND_SCHEMA`) -- unconditionally, regardless of
      how simple or unambiguous the string looks; re-planning under v2 is
      the only way to clear this. A v1 plan with every `proposed_command`
      null (no command-bearing step at all) is never blocked by this
      check.

  v2 (`PLAN_SCHEMA_VERSION_V2`): `PlanStep.command_spec` is a structured,
      validated `orch.command_spec.CommandSpec`, and `orch.plan_model`'s
      strict v2 parser ALREADY guarantees (before this `PersistedPlan`
      object can even exist) that every command-bearing step has one and
      every non-command-bearing step does not -- so there is no "missing
      command_spec" condition left to discover here; a plan with an
      invalid or missing `command_spec` fails PARSING/LOADING, never
      reaches preflight (see `orch.plan_loader`). The one thing that
      genuinely CANNOT be checked until now, with the concrete project
      root known, is whether `command_spec.cwd` actually resolves inside
      it: `cwd` is only syntactically constrained at parse time (no
      absolute path, no `..` component) -- a symlink/junction component
      encountered when actually resolving it against a REAL project root
      is an environment fact, not a schema fact. Any command-bearing step
      whose `cwd` resolves outside the current project root blocks
      eligibility (`COMMAND_CWD_ESCAPES_PROJECT`), via the same
      full-path-resolving `orch.permissions.is_path_within_root` used
      throughout Orch (see `orch.change_set_validator` for the identical
      parent-symlink defense, already proven against a real Windows
      junction in that module's tests).

PREFLIGHT COMPLETENESS: `preflight.eligible = True` means every
currently-known foundation-level blocker has been cleared -- fingerprint,
identity, project rules, denied steps, AND command-schema readiness, all
checked here, in one place. It is never "eligible except for something
`orch.run_creation.create_run_from_plan` will discover afterward" --
`create_run_from_plan` performs no additional eligibility check beyond
`preflight.eligible` itself.

STRUCTURED BLOCKER STATE (for a future GUI): `ExecutionPreflight.blockers`
is a tuple of `PreflightBlocker(code, message)` -- a stable
`PreflightBlockerCode` a GUI can switch on (e.g. to decide whether to
offer "Re-plan" vs. just show a generic error), plus a friendly `message`
for display. `blocking_reasons` (a plain tuple of message strings) is kept
as a derived convenience for any caller that only wants display text.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from orch.permissions import PermissionEngine, PermissionOutcome, is_path_within_root
from orch.plan_model import PLAN_SCHEMA_VERSION_V1, PLAN_SCHEMA_VERSION_V2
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


class PreflightBlockerCode(str, Enum):
    """A stable, GUI-switchable reason `ExecutionPreflight.eligible` is False.

    Deliberately narrow and specific rather than a single generic
    "blocked" code -- see this module's docstring "STRUCTURED BLOCKER
    STATE".
    """

    FINGERPRINT_CHANGED = "fingerprint_changed"
    FINGERPRINT_UNKNOWN = "fingerprint_unknown"
    PROJECT_IDENTITY_MISMATCH = "project_identity_mismatch"
    PROJECT_RULES_PRESENT = "project_rules_present"
    STEP_DENIED = "step_denied"
    REPLAN_REQUIRED_COMMAND_SCHEMA = "replan_required_command_schema"
    COMMAND_CWD_ESCAPES_PROJECT = "command_cwd_escapes_project"
    UNRESOLVED_PLAN_QUESTIONS = "unresolved_plan_questions"


@dataclass(frozen=True)
class PreflightBlocker:
    """One structured reason `ExecutionPreflight.eligible` is False."""

    code: PreflightBlockerCode
    message: str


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


def _command_cwd_within_project(cwd: str, project_root: Path) -> bool:
    """True if `cwd` (a `CommandSpec.cwd`, already syntactically validated
    as project-relative -- no absolute path, no `..`) actually resolves
    inside `project_root` on this real filesystem.

    Uses `is_path_within_root`, which resolves the FULL candidate path --
    catching a symlink/junction on any intermediate component, not just
    the leaf -- exactly like `orch.change_set_validator`'s identical
    defense (see that module's docstring, and its test suite's real
    Windows-junction regression test).
    """
    candidate = project_root / cwd
    return is_path_within_root(project_root, candidate)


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
    unresolved_questions: tuple[str, ...]
    current_permissions: tuple[PlanStepPermission, ...]
    command_replan_step_ids: tuple[str, ...]
    command_cwd_escape_step_ids: tuple[str, ...]
    blockers: tuple[PreflightBlocker, ...]
    eligible: bool

    @property
    def blocking_reasons(self) -> tuple[str, ...]:
        """Friendly display text only -- see `blockers` for structured codes."""
        return tuple(b.message for b in self.blockers)

    @property
    def project_rules_block_execution(self) -> bool:
        return bool(self.project_rules)

    @property
    def questions_block_execution(self) -> bool:
        """True when the plan has an unresolved, blocking question -- see
        module docstring "UNRESOLVED PLAN QUESTIONS". Deliberately
        independent of `assumptions`/`uncertainties`, which never block
        eligibility.
        """
        return bool(self.unresolved_questions)

    @property
    def command_schema_blocks_execution(self) -> bool:
        """True for a v1 plan with at least one command-bearing step (a
        raw `proposed_command` that has no execution-safe contract) -- see
        module docstring "COMMAND SCHEMA SAFETY".
        """
        return bool(self.command_replan_step_ids)

    @property
    def command_cwd_blocks_execution(self) -> bool:
        """True for a v2 plan with at least one command step whose `cwd`
        does not actually resolve inside the current project root.
        """
        return bool(self.command_cwd_escape_step_ids)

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
    being folded into `blockers`. Every other condition -- a
    changed/unknown fingerprint, a project-identity mismatch, non-empty
    project rules, any step resolving to DENIED after recomputation, or a
    command-schema readiness failure (version-aware -- see module
    docstring) -- is reported as data via `ExecutionPreflight.eligible`/
    `blockers`, never raised. Reads the project (a fresh snapshot, a fresh
    permission classification) but never writes or executes anything.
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

    command_replan_step_ids: tuple[str, ...] = ()
    command_cwd_escape_step_ids: tuple[str, ...] = ()
    if persisted.plan.schema_version == PLAN_SCHEMA_VERSION_V1:
        command_replan_step_ids = tuple(
            step.step_id for step in persisted.plan.steps if step.proposed_command is not None
        )
    elif persisted.plan.schema_version >= PLAN_SCHEMA_VERSION_V2:
        # v2 and v3+ share the exact same step-level command schema
        # (`command_spec`) -- see `orch.plan_model`'s "SCHEMA VERSIONING":
        # v3 only changes the top-level question representation. Both get
        # the same cwd-escape check.
        command_cwd_escape_step_ids = tuple(
            step.step_id
            for step in persisted.plan.steps
            if step.command_spec is not None
            and not _command_cwd_within_project(step.command_spec.cwd, current_root)
        )

    blockers: list[PreflightBlocker] = []
    if comparison == FingerprintComparison.CHANGED:
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.FINGERPRINT_CHANGED,
                "The project has changed since this plan was created. Re-create the plan before it "
                "can be executed.",
            )
        )
    elif comparison == FingerprintComparison.UNKNOWN:
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.FINGERPRINT_UNKNOWN,
                "Whether the project has changed since this plan was created could not be fully "
                "verified. Re-create the plan before it can be executed.",
            )
        )
    if not identity_matches:
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.PROJECT_IDENTITY_MISMATCH,
                f"This plan was created for project root '{persisted.project_root}', which does not "
                f"match the current project root '{current_root}'. A plan cannot be executed against a "
                "different project than the one it was planned for.",
            )
        )
    if project_rules:
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.PROJECT_RULES_PRESENT,
                f"This project has {len(project_rules)} human-defined rule(s) that are not yet "
                "deterministically enforceable, so automatic execution is blocked. Review them "
                "yourself before proceeding.",
            )
        )
    blocking_questions = persisted.plan.blocking_question_texts
    if blocking_questions:
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.UNRESOLVED_PLAN_QUESTIONS,
                f"This plan has {len(blocking_questions)} unresolved question(s) needing human "
                "clarification before it can proceed confidently. Answer them and re-plan before "
                "executing -- Orch will not decide them automatically.",
            )
        )
    if denied_steps:
        step_ids = ", ".join(p.step_id for p in denied_steps)
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.STEP_DENIED,
                f"{len(denied_steps)} step(s) are denied by current permission policy and can never "
                f"run: {step_ids}.",
            )
        )
    if command_replan_step_ids:
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.REPLAN_REQUIRED_COMMAND_SCHEMA,
                "This plan contains command steps created under ProjectPlan schema v1. Re-plan with "
                "an execution-safe command schema before execution.",
            )
        )
    if command_cwd_escape_step_ids:
        step_ids = ", ".join(command_cwd_escape_step_ids)
        blockers.append(
            PreflightBlocker(
                PreflightBlockerCode.COMMAND_CWD_ESCAPES_PROJECT,
                f"{len(command_cwd_escape_step_ids)} command step(s) have a working directory that "
                f"resolves outside the project root and can never run: {step_ids}.",
            )
        )

    return ExecutionPreflight(
        plan_id=persisted.plan_id,
        fingerprint_comparison=comparison,
        current_fingerprint=current_fingerprint,
        project_identity_matches=identity_matches,
        project_rules=project_rules,
        unresolved_questions=blocking_questions,
        current_permissions=current_permissions,
        command_replan_step_ids=command_replan_step_ids,
        command_cwd_escape_step_ids=command_cwd_escape_step_ids,
        blockers=tuple(blockers),
        eligible=not blockers,
    )

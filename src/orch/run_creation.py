"""Creates a `RunRecord` from an ELIGIBLE `ExecutionPreflight` only.

This is the sole place a `RunRecord` is ever built. `create_run_from_plan`
refuses -- by raising `orch.errors.RunNotEligibleError`, never by
fabricating a partial or "best effort" record -- unless
`preflight.eligible` is True. Nothing here executes a step or writes
anything to disk; see `orch.run_state.save_run` for persistence, called
separately by a caller that decides a run should be saved.

Every step starts `StepStatus.PENDING` and the run itself starts
`RunStatus.READY` -- nothing has run yet, and nothing here is an executor
(none exists yet).

NO DERIVATION, NO TOKENIZATION, NO REINTERPRETATION: `RunStepState.command_spec`
is populated ONLY by copying an already-validated v2
`PlanStep.command_spec` verbatim -- never by converting a v1
`PlanStep.proposed_command` string (see `orch.command_spec`'s
"SCHEMA-VERSION DECISION" for why that conversion does not exist anywhere
in this milestone). This is safe specifically because
`orch.execution_preflight.ExecutionPreflight` already refuses eligibility
for a v1 plan with any command-bearing step (see its "COMMAND SCHEMA
SAFETY" section) -- by the time a `RunRecord` is ever built here,
`preflight.eligible` being True already guarantees every
`persisted.plan.steps[i].command_spec` (if any) came from a v2 plan and
was already structurally validated by `orch.plan_model`'s strict v2
parser, and every `command_spec.cwd` already resolves inside the current
project root (also preflight-checked). `command_requires_replan` mirrors
whether a v1 step has a `proposed_command` at all -- purely informational
state, since (as above) a `RunRecord` is never actually built for such a
plan.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from orch.errors import RunNotEligibleError
from orch.execution_preflight import ExecutionPreflight
from orch.plan_model import PlanStep
from orch.run_model import RUN_STATE_SCHEMA_VERSION, RunRecord, RunStatus, RunStepState, StepStatus
from orch.state import PersistedPlan


def new_run_id() -> str:
    return uuid.uuid4().hex


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_step_state(step: PlanStep) -> RunStepState:
    """Build the initial, pending `RunStepState` for one `PlanStep`.

    `command_spec` is copied directly from `step.command_spec` -- a v2
    step's already-validated, structured `CommandSpec`, verbatim, with no
    derivation of any kind. For a v1 step, `step.command_spec` is always
    `None` by construction (see `orch.plan_model`), so this is a no-op for
    v1; `command_requires_replan` mirrors whether the step has a (v1,
    planning-only) `proposed_command` at all -- in practice always `False`
    for any step in a `RunRecord` actually built here, because
    `ExecutionPreflight` already blocks eligibility for a v1 plan with any
    command-bearing step before this function ever runs.
    """
    return RunStepState(
        step_id=step.step_id,
        status=StepStatus.PENDING,
        command_spec=step.command_spec,
        command_requires_replan=step.proposed_command is not None,
    )


def create_run_from_plan(
    persisted: PersistedPlan, preflight: ExecutionPreflight, *, run_id: str | None = None
) -> RunRecord:
    """Build a fresh, all-pending `RunRecord` for `persisted`.

    Raises `RunNotEligibleError` if `preflight` is not for this plan
    (`preflight.plan_id != persisted.plan_id`) or if `preflight.eligible`
    is False -- see `preflight.blocking_reasons` for why. A `RunRecord`
    must never be fabricated for an ineligible plan; this is the only
    check standing between an `ExecutionPreflight` and a runnable record,
    so it never silently narrows or reinterprets `eligible`.
    """
    if preflight.plan_id != persisted.plan_id:
        raise RunNotEligibleError(
            f"Preflight is for plan '{preflight.plan_id}', which does not match plan '{persisted.plan_id}'."
        )
    if not preflight.eligible:
        reasons = "; ".join(preflight.blocking_reasons) or "no reason recorded"
        raise RunNotEligibleError(f"Plan '{persisted.plan_id}' is not execution-eligible: {reasons}")

    steps = tuple(_build_step_state(step) for step in persisted.plan.steps)

    return RunRecord(
        run_id=run_id or new_run_id(),
        schema_version=RUN_STATE_SCHEMA_VERSION,
        plan_id=persisted.plan_id,
        project_name=persisted.project_name,
        project_root=persisted.project_root,
        goal=persisted.goal,
        created_at=_utc_now_iso(),
        started_at=None,
        completed_at=None,
        status=RunStatus.READY,
        steps=steps,
        current_step_id=None,
        fingerprint_at_start=preflight.current_fingerprint,
        approval_requests=(),
        error_message="",
    )

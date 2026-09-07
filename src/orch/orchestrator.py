"""Manager <-> Worker orchestration: bounded, durable, resumable multi-iteration loop.

    user gives ONE high-level goal
        -> manager decides the next bounded worker task (or that the goal
           is already complete, or that a human must clarify something,
           or that it cannot proceed)
        -> Orch derives a structured WorkerTask from that decision
        -> Claude (the worker) proposes a ProjectPlan for that task, via
           Orch's EXISTING task-planning pipeline
        -> Orch validates/persists/executes that plan through the EXISTING
           executor -- permissions, ChangeSet validation, execution lock,
           approval gates, rollback, all unchanged
        -> Orch packages the REAL, OBSERVED execution result
        -> manager evaluates that result and returns another decision
        -> IF that decision is DELEGATE_TASK and budget remains: REPEAT
        -> otherwise: STOP

`run_orchestration_cycle` starts a NEW session and drives it as far as it
safely can in one call. `resume_orchestration_cycle` continues an EXISTING,
durably-paused session from EXACTLY where it left off. Both share the same
internal driver (`_drive`) -- see "ITERATION STATE MODEL" below for why
this makes fresh-start and resume behaviorally identical rather than two
parallel implementations. This module knows nothing about OpenAI/ChatGPT or
Claude specifically: it only depends on
`orch.providers.manager_base.ManagerProvider` and the EXISTING, provider-
agnostic `orch.providers.base.ProjectAnalyzer` planning/change-generation
machinery `orch.project_planning`/`orch.executor` already use for `orch
plan`/`orch start`.

===========================================================================
SEPARATE ROLES / MANAGER DECISION IS ADVISORY / WORKER REUSES EXISTING
PLANNING-EXECUTION / EXECUTION INTEGRATION -- UNCHANGED FROM THE ONE-CYCLE
FOUNDATION
===========================================================================

Every safety property the one-cycle foundation established still holds,
on EVERY iteration, not just the first: the manager never mutates a file,
runs a command, grants a permission, or approves anything; `DELEGATE_TASK`
only ever becomes a `orch.worker_task.WorkerTask` via a narrow, whitelisted
field copy; the worker's proposal is executed exclusively through the
EXISTING `orch.executor.start_run` (permission engine, path validation,
`ChangeSet` validation, the durable journal, the execution lock, approval
gates, rollback, and crash recovery all apply automatically and
unchanged); the TRUE original human goal is passed to the planning
pipeline's `goal` parameter UNCHANGED on every single iteration, and every
manager decision (including a LATER, second/third/... `DELEGATE_TASK`)
travels through the SAME separate, explicitly lower-trust
`advisory_decomposition` channel -- see `orch.worker_task`'s "HUMAN GOAL
MUST REMAIN AUTHORITATIVE". This module adds ZERO new mutation/execution
code of its own; it only adds the bounded repetition and durability layer
on top.

===========================================================================
ITERATION STATE MODEL
===========================================================================

One `orch.orchestration_session.IterationRecord` durably tracks EXACTLY
where one bounded iteration stands, via `orch.orchestration_session.IterationStage`
(`DELEGATED` -> `WORKER_TASK_CREATED` -> `WORKER_COMPLETED` -> `RUN_STARTED`
-> (`RUN_WAITING_FOR_APPROVAL` | `RUN_TERMINAL`) -> `EVALUATED`). `_drive`
is a single dispatcher that looks at `(session.status, session.iterations[-1].stage
if session.iterations else None)` and performs EXACTLY the one next
undone step, persists, and loops -- this is what makes fresh-start and
resume the exact same code path: a freshly-created session has no
iterations yet (dispatches to the initial-decision handler, identical to
asking the manager for the first time); a resumed session picks up
whichever stage its last iteration reached and performs only the next
step, never repeating a completed one. `current_iteration`/`events` are
NEVER used to infer what already happened -- only `IterationRecord.stage`
and the presence/absence of a referenced `plan_id`/`run_id`/
`execution_refusal_reasons` are ever trusted for that (see "EXACTLY-ONCE
STAGE HANDLING").

`RUN_STARTED` is reached in TWO separate, durably-saved steps, not one:
`_advance_reserve_run` (dispatched while stage is still `WORKER_COMPLETED`)
generates and persists a run ID -- and ONLY that -- before anything is
ever executed; `_advance_run_started` (dispatched once stage is
`RUN_STARTED`) then honors that exact reservation. See "DURABLY RESERVE
RUN ID BEFORE EXECUTION" below for why this split exists.

===========================================================================
DURABLY RESERVE RUN ID BEFORE EXECUTION
===========================================================================

A `RunRecord`'s execution lock (see `orch.execution_lock`) only protects
against a SECOND execution starting WHILE the first is still in flight --
it says nothing about a crash AFTER a run has already reached a terminal
state and released that lock but BEFORE this module's own orchestration
checkpoint recorded that fact. Without a durable link between "the run
this iteration used" and "the run `start_run` is about to create", a
resume in that exact window could not tell "an execution already
happened and finished" apart from "an execution was never attempted" --
and could re-invoke `start_run` for the SAME plan a second time. This is
especially dangerous when the first execution's project-level side
effects don't change what a naive "did the project change?" check would
see: a FAILED run whose rollback fully restored the project, a read/
test-only run that mutates nothing, or a run that only executes commands
(build/lint/test) with no file changes to roll back -- in every one of
these, the project's fingerprint alone cannot prove the run already
happened, so it is NEVER used to infer that (see "RESUME RULE FOR
RESERVED RUN" below).

The fix is a durable RESERVATION, not detection: `_advance_reserve_run`
generates a run ID via `orch.run_creation.new_run_id` (the SAME generator
`start_run` would otherwise use internally -- ID generation is Orch's,
never a provider's) and persists it on `IterationRecord.run_id` (stage
`RUN_STARTED`) BEFORE `start_run` is ever called. `_advance_run_started`
then calls `orch.executor.start_run(..., run_id=<that exact ID>)` --
`start_run` refuses outright, WITHOUT ever creating or overwriting
anything, if a `RunRecord` already exists under that ID (see
`orch.executor.StartRefusalCode.RUN_ID_ALREADY_EXISTS`). A caller-supplied
run ID is a claim staked in advance, never permission to replace whatever
might already be sitting there.

===========================================================================
RESUME RULE FOR RESERVED RUN
===========================================================================

Reached whenever `_drive` dispatches back into stage `RUN_STARTED` --
either immediately after reservation (the normal, same-call path) or on a
genuine resume. `_advance_run_started` NEVER re-derives what happened
from the project's fingerprint; it looks up the RESERVED run ID itself
(`orch.run_loader.load_run`) and branches on exactly what it finds:

  - CASE A -- a `RunRecord` exists and is terminal (`SUCCEEDED`/`FAILED`/
    `CANCELLED`): load it, do NOT start it again, advance toward manager
    evaluation using it exactly as if `start_run` had just returned it.
  - CASE B -- a `RunRecord` exists and is `WAITING_FOR_APPROVAL`: treat it
    as the SAME existing approval pause (see "APPROVAL -> ORCHESTRATION
    RESUME" below); do NOT create another run.
  - CASE C -- a `RunRecord` exists and is `READY`/`RUNNING`: do NOT start
    another run for this reservation. The execution lock and
    `orch.crash_recovery` machinery already govern what happens to an
    in-flight run; this fails closed and stops, exactly like any other
    stuck execution lock -- a human resolves it via `orch recover`.
  - CASE D -- no `RunRecord` exists for the reserved ID at all: execution
    never durably began under it, so it is safe to call `start_run` using
    THAT EXACT reserved ID.
  - CASE E -- a file exists under the reserved ID but fails to parse
    (`orch.errors.RunStateCorruptionError`): fail closed -- raise
    `orch.errors.OrchestrationStateCorruptionError` rather than ever
    treating an unreadable run as "safe to replace".

===========================================================================
EXACTLY-ONCE STAGE HANDLING / CRASH SAFETY
===========================================================================

Every stage transition is persisted (via `orch.orchestration_state.save_orchestration`'s
atomic tmp+replace) BEFORE `_drive` ever proceeds to the next stage, so a
process crash between two stages always leaves the session showing the
LAST stage that actually completed -- never a stage that merely started.
Three structural properties do the real work, not clever detection:

  - `orch.executor.start_run` owns its OWN execution-lock exclusivity
    WHILE a run is in flight (CASE C above).
  - `IterationRecord.run_id` is a durable RESERVATION persisted BEFORE
    `start_run` is ever called, so a resume can tell "already executed
    under this reservation" apart from "never attempted" by looking up
    that EXACT ID -- never by inferring from the project's fingerprint
    (CASES A/B/D/E above; see "DURABLY RESERVE RUN ID BEFORE EXECUTION").
  - Once a run reaches a terminal state, `RunRecord` (referenced by
    `IterationRecord.run_id`, never copied) is the durable, authoritative
    source `_drive` rebuilds `orch.orchestration_session.ExecutionSummary`
    from on resume -- so a crash between "run finished" and "manager
    evaluated it" never re-executes anything; it just re-derives the same
    summary and asks the manager (if it had not already answered).

This gives LOCAL PROJECT EXECUTION (`start_run`) a genuine exactly-once
guarantee: for any given iteration, at most one `RunRecord` is ever
created, and a crash at any point either before or after that creation is
always resumable into the SAME outcome, never a second execution. This
does NOT extend to the manager/worker PROVIDER calls themselves
(`analyze_goal`/`plan`/`evaluate_result`): those are ordinary network
calls with no Orch-controlled durability boundary INSIDE the call. A
crash after a provider has received/answered a request but before this
module persisted the response is possible, and unless a given provider
exposes its own true idempotency mechanism (none currently does), Orch
cannot prove a resume's retry did not consume provider usage a second
time -- that retry is honestly AT-LEAST-once, not exactly-once. What IS
guaranteed: once a provider response is durably persisted, that exact
call is never re-issued (the same stage-persist-before-advance discipline
above); no project mutation is ever triggered directly by a provider
response without going through the same reserved-run-id `start_run` path;
and no silent paid fallback ever occurs regardless of how a provider call
resolves (see "PROVIDER USAGE LIMIT / UNAVAILABILITY" below and
`orch.providers.openai_manager`'s billing policy, unchanged). Put
plainly: "completed, durably-persisted provider response -> never
re-called" is true; "no possible duplicate provider call, ever" is NOT --
and this module never claims otherwise.

===========================================================================
HUMAN INPUT AFTER EXECUTION REFUSAL
===========================================================================

When `start_run` refuses OUTRIGHT (no `RunRecord` ever created -- e.g. a
plan-eligibility refusal), there is no `RunRecord` to reference, so
`IterationRecord.run_id` is cleared back to `None` and the bounded,
non-raw-log refusal messages are persisted instead, onto
`IterationRecord.execution_refusal_reasons` -- BEFORE the manager is ever
asked to evaluate that refusal (see `orch.orchestration_session.IterationRecord`).
If that evaluation itself returns `NEEDS_HUMAN_INPUT`, the session pauses
exactly like any other human-input pause (see "HUMAN INPUT AUTHORITY"
below); once `orch orchestrate-answer` records an answer and `orch
orchestrate-resume` re-enters, `_advance_evaluate` rebuilds the EXACT same
`ExecutionSummary` from `execution_refusal_reasons` -- NEVER from a
fabricated `RunRecord`, and NEVER by re-calling the worker, re-planning,
or re-attempting `start_run` -- and asks the manager again, now WITH the
human's answer. The manager's fresh decision is then handled by the
normal bounded-loop rules (`GOAL_COMPLETE`/`CANNOT_PROCEED`/another
`DELEGATE_TASK`), exactly as after any other evaluation.

===========================================================================
BOUNDED ITERATION
===========================================================================

`OrchestrationSession.max_iterations` (default 5, hard-capped at 20 via
`_clamp_max_iterations` -- a caller, including a malicious manager, can
never raise this beyond what Orch itself allows) is checked authoritatively
every time the manager's evaluation returns ANOTHER `DELEGATE_TASK`,
BEFORE the worker is ever invoked for it: if the budget is exhausted, that
decision is persisted (so a GUI/human can see what the manager WOULD have
done next) but the worker is never called and the session stops at
`ITERATION_LIMIT_REACHED`.

===========================================================================
REPEATED IDENTICAL TASK PROTECTION
===========================================================================

`_is_duplicate_delegate` compares a new `DELEGATE_TASK` decision's
`objective`/`instructions`/`expected_outcome`/`verification_expectations`/
`relevant_constraints` against the MOST RECENT iteration's own
`WorkerTask` (an exact structural comparison, never semantic/embedding
similarity -- deliberately conservative, see this milestone's
instructions). An exact repeat stops the session at
`DUPLICATE_TASK_DETECTED` rather than burning further iterations (and
provider calls) on a manager that is stuck.

===========================================================================
BOUNDED AUTONOMOUS REPAIR
===========================================================================

If an iteration's execution FAILS and rollback COMPLETES, the manager
still receives the real, observed failure and MAY delegate another
attempt ("try a different approach") -- this is allowed, and is exactly
what the bounded manager/worker loop IS: not a separate hidden repair
engine, just the same loop continuing, consuming one more iteration,
subject to the exact same `max_iterations` cap and duplicate-task guard
as any other iteration. If rollback is INCOMPLETE, the manager is never
even asked -- see "FAILURE / ROLLBACK" below.

===========================================================================
FAILURE / ROLLBACK
===========================================================================

An incomplete rollback (`ExecutionSummary.rollback_status == "incomplete"`)
stops the session at `ROLLBACK_INCOMPLETE` WITHOUT ever calling
`evaluate_result` -- the project is left execution-locked and
recovery-required, and asking the manager to keep planning over
unresolved project state would be actively unsafe. A human resolves it
via the EXISTING `orch recover`, exactly as for any other run.

===========================================================================
PROVIDER USAGE LIMIT / UNAVAILABILITY
===========================================================================

`ProviderStatus.UNAVAILABLE`/`USAGE_LIMITED`/`BILLING_UNCERTAIN`/
`AUTH_REQUIRED` (see `_PROVIDER_WAIT_STATUSES`) from EITHER the manager or
the worker durably pause the session at `WAITING_FOR_PROVIDER`, carrying a
`orch.orchestration_session.ProviderWaitInfo` (role, provider,
`invocation_type`, status, reason) identifying EXACTLY which call to
retry -- never silently converted into a generic failure, and never an
excuse to fall back to paid usage (this module never touches billing
policy at all; see `orch.providers.openai_manager`'s existing fail-closed
behavior, unchanged). `ProviderStatus.INVALID_RESPONSE`/`FAILED` are NOT
treated as provider-wait -- see "PROVIDER FAILURE VS USAGE WAIT": a
malformed AI response is a data-quality problem, not a capacity problem,
and is never auto-retried; it becomes the SAME hard `MANAGER_DECISION_INVALID`/
`MANAGER_PROVIDER_FAILED`/`WORKER_PROVIDER_FAILED` outcome the one-cycle
foundation already used (the router's own bounded same-provider retry for
`INVALID_RESPONSE` still applies BEFORE this module ever sees a final
status -- unchanged).

===========================================================================
APPROVAL -> ORCHESTRATION RESUME
===========================================================================

If the delegated work reaches `RunStatus.WAITING_FOR_APPROVAL`, `_drive`
stops immediately (`OrchestrationStatus.WAITING_FOR_APPROVAL`, carrying
`pending_run_id`/`pending_approval_id`) and never calls the manager --
identical to the one-cycle foundation. The difference now: once a human
resolves the pause via the EXISTING, UNCHANGED `orch approve`/`orch
reject`/`orch resume` commands, `orch orchestrate-resume` can continue.
`_advance_check_approval_resolution` re-loads the referenced `RunRecord`
fresh; if it is STILL `WAITING_FOR_APPROVAL`, nothing has changed yet and
resume stops again with the same message; once it reaches a terminal
state (via those EXISTING commands, never via anything in this module),
the durable `ExecutionSummary` is built from it and handed to
`evaluate_result` -- the worker/planning/execution stages for that
iteration are NEVER repeated.

===========================================================================
HUMAN INPUT AUTHORITY
===========================================================================

`orch orchestrate-answer` durably records a human's answer(s) to a
`NEEDS_HUMAN_INPUT` question as `orch.project_profile.HumanAnswer` entries
on `OrchestrationSession.human_answers` -- a SEPARATE, authoritative
channel from both `original_goal` (never edited) and any
`ManagerDecision` (still advisory). `orch orchestrate-resume` then passes
those answers to the manager via `ManagerGoalRequest.human_answers`/
`ManagerEvaluationRequest.human_answers`, rendered in their own explicitly
authoritative-but-not-permission-granting prompt block (see
`orch.providers.manager_prompt`'s "HUMAN ANSWERS" framing, mirroring
`orch.providers.prompt.build_reconciliation_prompt`'s identical posture
toward `orch init`'s human answers). A human answer can tell the manager
what to do -- exactly like the original goal -- but, exactly like the
original goal, it STILL cannot expand a permission, bypass approval or
billing, authorize outside-project access, or authorize modifying Orch's
own source; those remain entirely Orch's own policy, read from actual
target paths/action types, never from prompt content of any kind.

===========================================================================
WORKER-RAISED QUESTION ROUTING
===========================================================================

Distinct from "HUMAN INPUT AUTHORITY" above, which is entirely about
MANAGER-decided `NEEDS_HUMAN_INPUT`. A worker's PLAN can also carry
classified questions (`orch.plan_model.ProjectPlan.structured_questions`,
schema v3+ -- see `orch.question_classification`). Orch routes these
DETERMINISTICALLY, never asking the manager to judge the classification
itself (mirrors `orch.plan_permissions`'s "AI proposes, Orch alone decides"
posture):

  ROUTINE_IMPLEMENTATION / CAPABILITY_LIMITATION: never pauses the human.
      The plan proceeds to execution unchanged; each question is recorded,
      already resolved, on `OrchestrationSession.plan_questions` (see
      `_record_plan_questions`) -- "orch_conservative_default" for routine
      choices (the worker's own plan is the resolution), or
      "capability_handling" for a suspected capability gap (real gaps are
      still caught by the executor's own existing unsupported-action-type
      refusal machinery; the classification is evidence for the manager,
      never a new gate).

  HUMAN_DECISION_REQUIRED: pauses immediately and durably, exactly like a
      manager's `NEEDS_HUMAN_INPUT` (`AWAITING_HUMAN_INPUT`,
      `human_questions` set to the plan's own question text) -- but WITHOUT
      an extra manager round-trip, since the pause is Orch's own
      deterministic response to the classification, not a judgment call.
      `_advance_worker_completed` deliberately leaves `last.stage` at
      `WORKER_TASK_CREATED` (never `WORKER_COMPLETED`) in this case, so a
      resume after `submit_human_answers` re-enters the SAME function for
      the SAME worker task -- now with the human's answer threaded into the
      worker's OWN planning prompt (`PlanRequest.human_answers`, see
      `orch.providers.prompt.build_planning_prompt`), so the worker can
      actually resolve what it asked rather than being silently re-asked
      with no new information. `submit_human_answers` marks the matching
      `PersistedPlanQuestion` resolved (`resolution_source="human"`) by
      exact question-text match.

===========================================================================
CONVERGENCE ENFORCEMENT, NOT INFERENCE
===========================================================================

See `orch.convergence` for the fingerprinting/threshold primitives. Every
manager evaluation appends one `orch.orchestration_session.OrchestrationSession.convergence_log`
entry (`_do_evaluate`): a stable hash of the delegated objective, and a
before/after `orch.orchestration_evidence.OrchestrationEvidence` fingerprint
(IDs/timestamps excluded -- a new run ID alone is never "progress"). When
the last `NO_PROGRESS_THRESHOLD` entries share the same objective and none
show a material evidence delta, THAT SAME evaluation call (not a separate
extra round-trip) carries `force_convergence_notice=True`, telling the
manager plainly that it may not delegate another equivalent task. If the
manager still does -- an equivalent objective AND no material delta this
round either -- Orch refuses to dispatch it and ends the session
`CONVERGENCE_BLOCKED` (not resumable). Symmetric safeguard, never a
shortcut: this machinery can only ever BLOCK a repeat delegation or WARN
the manager; it never itself constructs `STAGE_COMPLETE`/`GOAL_ALREADY_COMPLETE`/
`CYCLE_COMPLETE` -- completion is reached only via a real manager decision
of that kind, exactly as everywhere else in this module.

===========================================================================
ORCH'S OBSERVED STATE IS AUTHORITATIVE (EVERY ITERATION)
===========================================================================

The session's final status is ALWAYS derived from Orch's OWN observation
of what actually happened -- a run's real `RunStatus`, whether rollback
actually completed -- never from what the manager merely claims, on ANY
iteration. A manager saying `GOAL_COMPLETE` after a failed final iteration
still yields `EXECUTION_FAILED`, never `CYCLE_COMPLETE`; an incomplete
rollback always yields `ROLLBACK_INCOMPLETE` regardless of what the
manager's evaluation says (it is never even asked -- see "FAILURE /
ROLLBACK").

===========================================================================
ORCHESTRATION-SESSION CONCURRENCY CLAIM
===========================================================================

`run_orchestration_cycle`, `resume_orchestration_cycle`, and
`submit_human_answers` ALL acquire the SAME project-wide operation claim
`orch.executor`'s `approve_run`/`reject_run`/`resume_run`/
`orch.crash_recovery.recover_run` already share (see `orch.executor`'s
"CONCURRENCY") -- reused via that module's own
`_claim_project_operation_or_refuse`, not reimplemented. This is
DELIBERATELY the SAME claim, not a second, session-scoped one: a
`recover`/`approve`/`reject`/`resume` in progress already legitimately
blocks an orchestration driver from touching the same project's execution
state, and vice versa.

`run_orchestration_cycle` holds it for its ENTIRE drive, not just a quick
check, even though a FRESH session can never collide with an EXISTING one
by `orchestration_id` -- because `OrchestrationStatus.RUNNING` is itself
resumable (see `OrchestrationStatus.is_resumable`'s docstring: it is
exactly what a crash leaves mid-iteration, so it must be resumable for
crash recovery to work at all), a session's on-disk status CAN
legitimately look resumable to a concurrent `orch orchestrate-resume`
call while THIS call is still actively driving it between saves. The
claim, not the status value, is what actually prevents that race.

`run_orchestration_cycle` acquires this claim BEFORE any `OrchestrationSession`
is ever created, identified by a freshly generated orchestration ID that
only becomes a real, persisted session's ID once the claim actually
succeeds. If the claim is already held, `run_orchestration_cycle` raises
`orch.errors.OrchestrationClaimHeldError` and creates NOTHING -- a fresh
orchestration attempt must never persist a session claiming `RUNNING` as
a stand-in for "never started because something else held the claim";
that would misrepresent a session that never actually ran as if a driver
were actively working it. See that function's own docstring.
"""

from __future__ import annotations

import dataclasses
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from orch.command_execution import DEFAULT_COMMAND_TIMEOUT_SECONDS
from orch.config import OrchConfig, load_config
from orch.convergence import (
    ConvergenceRecord,
    evidence_fingerprint,
    is_equivalent_objective,
    objective_fingerprint,
    should_force_convergence_evaluation,
)
from orch.decision_kind import DecisionKind, ManagerDecisionLike
from orch.diagnostic_text import bounded_diagnostic
from orch.errors import (
    OrchestrationClaimHeldError,
    OrchestrationNotFoundError,
    OrchestrationStateCorruptionError,
    RunNotFoundError,
    RunStateCorruptionError,
)
from orch.executor import (
    DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS,
    StartOutcome,
    _ClaimFailureKind,
    _claim_project_operation_or_refuse,
    start_run,
)
from orch.executor_capabilities import EXECUTOR_SUPPORTED_ACTION_TYPES
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import (
    DECISION_SCHEMA_FREEFORM,
    DECISION_SCHEMA_STAGE,
    DEFAULT_MAX_ITERATIONS,
    ExecutionSummary,
    IterationRecord,
    IterationStage,
    OrchestrationEventType,
    OrchestrationSession,
    OrchestrationStatus,
    PersistedPlanQuestion,
    ProviderUsageRecord,
    ProviderWaitInfo,
    RoadmapStageRef,
    new_event,
    new_orchestration_id,
    new_orchestration_session,
)
from orch.orchestration_evidence import OrchestrationEvidence, build_orchestration_evidence
from orch.orchestration_state import load_orchestration, save_orchestration
from orch.permissions import ActionType, PermissionEngine
from orch.process_liveness import check_process_liveness
from orch.project_init import build_provider_chain
from orch.project_loader import LoadedProject, load_initialized_project
from orch.project_planning import PlanningSession, finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_profile import HumanAnswer
from orch.project_snapshot import build_project_snapshot
from orch.runtime_env import reference_python_executable
from orch.providers.base import ProjectAnalyzer, ProviderStatus
from orch.question_classification import QuestionClassification
from orch.providers.manager_base import (
    ManagerEvaluationRequest,
    ManagerGoalRequest,
    ManagerProvider,
    ManagerResponse,
    StageManagerEvaluationRequest,
    StageManagerGoalRequest,
    StageManagerResponse,
)
from orch.recovery_claim import RecoveryClaim, RecoveryClaimOwnershipError, release_recovery_claim
from orch.roadmap_model import RoadmapDefinition
from orch.run_creation import new_run_id
from orch.run_loader import load_run
from orch.run_model import RunStatus
from orch.run_summary import FileChangeOutcome, summarize_file_changes
from orch.self_repository import is_orch_source_repository
from orch.stage_decision import StageManagerDecision
from orch.state import PlanStateWriteError, save_plan
from orch.verification_requirement import command_satisfies_requirement
from orch.worker_result import WorkerResult, WorkerResultKind, worker_result_from_plan_response
from orch.worker_task import WorkerTask, build_worker_task_from_decision, compose_advisory_decomposition_text

DEFAULT_MANAGER_TIMEOUT_SECONDS = 120.0
MAX_ITERATIONS_HARD_CAP = 20

# See module docstring "PROVIDER USAGE LIMIT / UNAVAILABILITY": these
# statuses represent a call that may well succeed later with NO code
# change -- capacity/auth/billing-verification conditions, never a
# response-quality problem. `INVALID_RESPONSE`/`FAILED` are deliberately
# excluded -- see "PROVIDER FAILURE VS USAGE WAIT".
_PROVIDER_WAIT_STATUSES: frozenset[ProviderStatus] = frozenset(
    {
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.USAGE_LIMITED,
        ProviderStatus.BILLING_UNCERTAIN,
        ProviderStatus.AUTH_REQUIRED,
    }
)

# Mirrors `orch.crash_recovery._TERMINAL_RUN_STATUSES` -- see module
# docstring "RESUME RULE FOR RESERVED RUN": a run in any OTHER status
# (`READY`/`RUNNING`) is still in flight and must never be started again.
_TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp_max_iterations(value: int) -> int:
    """Hard-cap `max_iterations` -- see module docstring "BOUNDED
    ITERATION". Applied ONLY at session-creation time (`run_orchestration_cycle`),
    never re-derived from anything a manager says; a manager cannot raise
    its own budget.
    """
    if value < 1:
        return 1
    if value > MAX_ITERATIONS_HARD_CAP:
        return MAX_ITERATIONS_HARD_CAP
    return value


def _default_manager(*, human_auto_reload_confirmed_off: bool = False) -> ManagerProvider:
    """Orch's default manager provider -- OpenAI/ChatGPT via the Codex CLI
    transport (see `orch.providers.openai_manager`). A local import avoids
    an unconditional dependency on the Codex-CLI-backed adapter for every
    caller of this module (mirrors `orch.project_init.build_provider_chain`'s
    lazy provider construction).

    `human_auto_reload_confirmed_off` is forwarded verbatim to
    `OpenAIManagerProvider` -- see that class's identical constructor
    parameter and `run_orchestration_cycle`'s `--confirm-auto-reload-off`
    wiring. Defaults to False (this adapter's own strict default,
    unchanged) when the caller does not explicitly opt in.
    """
    from orch.providers.openai_manager import OpenAIManagerProvider

    return OpenAIManagerProvider(human_auto_reload_confirmed_off=human_auto_reload_confirmed_off)


def _is_provider_wait_status(status: ProviderStatus) -> bool:
    return status in _PROVIDER_WAIT_STATUSES


# ---------------------------------------------------------------------------
# Small, shared mutation helpers.
# ---------------------------------------------------------------------------


@dataclass
class _Ctx:
    """Mutable, in-process bookkeeping for one driver call. `session` is
    reassigned after every durable state change; `save()` is the only
    place this module ever writes `.orch/state/orchestrations/*.json`.
    """

    orch_dir: Path
    session: OrchestrationSession

    def save(self) -> None:
        save_orchestration(self.orch_dir, self.session)

    def add_event(self, event_type: OrchestrationEventType, summary: str, **detail: str) -> None:
        self.session = dataclasses.replace(self.session, events=self.session.events + (new_event(event_type, summary, **detail),))


def _replace(session: OrchestrationSession, **changes: object) -> OrchestrationSession:
    return dataclasses.replace(session, **changes)


def _touch(ctx: _Ctx, **changes: object) -> None:
    ctx.session = dataclasses.replace(ctx.session, updated_at=_utc_now_iso(), **changes)


def _record_usage(ctx: _Ctx, *, provider: str, role: str, invocation_type: str, outcome: ProviderStatus) -> None:
    record = ProviderUsageRecord(
        provider=provider, role=role, invocation_type=invocation_type, at=_utc_now_iso(), outcome=outcome.value
    )
    ctx.session = _replace(ctx.session, provider_usage=ctx.session.provider_usage + (record,))


def _update_iteration(session: OrchestrationSession, iteration_number: int, **changes: object) -> OrchestrationSession:
    updated = tuple(
        dataclasses.replace(rec, updated_at=_utc_now_iso(), **changes) if rec.iteration_number == iteration_number else rec
        for rec in session.iterations
    )
    return dataclasses.replace(session, iterations=updated)


def _find_iteration(session: OrchestrationSession, iteration_number: int) -> IterationRecord | None:
    return next((rec for rec in session.iterations if rec.iteration_number == iteration_number), None)


def _finish(ctx: _Ctx, *, status: OrchestrationStatus, error_message: str = "", **changes: object) -> None:
    _touch(ctx, status=status, error_message=error_message, pending_provider_wait=None, **changes)
    ctx.add_event(OrchestrationEventType.ORCHESTRATION_STOPPED, f"Orchestration stopped: {status.value}.")
    ctx.save()


def _enter_provider_wait(
    ctx: _Ctx, *, role: str, provider: str, invocation_type: str, status: ProviderStatus, reason: str
) -> None:
    wait = ProviderWaitInfo(role=role, provider=provider, invocation_type=invocation_type, status=status.value, reason=reason)
    _touch(ctx, status=OrchestrationStatus.WAITING_FOR_PROVIDER, pending_provider_wait=wait)
    ctx.add_event(
        OrchestrationEventType.PROVIDER_WAIT_STARTED,
        f"Waiting on {role} provider ({invocation_type}): {status.value}.",
        role=role, provider=provider, invocation_type=invocation_type, status=status.value,
    )
    ctx.save()


def _fail_on_manager_response(ctx: _Ctx, response: ManagerResponse, *, stage: str) -> None:
    status = (
        OrchestrationStatus.MANAGER_DECISION_INVALID
        if response.status == ProviderStatus.INVALID_RESPONSE
        else OrchestrationStatus.MANAGER_PROVIDER_FAILED
    )
    event_type = (
        OrchestrationEventType.MANAGER_DECISION_INVALID
        if status == OrchestrationStatus.MANAGER_DECISION_INVALID
        else OrchestrationEventType.MANAGER_PROVIDER_FAILED
    )
    ctx.add_event(
        event_type,
        f"Manager could not {stage}: {response.status.value}.",
        provider=response.provider_name,
        status=response.status.value,
        diagnostic=bounded_diagnostic(response.diagnostic),
    )
    _finish(ctx, status=status, error_message=response.message or f"Manager failed to {stage}.")


def _find_worker_task(session: OrchestrationSession, task_id: str) -> WorkerTask:
    for task in session.worker_tasks:
        if task.task_id == task_id:
            return task
    raise OrchestrationStateCorruptionError(f"No WorkerTask found for task_id '{task_id}'.")


def _find_worker_result(session: OrchestrationSession, task_id: str) -> WorkerResult:
    for result in session.worker_results:
        if result.task_id == task_id:
            return result
    raise OrchestrationStateCorruptionError(f"No WorkerResult found for task_id '{task_id}'.")


def _is_duplicate_delegate(previous_task: WorkerTask, decision: ManagerDecisionLike) -> bool:
    """Exact structural duplicate detection ONLY -- see module docstring
    "REPEATED IDENTICAL TASK PROTECTION". Deliberately never attempts
    semantic/embedding similarity. Shared by both decision schemas via
    `.kind` (see `orch.decision_kind` module docstring).
    """
    if decision.kind != DecisionKind.DELEGATE:
        return False
    return (
        previous_task.objective == decision.objective
        and previous_task.instructions == decision.instructions
        and previous_task.expected_outcome == decision.expected_outcome
        and previous_task.verification_expectations == decision.verification_expectations
        and previous_task.relevant_constraints == decision.relevant_constraints
    )


def _current_human_answers(session: OrchestrationSession) -> tuple[HumanAnswer, ...]:
    """Human answers to include in the NEXT manager call -- see module
    docstring "HUMAN INPUT AUTHORITY". Only included when this session was
    durably `AWAITING_HUMAN_INPUT` and has since been answered (`orch
    orchestrate-answer` clears `human_questions` on recording -- see that
    function).
    """
    if session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT and not session.human_questions:
        return session.human_answers
    return ()


def _build_evidence(ctx: _Ctx, env: _DriveEnv) -> OrchestrationEvidence:
    """Compute this session's `OrchestrationEvidence` fresh, for the NEXT
    manager call -- see `orch.orchestration_evidence`'s module docstring
    "WHY COMPUTED, NOT PERSISTED". Loads every `RunRecord` this session's
    iterations reference; a run that fails to load (corrupt/missing) is
    silently skipped rather than raised -- evidence is advisory context for
    the manager, never itself authoritative control flow, so a broken
    single run must not prevent the manager call that might be needed to
    recover from exactly that problem.
    """
    runs: dict[str, object] = {}
    for iteration in ctx.session.iterations:
        if iteration.run_id is None or iteration.run_id in runs:
            continue
        try:
            runs[iteration.run_id] = load_run(env.loaded.orch_dir, iteration.run_id)
        except (RunNotFoundError, RunStateCorruptionError):
            continue
    return build_orchestration_evidence(ctx.session, runs)


def _build_execution_summary(run) -> ExecutionSummary:
    file_summary = summarize_file_changes(run)
    command_outcomes = []
    for step in run.steps:
        result = step.command_result
        if result is None:
            continue
        verdict = "passed" if (not result.timed_out and result.return_code == 0) else "failed"
        command_outcomes.append(f"{' '.join(result.argv)} -- {verdict}")

    rollback_status = ""
    unresolved: list[str] = []
    if file_summary.outcome == FileChangeOutcome.RESTORATION_INCOMPLETE:
        rollback_status = "incomplete"
        unresolved.append("File rollback did not fully complete; manual review required.")
    elif file_summary.outcome == FileChangeOutcome.RESTORED:
        rollback_status = "completed"
    elif file_summary.outcome == FileChangeOutcome.RETAINED:
        rollback_status = "not_applicable"
    else:
        rollback_status = "no_changes"

    if run.error_message:
        unresolved.append(run.error_message)

    approvals = tuple(a.approval_id for a in run.approval_requests)

    return ExecutionSummary(
        run_id=run.run_id,
        status=run.status.value,
        changed_paths=file_summary.changed_paths,
        command_outcomes=tuple(command_outcomes),
        rollback_status=rollback_status,
        approvals_encountered=approvals,
        unresolved_issues=tuple(unresolved),
    )


def _project_identity_matches(session: OrchestrationSession, project_root: Path) -> bool:
    """Mirrors `orch.executor._run_project_identity_matches` exactly."""
    try:
        session_root = Path(session.project_root).resolve()
    except OSError:
        return False
    resolved = Path(project_root).resolve()
    if os.name == "nt":
        session_root = Path(os.path.normcase(str(session_root)))
        resolved = Path(os.path.normcase(str(resolved)))
    return session_root == resolved


# ---------------------------------------------------------------------------
# Driver environment + the stage dispatcher.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StageDriveContext:
    """Fixed, session-lifetime context needed to drive a STAGE-MODE session
    -- see module docstring "SHARED DRIVE, DISTINCT DECISION SCHEMAS".
    Built once by `orch.roadmap_orchestrator` and threaded through
    `_DriveEnv.stage_context` for the lifetime of one stage attempt's
    `run_orchestration_cycle`/`resume_orchestration_cycle` call. Never
    consulted for FREEFORM sessions (`_DriveEnv.decision_schema ==
    DECISION_SCHEMA_FREEFORM`, `stage_context is None`).
    """

    roadmap: RoadmapDefinition
    current_stage_id: str
    stage_index: int
    roadmap_run_id: str
    capability_manifest: tuple[str, ...] = ()
    prior_stage_summaries: tuple[str, ...] = ()
    prior_attempt_notes: tuple[str, ...] = ()


@dataclass
class _DriveEnv:
    loaded: LoadedProject
    manager: ManagerProvider
    config: OrchConfig
    engine: PermissionEngine
    worker_plan_analyzers: list[ProjectAnalyzer] | None
    worker_change_generators: list | None
    manager_timeout_seconds: float
    planning_timeout_seconds: float
    command_timeout_seconds: float
    change_generation_timeout_seconds: float
    # See module docstring's `--confirm-auto-reload-off` wiring: forwarded
    # ONLY to a Codex worker-fallback analyzer built here when
    # `worker_plan_analyzers` was not caller-supplied -- never persisted,
    # never inferred, defaults to False (unchanged strict behavior).
    human_auto_reload_confirmed_off: bool = False
    # See `orch.orchestration_session.DECISION_SCHEMA_FREEFORM`/`_STAGE` and
    # `StageDriveContext` above -- picks which manager methods/request
    # types `_drive_initial_decision`/`_do_evaluate` use. `stage_context`
    # is non-`None` if and only if `decision_schema == DECISION_SCHEMA_STAGE`
    # (enforced by construction in `run_orchestration_cycle`/
    # `resume_orchestration_cycle`, never re-derived elsewhere).
    decision_schema: str = DECISION_SCHEMA_FREEFORM
    stage_context: StageDriveContext | None = None


def _drive(ctx: _Ctx, env: _DriveEnv) -> OrchestrationSession:
    """Perform exactly the next undone stage, repeatedly, until a stop
    condition (see module docstring "ITERATION STATE MODEL"). Shared,
    unmodified, by `run_orchestration_cycle` and `resume_orchestration_cycle`.
    """
    while True:
        session = ctx.session
        if not session.iterations:
            outcome = _drive_initial_decision(ctx, env)
        else:
            last = session.iterations[-1]
            if last.stage == IterationStage.DELEGATED:
                outcome = _advance_worker_task_created(ctx, env, last)
            elif last.stage == IterationStage.WORKER_TASK_CREATED:
                outcome = _advance_worker_completed(ctx, env, last)
            elif last.stage == IterationStage.WORKER_COMPLETED:
                outcome = _advance_reserve_run(ctx, env, last)
            elif last.stage == IterationStage.RUN_STARTED:
                outcome = _advance_run_started(ctx, env, last)
            elif last.stage == IterationStage.RUN_WAITING_FOR_APPROVAL:
                outcome = _advance_check_approval_resolution(ctx, env, last)
            elif last.stage == IterationStage.RUN_TERMINAL:
                outcome = _advance_evaluate(ctx, env, last)
            elif last.stage == IterationStage.EVALUATED and session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT:
                # This iteration's OWN evaluation is what asked for human
                # input (see module docstring "HUMAN INPUT AUTHORITY"); now
                # that it has been answered (`resume_orchestration_cycle`'s
                # pre-checks already require `human_questions` to be
                # empty), re-call `evaluate_result` FRESH, WITH the
                # answer -- never re-derive from the stale
                # `NEEDS_HUMAN_INPUT` decision the way the crash-recovery
                # branch below does.
                outcome = _advance_evaluate(ctx, env, last)
            else:  # EVALUATED (status RUNNING) -- reached ONLY on resume,
                # if a crash happened after the evaluation decision was
                # persisted but before the continue-or-stop branch itself
                # completed -- see module docstring "ITERATION STATE
                # MODEL" and `_branch_evaluation_outcome`'s docstring.
                # `last` is always `session.iterations[-1]`, so
                # `manager_decisions[-1]` is unambiguously the evaluation
                # decision that closed it. Never re-calls the manager;
                # re-derives the SAME branch from the already-persisted
                # decision.
                eval_decision = ctx.session.manager_decisions[-1]
                execution_ok = _execution_ok_for_iteration(env, last)
                outcome = _branch_evaluation_outcome(ctx, last, eval_decision, execution_ok=execution_ok)

        if outcome == "STOP":
            return ctx.session
        # else "CONTINUE"


def _drive_initial_decision(ctx: _Ctx, env: _DriveEnv) -> str:
    session = ctx.session
    human_answers = _current_human_answers(session)
    is_stage = env.decision_schema == DECISION_SCHEMA_STAGE

    ctx.add_event(OrchestrationEventType.MANAGER_REQUESTED, "Asking the manager to interpret the goal.")
    ctx.save()

    snapshot = build_project_snapshot(env.loaded.root)
    evidence = _build_evidence(ctx, env)
    if is_stage:
        assert env.stage_context is not None
        sc = env.stage_context
        goal_response: ManagerResponse | StageManagerResponse = env.manager.analyze_stage_goal(
            StageManagerGoalRequest(
                roadmap=sc.roadmap, current_stage_id=sc.current_stage_id, stage_index=sc.stage_index,
                project=env.loaded.profile, snapshot=snapshot, capability_manifest=sc.capability_manifest,
                prior_stage_summaries=sc.prior_stage_summaries, prior_attempt_notes=sc.prior_attempt_notes,
                timeout_seconds=env.manager_timeout_seconds, human_answers=human_answers, evidence=evidence,
            )
        )
    else:
        goal_response = env.manager.analyze_goal(
            ManagerGoalRequest(
                goal=session.original_goal, project=env.loaded.profile, snapshot=snapshot,
                timeout_seconds=env.manager_timeout_seconds, human_answers=human_answers, evidence=evidence,
            )
        )
    _record_usage(ctx, provider=goal_response.provider_name or env.manager.name, role="manager", invocation_type="analyze_goal", outcome=goal_response.status)

    if _is_provider_wait_status(goal_response.status):
        _enter_provider_wait(ctx, role="manager", provider=goal_response.provider_name or env.manager.name, invocation_type="analyze_goal", status=goal_response.status, reason=goal_response.message)
        return "STOP"

    if not goal_response.is_success or goal_response.decision is None:
        _fail_on_manager_response(ctx, goal_response, stage="interpret the goal")
        return "STOP"

    decision: ManagerDecisionLike = goal_response.decision
    ctx.session = _replace(ctx.session, manager_decisions=ctx.session.manager_decisions + (decision,), pending_provider_wait=None)
    ctx.add_event(
        OrchestrationEventType.MANAGER_DECISION_RECEIVED, f"Manager decided: {decision.decision_type.value}.",
        decision_type=decision.decision_type.value,
    )
    ctx.save()

    if decision.kind == DecisionKind.COMPLETE:
        complete_status = OrchestrationStatus.STAGE_ALREADY_COMPLETE if is_stage else OrchestrationStatus.GOAL_ALREADY_COMPLETE
        _finish(ctx, status=complete_status)
        return "STOP"
    if decision.kind == DecisionKind.NEEDS_HUMAN_INPUT:
        _finish(ctx, status=OrchestrationStatus.AWAITING_HUMAN_INPUT, human_questions=decision.questions)
        return "STOP"
    if decision.kind == DecisionKind.CANNOT_PROCEED:
        _finish(ctx, status=OrchestrationStatus.CANNOT_PROCEED, error_message=decision.reason)
        return "STOP"

    # DELEGATE -- this is iteration 1; no prior task to duplicate-check
    # against, and `max_iterations` is clamped to at least 1 at session
    # creation, so this can never itself immediately exceed budget.
    _allocate_iteration(ctx, decision)
    return "CONTINUE"


def _allocate_iteration(ctx: _Ctx, decision: ManagerDecisionLike) -> None:
    next_number = ctx.session.current_iteration + 1
    now = _utc_now_iso()
    record = IterationRecord(iteration_number=next_number, stage=IterationStage.DELEGATED, task_id=decision.task_id, started_at=now, updated_at=now)
    ctx.session = _replace(ctx.session, iterations=ctx.session.iterations + (record,), current_iteration=next_number, status=OrchestrationStatus.RUNNING)
    ctx.add_event(OrchestrationEventType.ITERATION_STARTED, f"Iteration {next_number} started: {decision.objective}", iteration=str(next_number), task_id=decision.task_id)
    ctx.save()


def _advance_worker_task_created(ctx: _Ctx, env: _DriveEnv, last: IterationRecord) -> str:
    decision = ctx.session.manager_decisions[-1]
    if decision.kind != DecisionKind.DELEGATE or decision.task_id != last.task_id:
        raise OrchestrationStateCorruptionError(
            f"Iteration {last.iteration_number} expected a delegating decision for task_id '{last.task_id}'."
        )
    task = build_worker_task_from_decision(
        decision, orchestration_id=ctx.session.orchestration_id, project_name=env.loaded.profile.project_name, project_root=str(env.loaded.root)
    )
    ctx.session = _replace(ctx.session, worker_tasks=ctx.session.worker_tasks + (task,))
    ctx.add_event(OrchestrationEventType.WORKER_TASK_CREATED, f"Worker task created: {task.objective}", task_id=task.task_id)
    ctx.session = _update_iteration(ctx.session, last.iteration_number, stage=IterationStage.WORKER_TASK_CREATED)
    ctx.save()
    return "CONTINUE"


def _record_plan_questions(
    ctx: _Ctx, *, task_id: str, plan_id: str, iteration: int, questions: tuple
) -> None:
    """Durably record every classified plan question from one worker plan
    -- see `orch.orchestration_session.PersistedPlanQuestion` and this
    milestone's "QUESTION CLASSIFICATION". A `ROUTINE_IMPLEMENTATION`/
    `CAPABILITY_LIMITATION` question is recorded ALREADY resolved (Orch's
    own deterministic, conservative mapping -- see module docstring
    "WORKER-RAISED QUESTION ROUTING"); a `HUMAN_DECISION_REQUIRED` one is
    recorded unresolved, pending a human answer via `submit_human_answers`
    (see `_resolve_plan_questions_from_human_answer`).
    """
    if not questions:
        return
    now = _utc_now_iso()
    records = []
    for question in questions:
        if question.classification == QuestionClassification.HUMAN_DECISION_REQUIRED:
            resolved, source, text = False, "", ""
        elif question.classification == QuestionClassification.CAPABILITY_LIMITATION:
            resolved, source, text = (
                True, "capability_handling",
                "Recorded as capability evidence for the manager; Orch's existing execution-refusal "
                "handling governs any actual capability gap.",
            )
        else:
            resolved, source, text = (
                True, "orch_conservative_default",
                "Routine implementation choice; Orch let the worker's own plan proceed as proposed.",
            )
        records.append(
            PersistedPlanQuestion(
                question_id=question.question_id, text=question.text, classification=question.classification,
                task_id=task_id, plan_id=plan_id, iteration=iteration, created_at=now,
                resolved=resolved, resolution_source=source, resolution_text=text,
            )
        )
    ctx.session = _replace(ctx.session, plan_questions=ctx.session.plan_questions + tuple(records))


_MUTATION_DISALLOWED_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {ActionType.CREATE_FILE, ActionType.EDIT_FILE, ActionType.DELETE_FILE, ActionType.CREATE_DIRECTORY}
)


def _verification_plan_violations(task: WorkerTask, plan: "ProjectPlan", *, python_executable: str) -> tuple[str, ...]:
    """Deterministic, Orch-owned check of a worker's PROPOSED plan against
    `task.required_commands`/`task.mutation_allowed` -- see
    `orch.verification_requirement`'s module docstring and this milestone's
    "MANAGER -> WORKER CONTRACT". Never trusts the worker's own claim that
    it complied; only an ACTUAL matching `command_spec` step counts as
    satisfying a required command.
    """
    violations: list[str] = []
    for requirement in task.required_commands:
        satisfied = any(
            step.command_spec is not None
            and command_satisfies_requirement(step.command_spec.argv, requirement, python_executable=python_executable)
            for step in plan.steps
        )
        if not satisfied:
            violations.append(f"Missing required verification command: {' '.join(requirement.argv)}")
    if not task.mutation_allowed:
        offending = tuple(s.step_id for s in plan.steps if s.proposed_action_type in _MUTATION_DISALLOWED_ACTION_TYPES)
        if offending:
            violations.append(
                "This is a read-only verification task; disallowed mutation step(s) will be removed before "
                f"execution: {', '.join(offending)}."
            )
    return tuple(violations)


def _strip_disallowed_mutation_steps(plan: "ProjectPlan") -> "ProjectPlan":
    kept = tuple(s for s in plan.steps if s.proposed_action_type not in _MUTATION_DISALLOWED_ACTION_TYPES)
    return dataclasses.replace(plan, steps=kept)


def _verification_replan_feedback(violations: tuple[str, ...]) -> str:
    lines = ["Your previous plan did not satisfy this task's required verification contract:"]
    lines.extend(f"  - {v}" for v in violations)
    lines.append(
        "Propose a NEW plan that includes every required verification command exactly as specified (only the "
        "interpreter itself may be a bare 'python'/'python3') and, if this is a read-only verification task, "
        "contains no create/edit/delete/directory-mutation step."
    )
    return "\n".join(lines)


def _advance_worker_completed(ctx: _Ctx, env: _DriveEnv, last: IterationRecord) -> str:
    task = _find_worker_task(ctx.session, last.task_id)
    advisory_text = compose_advisory_decomposition_text(task)
    # `supported_action_types` is always supplied here (both freeform and
    # roadmap modes) -- orchestration always intends to EXECUTE what it
    # delegates, so the worker's planning prompt advertises only what
    # `orch.executor` can actually run (see
    # `orch.executor_capabilities`'s module docstring for the TaskFlow
    # root-cause this directly fixes).
    #
    # `human_answers` is always the session's cumulative answers -- see
    # module docstring "WORKER-RAISED QUESTION ROUTING": if a PRIOR call to
    # this same function paused for a `human_decision_required` plan
    # question (never advancing `last.stage` past `WORKER_TASK_CREATED`),
    # a resume re-enters HERE, now with the human's answer available to the
    # worker so it can actually resolve what it asked instead of being
    # asked again with no new information.
    planning_session: PlanningSession = prepare_planning_session(
        env.loaded.root, ctx.session.original_goal, advisory_decomposition=advisory_text,
        supported_action_types=EXECUTOR_SUPPORTED_ACTION_TYPES,
        human_answers=_current_human_answers(ctx.session),
    )

    ctx.add_event(OrchestrationEventType.WORKER_REQUESTED, "Asking the worker to propose an implementation.", task_id=task.task_id)
    ctx.save()

    resolved_worker_analyzers = (
        env.worker_plan_analyzers
        if env.worker_plan_analyzers is not None
        else build_provider_chain(env.config, human_auto_reload_confirmed_off=env.human_auto_reload_confirmed_off)
    )
    routed = run_planning_with_fallback(
        planning_session, analyzers=resolved_worker_analyzers, config=env.config, timeout_seconds=env.planning_timeout_seconds
    )
    worker_provider_name = routed.provider_name or (resolved_worker_analyzers[0].name if resolved_worker_analyzers else "")
    # Record EVERY provider attempt the router made for this call (see
    # `orch.worker_result`'s "provider_attempts"/"fallback_reason"), not
    # just the winner -- so `session.provider_usage` is a complete,
    # chronological audit trail a GUI can render as "Claude usage
    # unavailable -> Codex fallback -> Codex used successfully" without
    # parsing any log.
    if routed.attempts:
        for attempt in routed.attempts:
            _record_usage(ctx, provider=attempt.provider_name, role="worker", invocation_type="plan", outcome=attempt.status)
    else:
        _record_usage(ctx, provider=worker_provider_name, role="worker", invocation_type="plan", outcome=routed.status)

    if _is_provider_wait_status(routed.status):
        _enter_provider_wait(ctx, role="worker", provider=worker_provider_name, invocation_type="plan", status=routed.status, reason=routed.message)
        return "STOP"

    if not routed.success or routed.plan is None:
        worker_result = worker_result_from_plan_response(task.task_id, routed, plan_id=None)
        ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
        ctx.add_event(
            OrchestrationEventType.WORKER_RESULT_RECEIVED,
            "Worker could not produce a plan.",
            kind=worker_result.kind.value,
            provider=worker_result.provider_name,
            diagnostic=bounded_diagnostic(worker_result.diagnostic),
        )
        _finish(ctx, status=OrchestrationStatus.WORKER_PROVIDER_FAILED, error_message=worker_result.message)
        return "STOP"

    violations = _verification_plan_violations(task, routed.plan, python_executable=reference_python_executable())
    if violations:
        # ONE bounded, same-iteration, worker-only replan with EXACT
        # structured feedback -- never a second full manager round-trip,
        # and never a third attempt -- see this milestone's "MANAGER ->
        # WORKER CONTRACT" / "do not burn iterations discovering this".
        ctx.add_event(
            OrchestrationEventType.WORKER_REQUESTED,
            "Worker's plan did not satisfy its required verification contract; asking it to replan once.",
            task_id=task.task_id,
        )
        ctx.save()
        replan_session = prepare_planning_session(
            env.loaded.root, ctx.session.original_goal,
            advisory_decomposition=advisory_text + "\n\n" + _verification_replan_feedback(violations),
            supported_action_types=EXECUTOR_SUPPORTED_ACTION_TYPES,
            human_answers=_current_human_answers(ctx.session),
        )
        retry_routed = run_planning_with_fallback(
            replan_session, analyzers=resolved_worker_analyzers, config=env.config, timeout_seconds=env.planning_timeout_seconds
        )
        if retry_routed.attempts:
            for attempt in retry_routed.attempts:
                _record_usage(ctx, provider=attempt.provider_name, role="worker", invocation_type="plan", outcome=attempt.status)
        else:
            _record_usage(ctx, provider=retry_routed.provider_name or worker_provider_name, role="worker", invocation_type="plan", outcome=retry_routed.status)

        if retry_routed.success and retry_routed.plan is not None:
            routed = retry_routed
            worker_provider_name = retry_routed.provider_name or worker_provider_name
            violations = _verification_plan_violations(task, routed.plan, python_executable=reference_python_executable())
        # If the retry itself produced no usable plan (provider wait/hard
        # failure), keep the ORIGINAL `routed` -- an imperfect plan the
        # manager can still evaluate beats discarding it for a worse
        # outcome. `violations` (from the ORIGINAL plan) is preserved as-is
        # in that case, still surfaced below.

    if not task.mutation_allowed and any(
        s.proposed_action_type in _MUTATION_DISALLOWED_ACTION_TYPES for s in routed.plan.steps
    ):
        # Deterministically reject (never merely discourage) any mutation
        # step in a read-only verification task -- see this milestone's
        # "NO-FILE-CHANGE VERIFICATION". Applied AFTER the bounded replan
        # above so a compliant retry never has anything stripped.
        routed = dataclasses.replace(routed, plan=_strip_disallowed_mutation_steps(routed.plan))

    decisions, persisted_plan = finalize_plan(planning_session, routed)
    try:
        save_plan(env.loaded.orch_dir, persisted_plan)
    except PlanStateWriteError as exc:
        kind = worker_result_from_plan_response(task.task_id, routed, plan_id=None).kind
        worker_result = WorkerResult(task_id=task.task_id, kind=kind, provider_name=routed.provider_name or "", message=f"Worker plan could not be saved: {exc}")
        ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
        _finish(ctx, status=OrchestrationStatus.WORKER_PROVIDER_FAILED, error_message=worker_result.message)
        return "STOP"

    ctx.session = _replace(ctx.session, plan_ids=ctx.session.plan_ids + (persisted_plan.plan_id,))
    ctx.add_event(OrchestrationEventType.PLAN_PERSISTED, "Worker's plan saved.", plan_id=persisted_plan.plan_id)

    _record_plan_questions(
        ctx, task_id=task.task_id, plan_id=persisted_plan.plan_id, iteration=last.iteration_number,
        questions=persisted_plan.plan.structured_questions,
    )

    worker_result = worker_result_from_plan_response(task.task_id, routed, plan_id=persisted_plan.plan_id)
    if violations:
        # Make the gap STRUCTURED AND VISIBLE to the manager's NEXT
        # evaluation (`ManagerEvaluationRequest`/`StageManagerEvaluationRequest.worker_result`)
        # -- never silently repeated/hidden. This is what lets a single
        # subsequent evaluation be immediately actionable instead of the
        # manager rediscovering the same gap from zero.
        note = " ".join(violations)
        worker_result = dataclasses.replace(
            worker_result, message=f"{worker_result.message} {note}".strip() if worker_result.message else note
        )

    if persisted_plan.plan.has_blocking_questions:
        # A HUMAN_DECISION_REQUIRED plan question -- Orch enforces the
        # pause deterministically (see module docstring "WORKER-RAISED
        # QUESTION ROUTING"), never asking the manager whether this counts
        # as consequential. `last.stage` is deliberately left at
        # `WORKER_TASK_CREATED` (never advanced to `WORKER_COMPLETED`), so
        # a resume after the human answers re-enters this SAME function --
        # see `_record_plan_questions` and the `human_answers` wiring
        # above.
        worker_result = dataclasses.replace(worker_result, kind=WorkerResultKind.NEEDS_MORE_CONTEXT)
        ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
        ctx.add_event(
            OrchestrationEventType.WORKER_RESULT_RECEIVED,
            "Worker's plan raised a question requiring human input.",
            plan_id=persisted_plan.plan_id, kind=worker_result.kind.value,
        )
        _finish(ctx, status=OrchestrationStatus.AWAITING_HUMAN_INPUT, human_questions=persisted_plan.plan.blocking_question_texts)
        return "STOP"

    ctx.session = _replace(ctx.session, worker_results=ctx.session.worker_results + (worker_result,))
    ctx.add_event(OrchestrationEventType.WORKER_RESULT_RECEIVED, "Worker proposed a plan.", plan_id=persisted_plan.plan_id)
    ctx.session = _update_iteration(ctx.session, last.iteration_number, stage=IterationStage.WORKER_COMPLETED, plan_id=persisted_plan.plan_id)
    ctx.save()
    return "CONTINUE"


def _advance_reserve_run(ctx: _Ctx, env: _DriveEnv, last: IterationRecord) -> str:
    """Durably reserve this iteration's run ID BEFORE `start_run` is ever
    called -- see module docstring "DURABLY RESERVE RUN ID BEFORE
    EXECUTION". The ID is generated by Orch itself (`orch.run_creation.new_run_id`,
    the SAME generator `start_run` would otherwise use internally), never
    by a provider, and persisted (stage `RUN_STARTED`, `run_id` set to the
    reservation) BEFORE any execution attempt -- so a crash between
    "reserved" and "executed" always leaves an unambiguous, resumable
    marker instead of a silent gap a later resume might otherwise
    re-execute into. See `_advance_run_started` for how a resume honors
    this reservation.
    """
    plan_id = last.plan_id
    assert plan_id is not None  # guaranteed by WORKER_COMPLETED

    reserved_run_id = new_run_id()
    ctx.session = _update_iteration(
        ctx.session, last.iteration_number, stage=IterationStage.RUN_STARTED, run_id=reserved_run_id
    )
    ctx.add_event(
        OrchestrationEventType.RUN_STARTED, "Reserved a run ID for the worker's plan.",
        plan_id=plan_id, run_id=reserved_run_id,
    )
    ctx.save()
    return "CONTINUE"


def _advance_run_started(ctx: _Ctx, env: _DriveEnv, last: IterationRecord) -> str:
    """Honor this iteration's reservation (`_advance_reserve_run`) -- see
    module docstring "RESUME RULE FOR RESERVED RUN". Reached both
    immediately after reservation (the normal case) AND on a resume that
    lands back on stage `RUN_STARTED` -- in the latter case, NEVER infers
    what happened from the project's fingerprint; only an actual
    `RunRecord` lookup for the EXACT reserved ID (or already-persisted
    refusal evidence) decides what to do next.
    """
    plan_id = last.plan_id
    assert plan_id is not None  # guaranteed by WORKER_COMPLETED

    if last.execution_refusal_reasons is not None:
        # The refusal already durably concluded this iteration's execution
        # attempt on an earlier call (only the evaluation that follows it
        # did not finish) -- see module docstring "HUMAN INPUT AFTER
        # EXECUTION REFUSAL". Re-derive the SAME summary and evaluate;
        # never call `start_run` again.
        return _advance_evaluate(ctx, env, last)

    reserved_run_id = last.run_id
    assert reserved_run_id is not None  # guaranteed by _advance_reserve_run

    try:
        existing_run = load_run(env.loaded.orch_dir, reserved_run_id)
    except RunNotFoundError:
        existing_run = None  # CASE D: execution never durably began -- safe to attempt with this exact ID.
    except RunStateCorruptionError as exc:
        # CASE E: fail closed -- never create a replacement run with this ID.
        raise OrchestrationStateCorruptionError(
            f"Iteration {last.iteration_number}'s reserved run '{reserved_run_id}' exists but is unreadable: {exc}"
        ) from exc

    if existing_run is not None:
        # CASES A/B/C -- a RunRecord already exists for this exact
        # reservation; never start a second one for it.
        return _advance_from_reserved_run(ctx, last, existing_run)

    ctx.add_event(
        OrchestrationEventType.RUN_STARTED, "Starting execution of the worker's plan.",
        plan_id=plan_id, run_id=reserved_run_id,
    )
    ctx.save()

    start_outcome: StartOutcome = start_run(
        env.loaded.root, plan_id, run_id=reserved_run_id, change_generators=env.worker_change_generators, config=env.config,
        engine=env.engine, command_timeout_seconds=env.command_timeout_seconds, change_generation_timeout_seconds=env.change_generation_timeout_seconds,
    )

    if not start_outcome.started:
        # No durable RunRecord was ever created under the reservation --
        # clear it back to `None` and persist the bounded refusal evidence
        # instead (see `IterationRecord.execution_refusal_reasons`), then
        # evaluate immediately, in this same call.
        refusals = start_outcome.eligibility.refusals
        refusal_reasons = tuple(r.message for r in refusals)
        refusal_codes = tuple(r.code.value for r in refusals)
        unsupported_action_types = tuple(
            sorted({a.value for r in refusals for a in r.unsupported_action_types})
        )
        ctx.session = _update_iteration(
            ctx.session, last.iteration_number, run_id=None, execution_refusal_reasons=refusal_reasons,
            execution_refusal_codes=refusal_codes, unsupported_action_types=unsupported_action_types or None,
        )
        ctx.add_event(OrchestrationEventType.RUN_REFUSED, "Orch refused to start the worker's plan.", reasons="; ".join(refusal_reasons))
        ctx.save()
        summary = ExecutionSummary(
            run_id=None, status="refused", refusal_reasons=refusal_reasons, unsupported_action_types=unsupported_action_types
        )
        return _do_evaluate(ctx, env, last, summary)

    run = start_outcome.run
    assert run is not None
    assert run.run_id == reserved_run_id  # start_run must never substitute a different ID for a caller-supplied one
    return _advance_from_reserved_run(ctx, last, run)


def _advance_from_reserved_run(ctx: _Ctx, last: IterationRecord, run) -> str:
    """Branch on a `RunRecord`'s CURRENT status for `last`'s reserved run
    -- shared by a just-completed `start_run` call and by resuming
    straight into an ALREADY-existing reserved run (see module docstring
    "RESUME RULE FOR RESERVED RUN", cases A-C). Never creates or starts a
    second run for this iteration.

    `session.run_ids` records this run ID the FIRST time this function
    ever sees it -- whether that is right after `start_run` just returned
    it, or on a LATER resume that discovers it already existed (CASE A/B)
    because the orchestrator's own bookkeeping crashed before it could
    append it the first time (see module docstring "DURABLY RESERVE RUN ID
    BEFORE EXECUTION"). Idempotent by construction: once appended, a
    resume can never dispatch back into this same iteration's run again
    (see `_drive`'s dispatch table), so there is nothing to re-guard here.
    """
    if run.run_id not in ctx.session.run_ids:
        ctx.session = _replace(ctx.session, run_ids=ctx.session.run_ids + (run.run_id,))

    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        # CASE B: an existing approval pause -- treat exactly like the
        # normal approval-pause path; never create another run.
        current_id = run.current_step_id
        step_state = next((s for s in run.steps if s.step_id == current_id), None) if current_id is not None else None
        approval_id = step_state.approval_id if step_state is not None else None
        ctx.add_event(OrchestrationEventType.RUN_WAITING_FOR_APPROVAL, "Execution paused for human approval.", run_id=run.run_id, approval_id=approval_id or "")
        ctx.session = _update_iteration(ctx.session, last.iteration_number, stage=IterationStage.RUN_WAITING_FOR_APPROVAL, run_id=run.run_id)
        _finish(ctx, status=OrchestrationStatus.WAITING_FOR_APPROVAL, pending_run_id=run.run_id, pending_approval_id=approval_id)
        return "STOP"

    if run.status in _TERMINAL_RUN_STATUSES:
        # CASE A: already terminal -- load it, do not start it again, and
        # advance toward manager evaluation exactly as if this call had
        # just executed it.
        event_type = OrchestrationEventType.RUN_SUCCEEDED if run.status == RunStatus.SUCCEEDED else OrchestrationEventType.RUN_FAILED
        ctx.add_event(event_type, f"Run finished: {run.status.value}.", run_id=run.run_id)
        ctx.session = _update_iteration(ctx.session, last.iteration_number, stage=IterationStage.RUN_TERMINAL, run_id=run.run_id)
        ctx.save()
        return "CONTINUE"

    # CASE C: still `READY`/`RUNNING` -- never start another run for this
    # reserved ID. The execution lock and `orch.crash_recovery` machinery
    # already govern what happens to an in-flight run; fail closed here
    # and let a human resolve it via `orch recover`, exactly like any
    # other stuck execution lock.
    _touch(ctx)
    ctx.save()
    return "STOP"


def _advance_check_approval_resolution(ctx: _Ctx, env: _DriveEnv, last: IterationRecord) -> str:
    """Reached ONLY on resume -- see module docstring "APPROVAL ->
    ORCHESTRATION RESUME". Never executes/resumes the RUN itself; that is
    exclusively the job of the EXISTING `orch approve`/`orch reject`/`orch
    resume` commands.
    """
    assert last.run_id is not None
    run = load_run(env.loaded.orch_dir, last.run_id)

    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        # Nothing has changed -- still genuinely waiting on a human.
        _touch(ctx)
        ctx.save()
        return "STOP"

    event_type = OrchestrationEventType.RUN_SUCCEEDED if run.status == RunStatus.SUCCEEDED else OrchestrationEventType.RUN_FAILED
    ctx.add_event(event_type, f"Run finished: {run.status.value}.", run_id=run.run_id)
    ctx.session = _update_iteration(ctx.session, last.iteration_number, stage=IterationStage.RUN_TERMINAL, run_id=run.run_id)
    ctx.session = _replace(ctx.session, status=OrchestrationStatus.RUNNING, pending_run_id=None, pending_approval_id=None)
    ctx.save()
    return "CONTINUE"


def _resolve_execution_summary(env: _DriveEnv, last: IterationRecord) -> ExecutionSummary:
    """Rebuild the SAME durable `ExecutionSummary` for an iteration whose
    execution attempt already concluded -- either a real `RunRecord`
    (referenced by `run_id`) or a persisted execution refusal (see
    `IterationRecord.execution_refusal_reasons` and module docstring
    "HUMAN INPUT AFTER EXECUTION REFUSAL") -- NEVER re-derived from
    anything transient like the project's current fingerprint. Exactly
    one of the two is ever set once an iteration's execution attempt has
    concluded; neither being set means it has not concluded yet, which is
    a state-machine bug, not a valid input here.
    """
    if last.execution_refusal_reasons is not None:
        return ExecutionSummary(
            run_id=None, status="refused", refusal_reasons=last.execution_refusal_reasons,
            unsupported_action_types=last.unsupported_action_types or (),
        )
    if last.run_id is not None:
        run = load_run(env.loaded.orch_dir, last.run_id)
        return _build_execution_summary(run)
    raise OrchestrationStateCorruptionError(
        f"Iteration {last.iteration_number} has neither a run_id nor refusal evidence to evaluate."
    )


def _advance_evaluate(ctx: _Ctx, env: _DriveEnv, last: IterationRecord) -> str:
    summary = _resolve_execution_summary(env, last)
    return _do_evaluate(ctx, env, last, summary)


def _capability_blocked_message(unsupported_action_types: tuple[str, ...]) -> str:
    supported = ", ".join(sorted(a.value for a in EXECUTOR_SUPPORTED_ACTION_TYPES))
    unsupported = ", ".join(unsupported_action_types)
    return (
        f"Orch needs a capability it does not currently support: {unsupported}. This was required on two "
        f"consecutive iterations, so Orch is stopping rather than retrying further. Supported action types: "
        f"{supported}."
    )


def _do_evaluate(ctx: _Ctx, env: _DriveEnv, last: IterationRecord, summary: ExecutionSummary) -> str:
    """Manager post-result evaluation, then decide whether the bounded
    loop continues -- see module docstring "ORCH'S OBSERVED STATE IS
    AUTHORITATIVE (EVERY ITERATION)" and "FAILURE / ROLLBACK".
    """
    if summary.rollback_status == "incomplete":
        _finish(ctx, status=OrchestrationStatus.ROLLBACK_INCOMPLETE, error_message="File rollback did not fully complete.")
        return "STOP"

    # BOUNDED CAPABILITY BLOCKING: if THIS iteration's refusal needed a
    # capability the executor does not support, AND the immediately
    # PREVIOUS iteration's refusal needed the SAME capability (a
    # non-empty intersection, not merely "both were unsupported"), stop
    # here -- WITHOUT ever asking the manager a third time about it. A
    # single occurrence (or a DIFFERENT missing capability than last
    # time) still flows to the manager below as one ordinary evaluation
    # (one capability-aware replan per distinct missing capability) --
    # see this milestone's "UNSUPPORTED CAPABILITY HANDLING". Shared by
    # both decision schemas: this is purely about executor-observed
    # refusal data, unrelated to which manager decision type produced
    # the delegation.
    if summary.unsupported_action_types:
        previous = _find_iteration(ctx.session, last.iteration_number - 1)
        if previous is not None and previous.unsupported_action_types and (
            set(previous.unsupported_action_types) & set(summary.unsupported_action_types)
        ):
            ctx.add_event(
                OrchestrationEventType.CAPABILITY_BLOCKED,
                f"Unsupported capability required on two consecutive iterations: {', '.join(summary.unsupported_action_types)}.",
                unsupported_action_types=", ".join(summary.unsupported_action_types),
            )
            _finish(ctx, status=OrchestrationStatus.BLOCKED_CAPABILITY, error_message=_capability_blocked_message(summary.unsupported_action_types))
            return "STOP"

    task = _find_worker_task(ctx.session, last.task_id)
    worker_result = _find_worker_result(ctx.session, last.task_id)
    execution_ok = summary.status == RunStatus.SUCCEEDED.value

    human_answers = _current_human_answers(ctx.session)
    is_stage = env.decision_schema == DECISION_SCHEMA_STAGE

    ctx.add_event(OrchestrationEventType.MANAGER_EVALUATION_REQUESTED, "Asking the manager to evaluate the result.")
    ctx.save()

    evidence = _build_evidence(ctx, env)
    # CONVERGENCE ENFORCEMENT, NOT INFERENCE: `force_notice` is computed
    # from the log AS IT STANDS BEFORE this call -- see module docstring
    # "WORKER-RAISED QUESTION ROUTING" for the analogous "Orch decides
    # deterministically" posture. Warning the manager here (rather than
    # inserting a SEPARATE extra round-trip afterward) means the forced
    # check never costs an additional bounded iteration: this SAME
    # evaluation call already carries the notice when warranted.
    force_notice = should_force_convergence_evaluation(ctx.session.convergence_log)
    if is_stage:
        assert env.stage_context is not None
        sc = env.stage_context
        eval_response: ManagerResponse | StageManagerResponse = env.manager.evaluate_stage_result(
            StageManagerEvaluationRequest(
                roadmap=sc.roadmap, current_stage_id=sc.current_stage_id, stage_index=sc.stage_index,
                original_goal=ctx.session.original_goal, delegated_task=task, worker_result=worker_result,
                execution_summary=summary, project=env.loaded.profile, capability_manifest=sc.capability_manifest,
                timeout_seconds=env.manager_timeout_seconds, human_answers=human_answers, evidence=evidence,
                force_convergence_notice=force_notice,
            )
        )
    else:
        eval_response = env.manager.evaluate_result(
            ManagerEvaluationRequest(
                original_goal=ctx.session.original_goal, delegated_task=task, worker_result=worker_result, execution_summary=summary,
                project=env.loaded.profile, timeout_seconds=env.manager_timeout_seconds, human_answers=human_answers,
                evidence=evidence, force_convergence_notice=force_notice,
            )
        )
    _record_usage(ctx, provider=eval_response.provider_name or env.manager.name, role="manager", invocation_type="evaluate_result", outcome=eval_response.status)

    if _is_provider_wait_status(eval_response.status):
        _enter_provider_wait(ctx, role="manager", provider=eval_response.provider_name or env.manager.name, invocation_type="evaluate_result", status=eval_response.status, reason=eval_response.message)
        return "STOP"

    if not eval_response.is_success or eval_response.decision is None:
        _fail_on_manager_response(ctx, eval_response, stage="evaluate the result")
        return "STOP"

    eval_decision: ManagerDecisionLike = eval_response.decision
    ctx.session = _replace(ctx.session, manager_decisions=ctx.session.manager_decisions + (eval_decision,), pending_provider_wait=None)
    ctx.add_event(
        OrchestrationEventType.MANAGER_EVALUATION_RECEIVED, f"Manager evaluation: {eval_decision.decision_type.value}.",
        decision_type=eval_decision.decision_type.value,
    )

    previous_fingerprint = (
        ctx.session.convergence_log[-1].evidence_fingerprint_after
        if ctx.session.convergence_log
        else evidence_fingerprint(OrchestrationEvidence().to_fingerprint_payload())
    )
    current_fingerprint = evidence_fingerprint(evidence.to_fingerprint_payload())
    convergence_record = ConvergenceRecord(
        iteration=last.iteration_number,
        objective_fingerprint=objective_fingerprint(task.objective, task.instructions),
        evidence_fingerprint_before=previous_fingerprint,
        evidence_fingerprint_after=current_fingerprint,
        material_delta=previous_fingerprint != current_fingerprint,
        manager_decision_kind=eval_decision.kind.value,
    )

    if (
        force_notice
        and eval_decision.kind == DecisionKind.DELEGATE
        and not convergence_record.material_delta
        and is_equivalent_objective(eval_decision.objective, eval_decision.instructions, ctx.session.convergence_log)
    ):
        # CONVERGENCE BLOCK: Orch warned the manager (this call carried
        # `force_convergence_notice=True`), the manager still proposed an
        # equivalent delegation, AND this round produced no material
        # evidence progress either. Orch refuses to dispatch it -- never
        # itself inferring completion (see module docstring "CONVERGENCE
        # ENFORCEMENT, NOT INFERENCE"); a human may review the accumulated
        # evidence and start a FRESH session if warranted.
        ctx.session = _replace(ctx.session, convergence_log=ctx.session.convergence_log + (convergence_record,))
        ctx.add_event(
            OrchestrationEventType.ITERATION_COMPLETED,
            "Convergence blocked: manager repeated equivalent work after a forced convergence notice.",
            iteration=str(last.iteration_number), objective=bounded_diagnostic(eval_decision.objective),
        )
        _finish(
            ctx, status=OrchestrationStatus.CONVERGENCE_BLOCKED,
            error_message=(
                "Orch stopped delegating: the manager repeated substantially the same task after being told "
                "no material evidence progress had occurred. A human should review the accumulated evidence "
                "and either resolve the blocker or start a fresh session."
            ),
        )
        return "STOP"

    ctx.session = _replace(ctx.session, convergence_log=ctx.session.convergence_log + (convergence_record,))
    ctx.session = _update_iteration(ctx.session, last.iteration_number, stage=IterationStage.EVALUATED)
    ctx.add_event(OrchestrationEventType.ITERATION_COMPLETED, f"Iteration {last.iteration_number} completed.", iteration=str(last.iteration_number))
    ctx.save()

    return _branch_evaluation_outcome(ctx, last, eval_decision, execution_ok=execution_ok, unresolved_issues=summary.unresolved_issues, refusal_reasons=summary.refusal_reasons)


def _branch_evaluation_outcome(
    ctx: _Ctx, last: IterationRecord, eval_decision: ManagerDecisionLike, *, execution_ok: bool,
    unresolved_issues: tuple[str, ...] = (), refusal_reasons: tuple[str, ...] = (),
) -> str:
    """Decide what happens after ONE iteration's evaluation decision is
    already durably persisted (`last.stage == EVALUATED`) -- shared by
    `_do_evaluate` (the normal, same-call path) and the `_drive` dispatcher's
    `EVALUATED` case (reached ONLY on resume, if a crash happened after the
    evaluation was persisted but before this branching decision itself
    completed -- see module docstring "ITERATION STATE MODEL"). Never
    re-emits `MANAGER_EVALUATION_RECEIVED`/`ITERATION_COMPLETED` -- those
    already happened before this is ever called.

    Reads `ctx.session.decision_schema` (a persisted, session-lifetime
    fact) rather than taking an `env`/`is_stage` parameter -- this
    function is also reached on resume with no `_DriveEnv` construction
    freshly available at this exact call site's dispatch layer, and the
    session already durably knows which schema it is.
    """
    task = _find_worker_task(ctx.session, last.task_id)
    is_stage = ctx.session.decision_schema == DECISION_SCHEMA_STAGE

    if eval_decision.kind == DecisionKind.NEEDS_HUMAN_INPUT:
        _finish(ctx, status=OrchestrationStatus.AWAITING_HUMAN_INPUT, human_questions=eval_decision.questions)
        return "STOP"
    if eval_decision.kind == DecisionKind.CANNOT_PROCEED:
        _finish(ctx, status=OrchestrationStatus.CANNOT_PROCEED, error_message=eval_decision.reason)
        return "STOP"
    if eval_decision.kind == DecisionKind.COMPLETE:
        if execution_ok:
            complete_status = OrchestrationStatus.STAGE_CYCLE_COMPLETE if is_stage else OrchestrationStatus.CYCLE_COMPLETE
            _finish(ctx, status=complete_status)
        else:
            _finish(ctx, status=OrchestrationStatus.EXECUTION_FAILED, error_message="; ".join(unresolved_issues) or "; ".join(refusal_reasons))
        return "STOP"

    # DELEGATE -- see module docstring "BOUNDED AUTONOMOUS REPAIR":
    # allowed even after a failed iteration, as long as rollback completed
    # (checked before this is ever reached) and budget/duplicate guards
    # below both pass.
    if _is_duplicate_delegate(task, eval_decision):
        ctx.add_event(OrchestrationEventType.DUPLICATE_TASK_STOPPED, "Manager repeated the exact same task; stopping.", task_id=eval_decision.task_id)
        _finish(ctx, status=OrchestrationStatus.DUPLICATE_TASK_DETECTED)
        return "STOP"

    if ctx.session.current_iteration >= ctx.session.max_iterations:
        ctx.add_event(OrchestrationEventType.ITERATION_LIMIT_REACHED, f"Iteration limit ({ctx.session.max_iterations}) reached.", max_iterations=str(ctx.session.max_iterations))
        _finish(ctx, status=OrchestrationStatus.ITERATION_LIMIT_REACHED)
        return "STOP"

    _allocate_iteration(ctx, eval_decision)
    return "CONTINUE"


def _execution_ok_for_iteration(env: _DriveEnv, last: IterationRecord) -> bool:
    """Re-derive `execution_ok` for an iteration whose evaluation already
    completed -- used ONLY when resuming directly into `EVALUATED` (see
    `_branch_evaluation_outcome`'s docstring). A persisted execution
    refusal (`execution_refusal_reasons` set) or a `None` `run_id` both
    mean `start_run` never produced a successful `RunRecord`, which is
    never "ok".
    """
    if last.execution_refusal_reasons is not None:
        return False
    if last.run_id is None:
        return False
    run = load_run(env.loaded.orch_dir, last.run_id)
    return run.status == RunStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# Entry points.
# ---------------------------------------------------------------------------


def run_orchestration_cycle(
    project_root: Path | str,
    goal: str,
    *,
    manager: ManagerProvider | None = None,
    worker_plan_analyzers: list[ProjectAnalyzer] | None = None,
    worker_change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    manager_timeout_seconds: float = DEFAULT_MANAGER_TIMEOUT_SECONDS,
    planning_timeout_seconds: float = 120.0,
    command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    change_generation_timeout_seconds: float = DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS,
    human_auto_reload_confirmed_off: bool = False,
    process_liveness_checker=check_process_liveness,
    stage_context: StageDriveContext | None = None,
    _claim: RecoveryClaim | None = None,
) -> OrchestrationSession:
    """Start a NEW bounded orchestration session and drive it as far as it
    safely can go in this call -- see module docstring.

    `stage_context`: internal-use parameter set ONLY by
    `orch.roadmap_orchestrator` for a stage-driven roadmap run; every
    freeform caller (including every CLI-facing path) leaves it `None`,
    which reproduces this function's ORIGINAL behavior byte-for-byte.
    When given, the new session's `decision_schema` is
    `DECISION_SCHEMA_STAGE` (derived from `stage_context`'s presence, never
    a separately-suppliable flag that could disagree with it) -- see
    `StageDriveContext`/`orch.orchestration_session`'s `DECISION_SCHEMA_STAGE`.

    `_claim`: internal-use only. When `None` (every public caller), this
    function acquires and releases the project-operation claim exactly as
    documented below. When supplied (ONLY by
    `orch.roadmap_orchestrator._drive_roadmap`, which holds this SAME
    project claim for its entire multi-stage drive loop), claim
    acquisition/release is skipped entirely -- this function proceeds
    using the ALREADY-HELD claim and never releases it (the caller that
    acquired it owns releasing it). This is what lets a roadmap driver
    call this function once per stage attempt without self-deadlocking on
    its own outer claim -- see `orch.roadmap_orchestrator` module
    docstring "PROJECT-OPERATION CLAIM OWNERSHIP".

    Raises exactly what `orch.project_loader.load_initialized_project`
    raises for an uninitialized project -- a caller-visible setup error,
    not an outcome. ALSO raises `orch.errors.OrchestrationClaimHeldError`
    if the shared project-operation claim (see module docstring
    "ORCHESTRATION-SESSION CONCURRENCY CLAIM") is already held by another
    `orch recover`/`approve`/`reject`/`resume`/`orchestrate-resume`/
    `orchestrate-answer`/`orchestrate` -- this is likewise a caller-visible
    setup failure, not an outcome: NO `OrchestrationSession` is ever
    created or persisted when this happens, since no driver actually
    acquired ownership or did any work (a fresh session must never claim
    `RUNNING` as a stand-in for "never started because something else held
    the claim" -- see that error's docstring). A caller should tell the
    user to retry shortly; nothing here needs recovering. Every OTHER
    condition (manager/worker provider failure or wait, invalid schema,
    execution failure/refusal, an approval pause, a human-input request,
    the iteration limit, a duplicate task) is reported as data via the
    returned `OrchestrationSession.status` -- never raised.

    `manager` defaults to `orch.providers.openai_manager.OpenAIManagerProvider()`.
    `worker_plan_analyzers`/`worker_change_generators`, when given, replace
    the config-driven Claude/Codex provider chain(s) for the worker's
    planning/change-generation calls -- this is how tests inject scripted
    providers without ever invoking a real one.

    `human_auto_reload_confirmed_off` is a HUMAN-supplied, THIS-INVOCATION-ONLY
    assertion (never inferred, never AI-supplied, never persisted -- see
    `orch.providers.codex_account.NoPaidFallbackContext`) that the human
    has confirmed automatic reload/auto-top-up is off on their account.
    Forwarded to the DEFAULT manager (only when `manager` was not
    caller-supplied) and to a DEFAULT Codex worker-fallback analyzer (only
    when `worker_plan_analyzers` was not caller-supplied) -- switching
    their billing decision from the strict multi-bucket classifier to the
    narrower NO_PAID_FALLBACK policy for real Codex-CLI calls. Defaults to
    False: nothing about this call's behavior changes unless a caller (see
    `orch orchestrate --confirm-auto-reload-off`) explicitly opts in.

    Acquires the SAME shared project operation claim `resume_orchestration_cycle`
    uses, and holds it for its ENTIRE drive (see module docstring
    "ORCHESTRATION-SESSION CONCURRENCY CLAIM" -- this override note
    supersedes that section's "never needs this claim" for the ordinary
    case: it is still true that a FRESH session can never collide on its
    OWN id, but `OrchestrationStatus.RUNNING` being resumable, see
    `is_resumable`, means a session's on-disk status CAN legitimately look
    resumable while this very call is still actively driving it between
    saves -- the claim is what makes that safe). Unlike every other stage
    of this module, the claim here is acquired BEFORE the session exists
    at all -- identified by a freshly generated orchestration ID that
    becomes the session's own ID only once the claim actually succeeds.
    """
    loaded = load_initialized_project(project_root)
    resolved_config = config if config is not None else load_config()
    resolved_manager = manager if manager is not None else _default_manager(human_auto_reload_confirmed_off=human_auto_reload_confirmed_off)
    resolved_engine = engine if engine is not None else PermissionEngine(loaded.root)

    orchestration_id = new_orchestration_id()
    if _claim is not None:
        claim = _claim
        owns_claim = False
    else:
        claim, claim_failure = _claim_project_operation_or_refuse(loaded, orchestration_id, process_liveness_checker)
        if claim_failure is not None:
            _kind, message = claim_failure
            raise OrchestrationClaimHeldError(message)
        owns_claim = True

    try:
        decision_schema = DECISION_SCHEMA_STAGE if stage_context is not None else DECISION_SCHEMA_FREEFORM
        roadmap_stage_ref = (
            RoadmapStageRef(roadmap_run_id=stage_context.roadmap_run_id, stage_id=stage_context.current_stage_id)
            if stage_context is not None
            else None
        )
        session = new_orchestration_session(
            orchestration_id=orchestration_id, project_name=loaded.profile.project_name, project_root=str(loaded.root),
            original_goal=goal, max_iterations=_clamp_max_iterations(max_iterations),
            decision_schema=decision_schema, roadmap_stage_ref=roadmap_stage_ref,
        )
        ctx = _Ctx(orch_dir=loaded.orch_dir, session=session)
        if human_auto_reload_confirmed_off:
            ctx.add_event(
                OrchestrationEventType.AUTO_RELOAD_CONFIRMATION_SUPPLIED,
                "Human confirmed automatic reload/auto-top-up is OFF for this invocation.",
            )
        ctx.save()

        env = _DriveEnv(
            loaded=loaded, manager=resolved_manager, config=resolved_config, engine=resolved_engine,
            worker_plan_analyzers=worker_plan_analyzers, worker_change_generators=worker_change_generators,
            manager_timeout_seconds=manager_timeout_seconds, planning_timeout_seconds=planning_timeout_seconds,
            command_timeout_seconds=command_timeout_seconds, change_generation_timeout_seconds=change_generation_timeout_seconds,
            human_auto_reload_confirmed_off=human_auto_reload_confirmed_off,
            decision_schema=decision_schema, stage_context=stage_context,
        )
        return _drive(ctx, env)
    finally:
        if owns_claim:
            try:
                release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
            except (RecoveryClaimOwnershipError, OSError):
                pass


class OrchestrationRefusalCode(str, Enum):
    """A stable, GUI-switchable reason `orch orchestrate-resume`/`orch
    orchestrate-answer` refused BEFORE touching anything (or, for a
    genuine no-op, recorded nothing new).
    """

    SESSION_NOT_FOUND = "session_not_found"
    SESSION_STATE_CORRUPT = "session_state_corrupt"
    PROJECT_IDENTITY_MISMATCH = "project_identity_mismatch"
    SELF_REPOSITORY_BLOCKED = "self_repository_blocked"
    NOT_RESUMABLE = "not_resumable"
    STILL_AWAITING_HUMAN_INPUT = "still_awaiting_human_input"
    ALREADY_ANSWERED = "already_answered"
    ANSWER_COUNT_MISMATCH = "answer_count_mismatch"
    OPERATION_ALREADY_IN_PROGRESS = "operation_already_in_progress"
    OPERATION_CLAIM_CORRUPT = "operation_claim_corrupt"


@dataclass(frozen=True)
class OrchestrationRefusal:
    code: OrchestrationRefusalCode
    message: str


@dataclass(frozen=True)
class ResumeOrchestrationOutcome:
    """The complete, structured result of one `resume_orchestration_cycle` call.

    `resumed` is True once the driver was actually (re-)entered -- even if
    it immediately stops again (e.g. a run is STILL `WAITING_FOR_APPROVAL`);
    `session.status` is what tells a caller whether real progress happened.
    `resumed` is False only when resume was refused BEFORE ever touching
    the session's driving logic.
    """

    resumed: bool
    refusals: tuple[OrchestrationRefusal, ...]
    session: OrchestrationSession | None


def _load_orchestration_or_none(orch_dir: Path, orchestration_id: str) -> tuple[OrchestrationSession | None, OrchestrationRefusal | None]:
    try:
        return load_orchestration(orch_dir, orchestration_id), None
    except (OrchestrationNotFoundError, OrchestrationStateCorruptionError) as exc:
        code = OrchestrationRefusalCode.SESSION_NOT_FOUND if isinstance(exc, OrchestrationNotFoundError) else OrchestrationRefusalCode.SESSION_STATE_CORRUPT
        return None, OrchestrationRefusal(code, str(exc))


def resume_orchestration_cycle(
    project_root: Path | str,
    orchestration_id: str,
    *,
    manager: ManagerProvider | None = None,
    worker_plan_analyzers: list[ProjectAnalyzer] | None = None,
    worker_change_generators: list | None = None,
    config: OrchConfig | None = None,
    engine: PermissionEngine | None = None,
    manager_timeout_seconds: float = DEFAULT_MANAGER_TIMEOUT_SECONDS,
    planning_timeout_seconds: float = 120.0,
    command_timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    change_generation_timeout_seconds: float = DEFAULT_CHANGE_GENERATION_TIMEOUT_SECONDS,
    human_auto_reload_confirmed_off: bool = False,
    process_liveness_checker=check_process_liveness,
    stage_context: StageDriveContext | None = None,
    _claim: RecoveryClaim | None = None,
) -> ResumeOrchestrationOutcome:
    """Continue an EXISTING orchestration session from exactly its last
    durable stage -- see module docstring. Never re-asks for the original
    goal (loaded from the session); never repeats a completed stage.

    `stage_context`: internal-use parameter -- see `run_orchestration_cycle`'s
    identical parameter. Unlike that function, this does NOT decide
    `decision_schema` (the session's own persisted `decision_schema` is
    authoritative and never changes across a resume); it is validated to
    AGREE with the loaded session's `decision_schema`
    (`OrchestrationStateCorruptionError` if a stage session is resumed
    without `stage_context`, or a freeform one resumed WITH it -- both
    indicate a caller bug, never silently tolerated). `_claim`: see
    `run_orchestration_cycle`'s identical parameter.

    `human_auto_reload_confirmed_off` mirrors `run_orchestration_cycle`'s
    identical parameter exactly -- a HUMAN-supplied, THIS-INVOCATION-ONLY
    assertion, never persisted in `OrchestrationSession` itself. A resumed
    session that needs another real Codex-CLI call (manager or Codex
    worker-fallback) must have this re-supplied on EVERY resume call that
    wants it; it is never carried over automatically from the original
    `orch orchestrate` invocation.

    Validates, in order, before ever acquiring the operation claim: the
    session exists and parses; project identity; self-repository safety;
    `session.status.is_resumable`; and (for `AWAITING_HUMAN_INPUT`)
    whether an answer has actually been recorded yet. Only THEN is the
    shared project operation claim acquired (see module docstring
    "ORCHESTRATION-SESSION CONCURRENCY CLAIM"), the session RE-LOADED and
    RE-CHECKED (closing the same TOCTOU window `orch.executor.resume_run`
    closes), and the driver re-entered.
    """
    loaded = load_initialized_project(project_root)

    session, refusal = _load_orchestration_or_none(loaded.orch_dir, orchestration_id)
    if refusal is not None:
        return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=None)
    assert session is not None

    if not _project_identity_matches(session, loaded.root):
        refusal = OrchestrationRefusal(
            OrchestrationRefusalCode.PROJECT_IDENTITY_MISMATCH,
            f"Session '{orchestration_id}' belongs to project '{session.project_root}', not '{loaded.root}'.",
        )
        return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=session)

    if is_orch_source_repository(loaded.root):
        refusal = OrchestrationRefusal(
            OrchestrationRefusalCode.SELF_REPOSITORY_BLOCKED,
            "This target was detected as Orch's own source repository. Orch will not resume orchestration against its own checkout.",
        )
        return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=session)

    if not session.status.is_resumable:
        refusal = OrchestrationRefusal(
            OrchestrationRefusalCode.NOT_RESUMABLE,
            f"Session '{orchestration_id}' is not in a resumable state (current status: '{session.status.value}').",
        )
        return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=session)

    if session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT and session.human_questions:
        refusal = OrchestrationRefusal(
            OrchestrationRefusalCode.STILL_AWAITING_HUMAN_INPUT,
            f"Session '{orchestration_id}' is still waiting for a human answer. Run 'orch orchestrate-answer' first.",
        )
        return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=session)

    if _claim is not None:
        claim = _claim
        owns_claim = False
    else:
        claim, claim_failure = _claim_project_operation_or_refuse(loaded, orchestration_id, process_liveness_checker)
        if claim_failure is not None:
            kind, message = claim_failure
            code = OrchestrationRefusalCode.OPERATION_CLAIM_CORRUPT if kind is _ClaimFailureKind.CORRUPT else OrchestrationRefusalCode.OPERATION_ALREADY_IN_PROGRESS
            return ResumeOrchestrationOutcome(resumed=False, refusals=(OrchestrationRefusal(code, message),), session=session)
        owns_claim = True

    try:
        fresh_session, refusal = _load_orchestration_or_none(loaded.orch_dir, orchestration_id)
        if refusal is not None:
            return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=session)
        assert fresh_session is not None
        if not fresh_session.status.is_resumable:
            refusal = OrchestrationRefusal(
                OrchestrationRefusalCode.NOT_RESUMABLE,
                f"Session '{orchestration_id}' is not in a resumable state (current status: '{fresh_session.status.value}').",
            )
            return ResumeOrchestrationOutcome(resumed=False, refusals=(refusal,), session=fresh_session)

        is_stage_session = fresh_session.decision_schema == DECISION_SCHEMA_STAGE
        if is_stage_session != (stage_context is not None):
            raise OrchestrationStateCorruptionError(
                f"Session '{orchestration_id}' has decision_schema '{fresh_session.decision_schema}', which "
                f"{'requires' if is_stage_session else 'is incompatible with'} a supplied stage_context."
            )

        resolved_config = config if config is not None else load_config()
        resolved_manager = manager if manager is not None else _default_manager(human_auto_reload_confirmed_off=human_auto_reload_confirmed_off)
        resolved_engine = engine if engine is not None else PermissionEngine(loaded.root)

        ctx = _Ctx(orch_dir=loaded.orch_dir, session=fresh_session)
        was_provider_wait = fresh_session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
        ctx.add_event(OrchestrationEventType.ORCHESTRATION_RESUMED, "Orchestration resumed.")
        if was_provider_wait:
            ctx.add_event(OrchestrationEventType.PROVIDER_WAIT_RESOLVED, "Retrying the paused provider call.")
        if human_auto_reload_confirmed_off:
            ctx.add_event(
                OrchestrationEventType.AUTO_RELOAD_CONFIRMATION_SUPPLIED,
                "Human confirmed automatic reload/auto-top-up is OFF for this invocation.",
            )
        ctx.save()

        env = _DriveEnv(
            loaded=loaded, manager=resolved_manager, config=resolved_config, engine=resolved_engine,
            worker_plan_analyzers=worker_plan_analyzers, worker_change_generators=worker_change_generators,
            manager_timeout_seconds=manager_timeout_seconds, planning_timeout_seconds=planning_timeout_seconds,
            command_timeout_seconds=command_timeout_seconds, change_generation_timeout_seconds=change_generation_timeout_seconds,
            human_auto_reload_confirmed_off=human_auto_reload_confirmed_off,
            decision_schema=fresh_session.decision_schema, stage_context=stage_context,
        )
        final_session = _drive(ctx, env)
        return ResumeOrchestrationOutcome(resumed=True, refusals=(), session=final_session)
    finally:
        if owns_claim:
            try:
                release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
            except (RecoveryClaimOwnershipError, OSError):
                pass


@dataclass(frozen=True)
class SubmitAnswersOutcome:
    """The complete, structured result of one `submit_human_answers` call.
    NEVER drives the orchestration loop itself -- pure state recording,
    exactly like `orch.executor.approve_run`'s "APPROVE DOES NOT EXECUTE".
    A separate `orch orchestrate-resume` call is required afterward.
    """

    recorded: bool
    refusals: tuple[OrchestrationRefusal, ...]
    session: OrchestrationSession | None


def submit_human_answers(
    project_root: Path | str,
    orchestration_id: str,
    answers: list[str],
    *,
    process_liveness_checker=check_process_liveness,
) -> SubmitAnswersOutcome:
    """Durably record human answer(s) to a session's current
    `NEEDS_HUMAN_INPUT` question(s) -- see module docstring "HUMAN INPUT
    AUTHORITY". `answers` must be given in the SAME order as
    `session.human_questions` and match its length exactly.

    Protected by the SAME shared operation claim `resume_orchestration_cycle`
    uses (see that function's docstring "CONCURRENCY") -- without it, a
    concurrent `orch orchestrate-resume`/another `orch orchestrate-answer`
    could race the same read-modify-write, exactly the class of bug fixed
    for `orch.executor.approve_run`/`reject_run` in the prior milestone.
    """
    loaded = load_initialized_project(project_root)

    session, refusal = _load_orchestration_or_none(loaded.orch_dir, orchestration_id)
    if refusal is not None:
        return SubmitAnswersOutcome(recorded=False, refusals=(refusal,), session=None)
    assert session is not None

    if not _project_identity_matches(session, loaded.root):
        refusal = OrchestrationRefusal(
            OrchestrationRefusalCode.PROJECT_IDENTITY_MISMATCH,
            f"Session '{orchestration_id}' belongs to project '{session.project_root}', not '{loaded.root}'.",
        )
        return SubmitAnswersOutcome(recorded=False, refusals=(refusal,), session=session)

    claim, claim_failure = _claim_project_operation_or_refuse(loaded, orchestration_id, process_liveness_checker)
    if claim_failure is not None:
        kind, message = claim_failure
        code = OrchestrationRefusalCode.OPERATION_CLAIM_CORRUPT if kind is _ClaimFailureKind.CORRUPT else OrchestrationRefusalCode.OPERATION_ALREADY_IN_PROGRESS
        return SubmitAnswersOutcome(recorded=False, refusals=(OrchestrationRefusal(code, message),), session=session)

    try:
        fresh_session, refusal = _load_orchestration_or_none(loaded.orch_dir, orchestration_id)
        if refusal is not None:
            return SubmitAnswersOutcome(recorded=False, refusals=(refusal,), session=session)
        assert fresh_session is not None

        if fresh_session.status != OrchestrationStatus.AWAITING_HUMAN_INPUT:
            refusal = OrchestrationRefusal(
                OrchestrationRefusalCode.NOT_RESUMABLE,
                f"Session '{orchestration_id}' is not awaiting human input (current status: '{fresh_session.status.value}').",
            )
            return SubmitAnswersOutcome(recorded=False, refusals=(refusal,), session=fresh_session)

        if not fresh_session.human_questions:
            refusal = OrchestrationRefusal(
                OrchestrationRefusalCode.ALREADY_ANSWERED,
                f"Session '{orchestration_id}' has already been answered. Run 'orch orchestrate-resume' to continue.",
            )
            return SubmitAnswersOutcome(recorded=False, refusals=(refusal,), session=fresh_session)

        if len(answers) != len(fresh_session.human_questions):
            refusal = OrchestrationRefusal(
                OrchestrationRefusalCode.ANSWER_COUNT_MISMATCH,
                f"Expected {len(fresh_session.human_questions)} answer(s) (in order), got {len(answers)}.",
            )
            return SubmitAnswersOutcome(recorded=False, refusals=(refusal,), session=fresh_session)

        now = _utc_now_iso()
        new_answers = tuple(
            HumanAnswer(question=q, answer=a, skipped=False, answered_at=now)
            for q, a in zip(fresh_session.human_questions, answers)
        )
        # Also resolve any still-unresolved `HUMAN_DECISION_REQUIRED` plan
        # question whose exact text matches one of the questions just
        # answered -- see module docstring "WORKER-RAISED QUESTION ROUTING"
        # and `_record_plan_questions`. A manager-raised `NEEDS_HUMAN_INPUT`
        # question with no matching plan question simply resolves nothing
        # here, which is correct: it never had a `PersistedPlanQuestion` to
        # begin with.
        answers_by_text = dict(zip(fresh_session.human_questions, answers))
        resolved_plan_questions = tuple(
            dataclasses.replace(pq, resolved=True, resolution_source="human", resolution_text=answers_by_text[pq.text])
            if not pq.resolved and pq.text in answers_by_text
            else pq
            for pq in fresh_session.plan_questions
        )
        updated = dataclasses.replace(
            fresh_session, human_answers=fresh_session.human_answers + new_answers, human_questions=(),
            plan_questions=resolved_plan_questions, updated_at=now,
        )
        ctx = _Ctx(orch_dir=loaded.orch_dir, session=updated)
        ctx.add_event(OrchestrationEventType.HUMAN_INPUT_RECEIVED, f"Recorded {len(new_answers)} human answer(s).", count=str(len(new_answers)))
        ctx.save()
        return SubmitAnswersOutcome(recorded=True, refusals=(), session=ctx.session)
    finally:
        try:
            release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)
        except (RecoveryClaimOwnershipError, OSError):
            pass

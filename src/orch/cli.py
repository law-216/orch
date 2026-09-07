"""Command-line interface for Orch.

`orch init` performs local, read-only validation/snapshot preparation, then
read-only AI project analysis through Orch's configured provider chain --
Claude Code first, Codex as a subscription-backed fallback (see
`orch.project_init.run_project_analysis_with_fallback`,
`orch.providers.router`, and `orch.config`). If analysis succeeds, `orch
init` then runs the interactive human-question / final-review / approval
workflow (see `orch.interactive_init`) and, ONLY on explicit `[Y]`
approval, creates `.orch/` and registers the project (see
`orch.project_finalize`). `orch projects` lists the global project
registry.

Self-repository safety: when the target is confidently detected as Orch's
own source checkout (`orch.self_repository.is_orch_source_repository`),
`orch init` still runs the read-only local snapshot and AI analysis (useful
for testing the analyzer against Orch's own code) but never enters the
interactive finalization workflow -- it cannot create `.orch/` or register
Orch as a managed project this way.

Exit codes:
  0 - successful finalized initialization, OR a read-only self-repository
      analysis run (analysis succeeded but finalization was blocked for
      safety), OR `orch projects` with no error.
  1 - a general/controlled failure: invalid input, every configured
      analyzer failed, every configured analyzer failed to reconcile the
      human's answers with the analysis, or `.orch/` could not be written.
  2 - the user cancelled during the question flow or the final review.
  3 - `.orch/` was created successfully but registering the project in
      Orch's global registry failed (a partial-completion state; the
      profile itself remains valid and can be linked into the registry
      later).

If every configured analyzer fails, `orch init` prints a clean,
human-readable summary of every attempt -- never a raw traceback -- saves a
durable `PendingAnalysis` record (see `orch.pending_analysis`) so this work
is eligible for a future resume system, and exits 1. There is no automatic
background resume yet; only the pending record is saved. `orch init` never
executes any command an analysis proposes, and never claims autonomous
project execution exists yet -- that is future work.

`orch plan "GOAL"` (or `orch plan PATH "GOAL"`) creates a READ-ONLY task
plan for an already-initialized project (see `orch.project_planning`,
`orch.plan_model`, `orch.plan_permissions`). It loads `.orch/project.yaml`
(never runs `orch init` automatically -- see `orch.project_loader`),
builds a FRESH project snapshot, sends it through the same provider
chain/fallback/billing-safety policy as `orch init`, and -- only on
success -- deterministically classifies every proposed step's permission
outcome (automatic/human-approval-required/denied) using Orch's
unmodified `PermissionEngine`, never anything an AI claimed. The only
write is a plan-state JSON file under the target project's already
gitignored `.orch/state/plans/`. `orch plan` never edits, creates, or
deletes a project file, never runs a proposed command, and never pushes,
deploys, or performs a financial action.

`orch start PLAN_ID` (or `orch start PATH PLAN_ID`) executes a
PREVIOUSLY-SAVED, execution-eligible plan (see `orch.executor`) -- Orch's
first milestone that can actually mutate a project or run a command.
It is deliberately narrow: only `read_file`/`create_file`/`edit_file`/
`delete_file`/`run_tests`/`run_build`/`run_linter` steps are supported,
every step must already resolve to AUTOMATIC (no interactive
approve/resume exists yet), and the plan must be schema v2. The AI
provider only ever proposes a `ChangeSet` for a mutating step (see
`orch.providers.change_generation`) -- Orch alone validates and applies
it (`orch.change_set_validator`, `orch.file_application`) and Orch alone
executes a command step's structured `CommandSpec`
(`orch.command_execution`, always `shell=False`). A failure or
cancellation rolls back every file Orch itself changed during that run,
in reverse order, before `orch start` returns.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from orch import __version__
from orch import instance_lock
from orch import ui_server
from orch.crash_recovery import RecoveryOutcome, recover_run
from orch.errors import OrchError, OrchestrationClaimHeldError, ProjectNotInitializedError
from orch.executor import (
    ApprovalDecisionOutcome,
    RejectionOutcome,
    ResumeOutcome,
    StartEligibility,
    StartOutcome,
    approve_run,
    reject_run,
    resume_run,
    start_run,
)
from orch.interactive_init import InteractiveInitOutcome, InteractiveInitResult, run_interactive_initialization
from orch.pending_analysis import save_pending_analysis
from orch.plan_loader import load_plan
from orch.plan_model import ProjectPlan
from orch.plan_permissions import render_plan_preview
from orch.project_analysis import ProjectAnalysis
from orch.project_finalize import FinalizationResult
from orch.project_init import (
    ProjectInitSession,
    build_provider_chain,
    prepare_project_initialization,
    run_project_analysis_with_fallback,
)
from orch.orchestration_session import DEFAULT_MAX_ITERATIONS, IterationRecord, OrchestrationSession, OrchestrationStatus
from orch.orchestrator import (
    MAX_ITERATIONS_HARD_CAP,
    OrchestrationRefusal,
    ResumeOrchestrationOutcome,
    SubmitAnswersOutcome,
    resume_orchestration_cycle,
    run_orchestration_cycle,
    submit_human_answers,
)
from orch.project_loader import load_initialized_project
from orch.project_planning import PlanningSession, finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_registry import ProjectRegistry
from orch.provider_status import ProviderConnectionStatus, describe_provider_status
from orch.providers.base import ProviderStatus
from orch.providers.router import ProviderAttempt, RoutedAnalysisResult, RoutedPlanResult
from orch.roadmap_loader import load_roadmap_definition
from orch.roadmap_orchestrator import (
    RoadmapRunView,
    SubmitRoadmapAnswersOutcome,
    describe_roadmap_run,
    resume_roadmap_run,
    start_roadmap_run,
    submit_roadmap_human_answers,
)
from orch.roadmap_state import (
    DEFAULT_MAX_STAGE_ITERATIONS,
    DEFAULT_MAX_TOTAL_ITERATIONS,
    RoadmapRunState,
    RoadmapStatus,
    StageStatus,
)
from orch.run_model import CommandResult, RunRecord, RunStatus, StepStatus
from orch.run_summary import FileChangeOutcome, RunFileChangeSummary, summarize_file_changes
from orch.self_repository import is_orch_source_repository
from orch.state import PlanStateWriteError, save_plan

EXIT_SUCCESS = 0
EXIT_GENERAL_ERROR = 1
EXIT_CANCELLED = 2
EXIT_PARTIAL_REGISTRATION_FAILURE = 3

# `orch start`'s own exit codes -- distinguished per this milestone's
# requirement to tell apart a controlled pre-mutation refusal, an
# execution failure (with rollback), a user cancellation (with rollback),
# and the (hopefully rare) case where rollback itself could not fully
# complete. Never a bare/exception-dependent process exit code.
EXIT_START_REFUSED = 10
EXIT_START_EXECUTION_FAILED = 11
EXIT_START_CANCELLED = 12
EXIT_START_ROLLBACK_FAILED = 13
EXIT_START_WAITING_FOR_APPROVAL = 14

# `orch recover`'s own exit codes -- deliberately a separate family from
# `orch start`'s (above), since a caller/GUI needs to tell "there was
# nothing to recover" apart from "recovery fixed something" apart from
# "recovery could not fully resolve everything -- a human must look at
# this" apart from "refused outright before touching anything" (unknown/
# corrupt run, wrong project). Never a bare/exception-dependent exit code.
EXIT_RECOVER_SUCCEEDED = 20
EXIT_RECOVER_NOT_NEEDED = 21
EXIT_RECOVER_INCOMPLETE = 22
EXIT_RECOVER_REFUSED = 23

# `orch approve` -- never executes anything (see `orch.executor.approve_run`'s
# "APPROVE DOES NOT EXECUTE"), so its exit codes are deliberately simple:
# a NEW decision recorded, the SAME decision already recorded (idempotent
# no-op, not an error), or refused outright (unknown run, wrong project,
# not waiting, or the opposite decision already final).
EXIT_APPROVE_RECORDED = 30
EXIT_APPROVE_ALREADY_DECIDED = 31
EXIT_APPROVE_REFUSED = 32

# `orch reject` additionally rolls back this run's own prior Orch-applied
# file changes -- see `orch.executor.reject_run`. Distinguishes a fully
# completed rejection+rollback from one whose rollback could not fully
# complete (project stays locked; `orch recover` may resolve it later),
# from the SAME idempotent-no-op/refused shape `orch approve` has.
EXIT_REJECT_COMPLETED = 40
EXIT_REJECT_INCOMPLETE_ROLLBACK = 41
EXIT_REJECT_ALREADY_DECIDED = 42
EXIT_REJECT_REFUSED = 43

# `orch resume` -- a separate family from `orch start`'s, even though a
# resumed run can reach the exact same final states, since a caller/GUI
# needs to tell "this was a resume attempt" apart from "this was an
# initial start" from the exit code alone. `PAUSED_AGAIN` is distinct from
# every other outcome: a LATER approval-required step was reached (see
# module docstring "MULTIPLE APPROVALS") -- not a failure, not done yet.
EXIT_RESUME_SUCCEEDED = 50
EXIT_RESUME_PAUSED_AGAIN = 51
EXIT_RESUME_EXECUTION_FAILED = 52
EXIT_RESUME_CANCELLED = 53
EXIT_RESUME_ROLLBACK_FAILED = 54
EXIT_RESUME_REFUSED = 55

# `orch orchestrate` -- a separate family again, since a single controlled
# manager/worker/execution/manager cycle (see `orch.orchestrator`) can end
# in more distinct ways than a bare success/failure: the manager may have
# already considered the goal complete before any worker was ever asked,
# may need a human to answer a question, may have delegated work that
# itself paused for approval, or the cycle may have run end to end with a
# real execution failure/incomplete rollback along the way. Never a bare/
# exception-dependent exit code.
EXIT_ORCHESTRATE_CYCLE_COMPLETE = 60
EXIT_ORCHESTRATE_GOAL_ALREADY_COMPLETE = 61
EXIT_ORCHESTRATE_WAITING_FOR_APPROVAL = 62
EXIT_ORCHESTRATE_AWAITING_HUMAN_INPUT = 63
EXIT_ORCHESTRATE_EXECUTION_FAILED = 64
EXIT_ORCHESTRATE_ROLLBACK_INCOMPLETE = 65
EXIT_ORCHESTRATE_CANNOT_PROCEED = 66
EXIT_ORCHESTRATE_MANAGER_FAILED = 67
EXIT_ORCHESTRATE_WORKER_FAILED = 68
EXIT_ORCHESTRATE_WAITING_FOR_PROVIDER = 69
EXIT_ORCHESTRATE_ITERATION_LIMIT_REACHED = 70
EXIT_ORCHESTRATE_DUPLICATE_TASK_DETECTED = 71
# The SAME unsupported executor capability was needed on two consecutive
# iterations -- see `orch.orchestration_session.OrchestrationStatus.BLOCKED_CAPABILITY`.
# Shared by both freeform `orch orchestrate` and roadmap mode; this is the
# freeform-facing exit code for it.
EXIT_ORCHESTRATE_BLOCKED_CAPABILITY = 73
# A fresh `orch orchestrate` could not acquire the shared project-operation
# claim -- see `orch.errors.OrchestrationClaimHeldError`. Distinct from
# `EXIT_GENERAL_ERROR`: no `OrchestrationSession` was ever created, so
# there is nothing to inspect and nothing to recover; simply retry.
EXIT_ORCHESTRATE_CLAIM_HELD = 72

# `orch orchestrate-resume` reuses `_ORCHESTRATE_EXIT_CODES` below for every
# STATUS-based outcome (a `CYCLE_COMPLETE` means the same thing whichever
# command reached it) -- this is the one additional code it needs for a
# refusal BEFORE the driver is ever entered (session not found, wrong
# project, not resumable, claim held, ...).
EXIT_ORCHESTRATE_RESUME_REFUSED = 80

# `orch orchestrate-answer` -- pure state recording, never drives the
# loop, mirrors `orch approve`'s simple two-outcome shape.
EXIT_ORCHESTRATE_ANSWER_RECORDED = 90
EXIT_ORCHESTRATE_ANSWER_REFUSED = 91

# `orch roadmap *` -- a separate family, mirroring `orch orchestrate`'s
# STATUS-based exit code philosophy at roadmap granularity (see
# `orch.roadmap_state.RoadmapStatus`). Never a bare/exception-dependent code.
EXIT_ROADMAP_VALID = 100
EXIT_ROADMAP_INVALID = 101
EXIT_ROADMAP_CLAIM_HELD = 102
EXIT_ROADMAP_PROJECT_COMPLETE = 110
EXIT_ROADMAP_RUNNING = 111
EXIT_ROADMAP_AWAITING_HUMAN_INPUT = 112
EXIT_ROADMAP_WAITING_FOR_APPROVAL = 113
EXIT_ROADMAP_WAITING_FOR_PROVIDER = 114
EXIT_ROADMAP_STAGE_BLOCKED = 115
EXIT_ROADMAP_STAGE_FAILED = 116
EXIT_ROADMAP_TOTAL_ITERATION_LIMIT_REACHED = 117
EXIT_ROADMAP_RESUME_REFUSED = 118
EXIT_ROADMAP_STAGE_BLOCKED_CONVERGENCE = 119
EXIT_ROADMAP_ANSWER_RECORDED = 120
EXIT_ROADMAP_ANSWER_REFUSED = 121
EXIT_ROADMAP_STATUS_NOT_FOUND = 122

EXIT_UI_REFUSED = 130
EXIT_UI_INSTANCE_LOCK_ERROR = 131

# `orch stop`'s own exit codes (Phase 4B M7) -- deliberately distinct from
# `EXIT_GENERAL_ERROR` so a caller/installer "Quit Orch" shortcut can tell
# "nothing was running" apart from "a shutdown request failed" apart from
# "the shutdown was accepted but the process has not exited yet".
EXIT_STOP_NOT_RUNNING = 140
EXIT_STOP_FAILED = 141
EXIT_STOP_TIMED_OUT = 142


def _yes_no(value: bool) -> str:
    return "Yes" if value else "No"


def _render_local_summary(session: ProjectInitSession) -> str:
    snapshot = session.snapshot
    files_inspected = len(snapshot.captured_files) + len(snapshot.skipped_files) + len(snapshot.excluded)

    lines = [
        "Orch Project Initialization",
        "",
        f"Project: {session.proposed_name}",
        f"Root: {snapshot.project_root}",
        f"Git: {_yes_no(session.git_detected)}",
        f"Files inspected: {files_inspected}",
        f"Documentation files: {len(snapshot.documentation_files)}",
        f"AI instruction files: {len(snapshot.ai_instruction_files)}",
        f"Build config files: {len(snapshot.build_config_files)}",
        f"Source directories: {', '.join(snapshot.source_directories) or '(none detected)'}",
        f"Test directories: {', '.join(snapshot.test_directories) or '(none detected)'}",
    ]

    if session.warnings:
        lines.append("")
        lines.append("Warnings:")
        lines.extend(f"  - {warning}" for warning in session.warnings)

    return "\n".join(lines)


def _render_bullet_list(label: str, items: tuple[str, ...]) -> list[str]:
    lines = [f"{label}:"]
    if items:
        lines.extend(f"  - {item}" for item in items)
    else:
        lines.append("  (none)")
    return lines


_STATUS_PHRASES = {
    ProviderStatus.UNAVAILABLE: "is unavailable",
    ProviderStatus.AUTH_REQUIRED: "requires authentication",
    ProviderStatus.USAGE_LIMITED: "is currently usage-limited",
    ProviderStatus.INVALID_RESPONSE: "returned an invalid analysis response",
    ProviderStatus.FAILED: "analysis failed",
    ProviderStatus.BILLING_UNCERTAIN: "cannot verify it would use only included subscription usage",
}


def _render_successful_analysis(analysis: ProjectAnalysis) -> list[str]:
    lines: list[str] = []
    lines.append("Purpose:")
    lines.append(f"  {analysis.purpose}")
    lines.append("")
    lines.append(f"Project type: {analysis.project_type}")
    lines.append("")
    lines.extend(_render_bullet_list("Languages", analysis.languages))
    lines.append("")
    lines.extend(_render_bullet_list("Frameworks", analysis.frameworks))
    lines.append("")
    lines.append("Proposed commands:")
    lines.append(f"  Test: {', '.join(analysis.test_commands) or '(none proposed)'}")
    lines.append(f"  Build: {', '.join(analysis.build_commands) or '(none proposed)'}")
    lines.append(f"  Run: {', '.join(analysis.run_commands) or '(none proposed)'}")
    lines.append("")
    lines.extend(_render_bullet_list("Uncertainties", analysis.uncertainties))
    lines.append("")
    lines.extend(_render_bullet_list("Questions requiring human input", analysis.questions))
    if analysis.warnings:
        lines.append("")
        lines.extend(_render_bullet_list("Analysis warnings", analysis.warnings))
    lines.append("")
    lines.append("Analysis complete.")
    return lines


def _render_attempt_trail(attempts: tuple[ProviderAttempt, ...]) -> list[str]:
    """Render a short narrative of what each provider attempt did.

    Generic over provider name and status -- no provider- or
    project-specific branching -- so a third provider added later needs no
    change here.
    """
    lines: list[str] = []
    for index, attempt in enumerate(attempts):
        provider_label = attempt.provider_name.capitalize()
        if attempt.status == ProviderStatus.SUCCESS:
            lines.append(f"{provider_label} analysis succeeded.")
            continue

        phrase = _STATUS_PHRASES.get(attempt.status, "did not complete successfully")
        is_last = index == len(attempts) - 1
        if is_last:
            lines.append(f"{provider_label} {phrase}.")
            continue

        next_attempt = attempts[index + 1]
        if next_attempt.provider_name == attempt.provider_name:
            lines.append(f"{provider_label} {phrase} -- retrying {provider_label}...")
        else:
            next_label = next_attempt.provider_name.capitalize()
            lines.append(f"{provider_label} {phrase} -- trying {next_label}...")
    return lines


def _render_routed_result(result: RoutedAnalysisResult) -> str:
    lines = _render_attempt_trail(result.attempts)
    lines.append("")

    if result.success and result.analysis is not None:
        lines.extend(_render_successful_analysis(result.analysis))
        return "\n".join(lines)

    billing_uncertain = [a for a in result.attempts if a.status == ProviderStatus.BILLING_UNCERTAIN]
    if billing_uncertain:
        # Distinct from the generic "could not complete" message below: this
        # is not a failure, it's Orch declining to risk unverified paid
        # usage. Never claim the user has credits or auto-top-up enabled --
        # we simply cannot verify the billing source (see
        # `orch.providers.codex`'s "BILLING-SOURCE SAFETY" docstring).
        provider_label = billing_uncertain[-1].provider_name.capitalize()
        lines.append(
            f"{provider_label} is available, but Orch cannot verify that the next "
            f"{provider_label} request would use included subscription allowance rather than "
            "paid credits."
        )
        lines.append("")
        lines.append("No paid usage was started.")
        lines.append("Analysis has been preserved for later resumption or approval.")
    else:
        lines.append("Project analysis could not complete.")
        lines.append("The work is eligible to be resumed when an analyzer becomes available.")
        lines.append("(No automatic background resume is running yet.)")

    return "\n".join(lines)


_SELF_REPO_NOTICE = (
    "Orch self-initialization is blocked for safety.\n"
    "This target was detected as Orch's own source repository. Orch analyzed\n"
    "it read-only, for testing, but will not create '.orch/' or register\n"
    "itself as a managed project. This run was read-only; no files were\n"
    "modified."
)


def _render_finalization_success(profile, finalization: FinalizationResult) -> str:
    orch_dir = finalization.orch_dir
    lines = [
        "Orch initialization complete.",
        "",
        f"Project: {profile.project_name}",
        f"Profile: {orch_dir}",
        "",
        "Created:",
        f"  {orch_dir.name}/project.yaml",
        f"  {orch_dir.name}/context.md",
        f"  {orch_dir.name}/rules.md",
        "",
        "Project registered with Orch.",
        "",
        "This project is now ready for future Orch automation.",
    ]
    return "\n".join(lines)


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path) if args.path else Path.cwd()
    try:
        session = prepare_project_initialization(target)
    except OrchError as exc:
        print(f"Orch could not prepare initialization: {exc}", file=sys.stderr)
        return EXIT_GENERAL_ERROR

    print(_render_local_summary(session))
    print()
    print("Analyzing project...")
    print()

    result = run_project_analysis_with_fallback(session)
    print(_render_routed_result(result))

    if not result.success:
        if result.pending is not None:
            try:
                save_pending_analysis(result.pending)
            except OrchError as exc:
                print(f"  (Could not save pending-analysis state: {exc})", file=sys.stderr)
        print()
        print("No files were modified.")
        print("Project has NOT been initialized yet.")
        return EXIT_GENERAL_ERROR

    if is_orch_source_repository(session.identity.root):
        print()
        print(_SELF_REPO_NOTICE)
        return EXIT_SUCCESS

    print()
    analyzer_name = result.provider_name or ""
    try:
        interactive_result: InteractiveInitResult = run_interactive_initialization(
            session,
            result.analysis,
            analyzer_name,
            reconciliation_analyzers=build_provider_chain(),
        )
    except OrchError as exc:
        print(f"Orch could not finalize initialization: {exc}", file=sys.stderr)
        return EXIT_GENERAL_ERROR

    if interactive_result.outcome == InteractiveInitOutcome.CANCELLED:
        return EXIT_CANCELLED

    if interactive_result.outcome == InteractiveInitOutcome.RECONCILIATION_FAILED:
        print()
        print("No files were modified.")
        print("Project has NOT been initialized yet.")
        return EXIT_GENERAL_ERROR

    if interactive_result.outcome == InteractiveInitOutcome.REGISTRATION_FAILED:
        return EXIT_PARTIAL_REGISTRATION_FAILURE

    print(_render_finalization_success(interactive_result.profile, interactive_result.finalization))
    return EXIT_SUCCESS


def _render_plan_routing_failure(routed: RoutedPlanResult) -> str:
    """Mirrors `_render_routed_result`'s failure branch, for task planning."""
    lines = _render_attempt_trail(routed.attempts)
    lines.append("")

    billing_uncertain = [a for a in routed.attempts if a.status == ProviderStatus.BILLING_UNCERTAIN]
    if billing_uncertain:
        provider_label = billing_uncertain[-1].provider_name.capitalize()
        lines.append(
            f"{provider_label} is available, but Orch cannot verify that the next "
            f"{provider_label} request would use included subscription allowance rather than "
            "paid credits."
        )
        lines.append("")
        lines.append("No paid usage was started.")
    else:
        lines.append("Task planning could not complete.")
        lines.append("The work is eligible to be resumed when an analyzer becomes available.")
        lines.append("(No automatic background resume is running yet.)")

    return "\n".join(lines)


def _cmd_plan(args: argparse.Namespace) -> int:
    if args.goal is None:
        target = Path.cwd()
        goal = args.goal_or_path
    else:
        target = Path(args.goal_or_path)
        goal = args.goal

    try:
        session: PlanningSession = prepare_planning_session(target, goal)
    except ProjectNotInitializedError as exc:
        print(f"Orch could not create a plan: {exc}", file=sys.stderr)
        print()
        print("This project has not been initialized with Orch yet.")
        print("Run 'orch init' in this directory first, then try 'orch plan' again.")
        return EXIT_GENERAL_ERROR
    except OrchError as exc:
        print(f"Orch could not load this project's Orch profile: {exc}", file=sys.stderr)
        return EXIT_GENERAL_ERROR

    print(f"Project: {session.loaded_project.profile.project_name}")
    print(f"Goal: {goal}")
    print()
    print("Building a fresh project snapshot...")
    print("Planning task...")
    print()

    routed = run_planning_with_fallback(session)

    if not routed.success or routed.plan is None:
        print(_render_plan_routing_failure(routed))
        if routed.pending is not None:
            try:
                save_pending_analysis(routed.pending)
            except OrchError as exc:
                print(f"  (Could not save pending-planning state: {exc})", file=sys.stderr)
        print()
        print("No plan was created.")
        print("No files were modified.")
        return EXIT_GENERAL_ERROR

    decisions, persisted = finalize_plan(session, routed)

    try:
        plan_path = save_plan(session.loaded_project.orch_dir, persisted)
    except PlanStateWriteError as exc:
        print(f"  (Could not save plan state: {exc})", file=sys.stderr)
    else:
        print(f"Plan saved: {plan_path}")

    if not persisted.fingerprint.coverage_complete:
        print(
            "  (Note: this project could not be fully scanned for future staleness detection -- "
            f"{'; '.join(persisted.fingerprint.limitations)})"
        )

    print()
    print(
        render_plan_preview(
            routed.plan,
            decisions,
            unverified_project_rules=session.loaded_project.profile.project_rules,
        )
    )
    return EXIT_SUCCESS


_STEP_STATUS_MARKS = {
    StepStatus.SUCCEEDED: "x",
    StepStatus.FAILED: "FAILED",
    StepStatus.CANCELLED: "CANCELLED",
    StepStatus.RUNNING: "...",
    StepStatus.PENDING: " ",
    StepStatus.SKIPPED: "skipped",
    StepStatus.WAITING_FOR_APPROVAL: "?",
}


_MAX_COMMAND_DIAGNOSTIC_CHARS = 2000
_MAX_COMMAND_DIAGNOSTIC_LINES = 40


def _tail_text(text: str, *, max_lines: int = _MAX_COMMAND_DIAGNOSTIC_LINES, max_chars: int = _MAX_COMMAND_DIAGNOSTIC_CHARS) -> tuple[str, bool]:
    """Return `(tail, was_cut)` -- the last `max_lines`/`max_chars` of `text`.

    Bounded independently of `CommandResult.stdout_truncated`/`stderr_truncated`
    (which already bound CAPTURE at the process level -- see
    `orch.command_execution`): this is a SECOND, display-only bound, so a
    command that produced a merely large-but-fully-captured amount of
    output still never dumps all of it into the CLI.
    """
    lines = text.splitlines()
    cut = len(lines) > max_lines
    if cut:
        lines = lines[-max_lines:]
    tail = "\n".join(lines)
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
        cut = True
    return tail, cut


def _render_command_failure_diagnostic(result: CommandResult) -> list[str]:
    """A bounded, readable tail of a failed/timed-out command's OWN captured
    output -- built only from `CommandResult.stdout`/`stderr` (already
    bounded at capture time -- see `orch.command_execution`'s
    `MAX_CAPTURED_OUTPUT_CHARS`), never anything requiring a caller to open
    the saved `RunRecord` JSON by hand. Prefers stdout (where a test
    runner's own failure summary -- e.g. pytest's -- normally lands);
    falls back to stderr only when stdout is empty. Returns an empty list
    when the command produced no captured output at all (nothing to show).
    """
    text = result.stdout.strip() or result.stderr.strip()
    if not text:
        return []
    tail, was_cut = _tail_text(text)
    lines = ["Command output:"]
    lines.extend(f"  {line}" for line in tail.splitlines())
    if was_cut or result.stdout_truncated or result.stderr_truncated:
        lines.append("  ... (output truncated)")
    return lines


def _render_changes_section(summary: RunFileChangeSummary) -> list[str]:
    """Render the "Changes:" block for a non-successful run -- see
    `orch.run_summary.summarize_file_changes`. Never claims a restoration
    succeeded unless `summary.outcome` itself says so; a future GUI can
    branch on `summary.outcome` directly instead of parsing this text.
    """
    if summary.outcome == FileChangeOutcome.NO_CHANGES:
        return ["Changes:", "  No project files were modified."]

    if summary.outcome == FileChangeOutcome.RESTORED:
        return [
            "Changes:",
            "  ✓ Project changes were restored",
            "",
            "Files restored:",
            *(f"  - {path}" for path in summary.restored_paths),
        ]

    if summary.outcome == FileChangeOutcome.RESTORATION_INCOMPLETE:
        return [
            "Changes:",
            "  ✗ Automatic restoration was incomplete",
            "",
            "Manual attention required:",
            *(f"  - {path}" for path in summary.manual_attention_paths),
        ]

    # RETAINED: applied changes with no rollback ever attempted for them.
    # Not reachable from today's executor on a FAILED/CANCELLED run (it
    # always rolls back everything it applied -- see
    # `orch.executor._rollback_and_merge`), but rendered honestly rather
    # than assumed impossible.
    return [
        "Changes:",
        "  Project files were modified; changes were not rolled back.",
        "",
        "Files changed:",
        *(f"  - {path}" for path in summary.changed_paths),
    ]


def _render_start_refusal(eligibility: StartEligibility) -> str:
    lines = ["Orch Run", "", "This plan cannot be started yet:"]
    lines.extend(f"  - {refusal.message}" for refusal in eligibility.refusals)
    lines.append("")
    lines.append("No files were modified. No command was executed.")
    return "\n".join(lines)


def _render_pause(run: RunRecord, titles: dict[str, str]) -> str:
    """Dedicated rendering for `run.status == WAITING_FOR_APPROVAL` --
    shared by `orch start` and `orch resume`, since either can pause at an
    approval-required step (see `orch.executor`'s "MULTIPLE APPROVALS").
    """
    lines = ["Orch Run", ""]
    for step in run.steps:
        mark = _STEP_STATUS_MARKS.get(step.status, "?")
        lines.append(f"  [{mark}] {titles.get(step.step_id, step.step_id)}")
    lines.append("")
    lines.append("! Approval required")
    lines.append("")

    current_id = run.current_step_id
    step_state = next((s for s in run.steps if s.step_id == current_id), None) if current_id is not None else None
    approval = None
    if step_state is not None and step_state.approval_id is not None:
        approval = next((a for a in run.approval_requests if a.approval_id == step_state.approval_id), None)

    if step_state is not None:
        lines.append("Step:")
        lines.append(f"  {titles.get(step_state.step_id, step_state.step_id)}")
        lines.append("")

    if approval is not None:
        lines.append("Reason:")
        lines.append(f"  {approval.reason}")
        lines.append("")
        lines.append("Targets:")
        if approval.targets:
            lines.extend(f"  - {t}" for t in approval.targets)
        else:
            lines.append("  (none)")
        lines.append("")

    lines.append("Run:")
    lines.append(f"  {run.run_id}")
    lines.append("")
    lines.append("Approve:")
    lines.append(f"  orch approve {run.run_id}")
    lines.append("")
    lines.append("Reject:")
    lines.append(f"  orch reject {run.run_id}")
    return "\n".join(lines)


def _render_run_result(run: RunRecord, plan: ProjectPlan | None) -> str:
    titles = {step.step_id: step.title for step in plan.steps} if plan is not None else {}

    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        return _render_pause(run, titles)

    lines = ["Orch Run", ""]
    lines.append("Plan:")
    lines.append(f"  {run.goal}")
    lines.append("")

    lines.append("Steps:")
    for step in run.steps:
        mark = _STEP_STATUS_MARKS.get(step.status, "?")
        title = titles.get(step.step_id, step.step_id)
        lines.append(f"  [{mark}] {title}")
    lines.append("")

    if run.status == RunStatus.SUCCEEDED:
        lines.append("Run completed successfully.")
    elif run.status == RunStatus.CANCELLED:
        lines.append("Run was cancelled.")
    else:
        lines.append("Run failed.")
    lines.append("")

    command_steps = [step for step in run.steps if step.command_result is not None]
    failed_command_results: list[CommandResult] = []
    if command_steps:
        lines.append("Verification:")
        for step in command_steps:
            result = step.command_result
            assert result is not None
            verdict = "passed" if (not result.timed_out and result.return_code == 0) else "failed"
            lines.append(f"  {' '.join(result.argv)} -- {verdict}")
            if verdict == "failed":
                failed_command_results.append(result)
        lines.append("")

    summary = summarize_file_changes(run)
    if run.status == RunStatus.SUCCEEDED:
        # Preferred, unchanged wording for a successful run -- see this
        # milestone's UX fix notes: only the FAILED/CANCELLED final-state
        # wording below was ambiguous after a successful rollback.
        lines.append("Files changed:")
        if summary.changed_paths:
            lines.extend(f"  - {path}" for path in summary.changed_paths)
        else:
            lines.append("  (none)")
        lines.append("")
    else:
        lines.extend(_render_changes_section(summary))
        lines.append("")

    if run.error_message:
        lines.append("Details:")
        lines.append(f"  {run.error_message}")
        lines.append("")

    for result in failed_command_results:
        diagnostic = _render_command_failure_diagnostic(result)
        if diagnostic:
            lines.extend(diagnostic)
            lines.append("")

    lines.append("Run ID:")
    lines.append(f"  {run.run_id}")
    return "\n".join(lines)


def _cmd_start(args: argparse.Namespace) -> int:
    if args.plan_id is None:
        target = Path.cwd()
        plan_id = args.path_or_plan_id
    else:
        target = Path(args.path_or_plan_id)
        plan_id = args.plan_id

    try:
        outcome: StartOutcome = start_run(target, plan_id)
    except OrchError as exc:
        print(f"Orch could not start this plan: {exc}", file=sys.stderr)
        return EXIT_START_REFUSED

    if not outcome.started:
        print(_render_start_refusal(outcome.eligibility))
        return EXIT_START_REFUSED

    run = outcome.run
    assert run is not None

    plan: ProjectPlan | None = None
    try:
        loaded = load_initialized_project(target)
        plan = load_plan(loaded.orch_dir, plan_id).plan
    except OrchError:
        pass  # Display-only lookup; the run itself already completed either way.

    print(_render_run_result(run, plan))

    if run.status == RunStatus.SUCCEEDED:
        return EXIT_SUCCESS
    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        return EXIT_START_WAITING_FOR_APPROVAL
    if summarize_file_changes(run).outcome == FileChangeOutcome.RESTORATION_INCOMPLETE:
        return EXIT_START_ROLLBACK_FAILED
    if run.status == RunStatus.CANCELLED:
        return EXIT_START_CANCELLED
    return EXIT_START_EXECUTION_FAILED


def _parse_run_id_args(args: argparse.Namespace) -> tuple[Path, str]:
    """Shared two-arg-form parsing for `orch approve`/`orch reject`/
    `orch resume` -- mirrors `orch recover`'s identical convention: an
    explicit run ID only, never guessed.
    """
    if args.run_id is None:
        return Path.cwd(), args.path_or_run_id
    return Path(args.path_or_run_id), args.run_id


def _render_approval_decision(outcome: ApprovalDecisionOutcome, *, verb: str, past_participle: str) -> str:
    lines = [f"Orch {verb.capitalize()}", ""]

    if outcome.refusals:
        lines.append(f"{verb.capitalize()} refused:")
        lines.extend(f"  - {r.message}" for r in outcome.refusals)
        return "\n".join(lines)

    if outcome.already_decided:
        status = outcome.approval.status.value if outcome.approval is not None else "decided"
        lines.append(f"This approval was already {status}.")
    else:
        lines.append(f"Approval {past_participle}.")

    if outcome.run is not None:
        lines.append("")
        lines.append("Run:")
        lines.append(f"  {outcome.run.run_id}")
        if verb == "approve" and not outcome.already_decided:
            lines.append("")
            lines.append("Resume with:")
            lines.append(f"  orch resume {outcome.run.run_id}")
    return "\n".join(lines)


def _cmd_approve(args: argparse.Namespace) -> int:
    target, run_id = _parse_run_id_args(args)

    try:
        outcome: ApprovalDecisionOutcome = approve_run(target, run_id, note=args.note)
    except OrchError as exc:
        print(f"Orch could not record this approval: {exc}", file=sys.stderr)
        return EXIT_APPROVE_REFUSED

    print(_render_approval_decision(outcome, verb="approve", past_participle="recorded"))

    if outcome.refusals:
        return EXIT_APPROVE_REFUSED
    if outcome.already_decided:
        return EXIT_APPROVE_ALREADY_DECIDED
    return EXIT_APPROVE_RECORDED


def _render_rejection_result(outcome: RejectionOutcome) -> str:
    lines = ["Orch Rejection", ""]

    if outcome.refusals and not outcome.rejected:
        lines.append("Rejection refused:")
        lines.extend(f"  - {r.message}" for r in outcome.refusals)
        return "\n".join(lines)

    if outcome.already_decided:
        lines.append("This approval was already rejected.")
        if outcome.run is not None:
            lines.append("")
            lines.append("Run:")
            lines.append(f"  {outcome.run.run_id}")
        return "\n".join(lines)

    lines.append("Approval rejected.")
    lines.append("")
    lines.append("The task was cancelled.")
    lines.append("")

    if outcome.refusals:
        # Rejected, but rollback itself could not even be attempted safely
        # (e.g. the execution lock no longer matches) -- see `reject_run`.
        lines.extend(f"  ! {r.message}" for r in outcome.refusals)
        lines.append("")
        lines.append("Orch will not start another run until recovery is resolved.")
    elif outcome.manual_attention_paths:
        lines.append("Manual attention required:")
        lines.extend(f"  - {p}" for p in outcome.manual_attention_paths)
        lines.append("")
        lines.append("Orch will not start another run until recovery is resolved.")
    else:
        if outcome.rolled_back_paths:
            lines.append("Project changes were restored.")
        else:
            lines.append("No project files needed to be restored.")
        if outcome.lock_released:
            lines.append("Execution lock released.")

    if outcome.run is not None:
        lines.append("")
        lines.append("Run:")
        lines.append(f"  {outcome.run.run_id}")
    return "\n".join(lines)


def _cmd_reject(args: argparse.Namespace) -> int:
    target, run_id = _parse_run_id_args(args)

    try:
        outcome: RejectionOutcome = reject_run(target, run_id, note=args.note)
    except OrchError as exc:
        print(f"Orch could not record this rejection: {exc}", file=sys.stderr)
        return EXIT_REJECT_REFUSED

    print(_render_rejection_result(outcome))

    if not outcome.rejected:
        if outcome.already_decided:
            return EXIT_REJECT_ALREADY_DECIDED
        return EXIT_REJECT_REFUSED
    if outcome.manual_attention_paths or outcome.refusals:
        return EXIT_REJECT_INCOMPLETE_ROLLBACK
    return EXIT_REJECT_COMPLETED


def _render_resume_refusal(outcome: ResumeOutcome) -> str:
    lines = ["Orch Resume", "", "Resume refused:"]
    lines.extend(f"  - {r.message}" for r in outcome.refusals)
    lines.append("")
    lines.append("No files were changed. No command was executed.")
    return "\n".join(lines)


def _cmd_resume(args: argparse.Namespace) -> int:
    target, run_id = _parse_run_id_args(args)

    try:
        outcome: ResumeOutcome = resume_run(target, run_id)
    except OrchError as exc:
        print(f"Orch could not resume this run: {exc}", file=sys.stderr)
        return EXIT_RESUME_REFUSED

    if not outcome.resumed:
        print(_render_resume_refusal(outcome))
        return EXIT_RESUME_REFUSED

    run = outcome.run
    assert run is not None

    plan: ProjectPlan | None = None
    try:
        loaded = load_initialized_project(target)
        plan = load_plan(loaded.orch_dir, run.plan_id).plan
    except OrchError:
        pass  # Display-only lookup; the resume itself already completed either way.

    print(_render_run_result(run, plan))

    if run.status == RunStatus.SUCCEEDED:
        return EXIT_RESUME_SUCCEEDED
    if run.status == RunStatus.WAITING_FOR_APPROVAL:
        return EXIT_RESUME_PAUSED_AGAIN
    if summarize_file_changes(run).outcome == FileChangeOutcome.RESTORATION_INCOMPLETE:
        return EXIT_RESUME_ROLLBACK_FAILED
    if run.status == RunStatus.CANCELLED:
        return EXIT_RESUME_CANCELLED
    return EXIT_RESUME_EXECUTION_FAILED


_ORCHESTRATION_STATUS_HEADLINE = {
    OrchestrationStatus.GOAL_ALREADY_COMPLETE: "The manager considers the goal already complete.",
    OrchestrationStatus.AWAITING_HUMAN_INPUT: "The manager needs a human to answer a question before proceeding.",
    OrchestrationStatus.CANNOT_PROCEED: "The manager could not proceed.",
    OrchestrationStatus.MANAGER_DECISION_INVALID: "The manager's response was not valid.",
    OrchestrationStatus.MANAGER_PROVIDER_FAILED: "The manager provider could not complete this request.",
    OrchestrationStatus.WORKER_PROVIDER_FAILED: "The worker provider could not complete this request.",
    OrchestrationStatus.EXECUTION_FAILED: "Execution of the worker's plan did not succeed.",
    OrchestrationStatus.ROLLBACK_INCOMPLETE: "Execution failed AND automatic rollback did not fully complete.",
    OrchestrationStatus.CYCLE_COMPLETE: "Orchestration completed.",
    OrchestrationStatus.WAITING_FOR_PROVIDER: "Paused: waiting on a provider.",
    OrchestrationStatus.ITERATION_LIMIT_REACHED: "Iteration limit reached.",
    OrchestrationStatus.DUPLICATE_TASK_DETECTED: "The manager repeated the exact same task; stopped.",
}


def _render_iteration_block(session: OrchestrationSession, record: IterationRecord) -> list[str]:
    lines = [f"Iteration {record.iteration_number}/{session.max_iterations}"]
    task = next((t for t in session.worker_tasks if t.task_id == record.task_id), None)
    if task is not None:
        lines.append(f"  Manager -> {task.objective}")
    result = next((r for r in session.worker_results if r.task_id == record.task_id), None)
    if result is not None:
        lines.append("  Worker -> implemented" if result.kind.value == "proposed_plan" else f"  Worker -> {result.message or result.kind.value}")
    if record.run_id is not None:
        lines.append(f"  Run -> {record.run_id}")
    return lines


def _render_orchestration_result(session: OrchestrationSession) -> str:
    """Render one `OrchestrationSession` -- see `orch.orchestrator`'s
    module docstring. Every completed iteration is shown, in order, before
    the final/paused outcome -- never implies the loop continued (or is
    still running) when it did not.
    """
    lines = ["Orch Orchestration", "", "Goal:", f"  {session.original_goal}", ""]

    if session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT and session.human_questions:
        for record in session.iterations:
            lines.extend(_render_iteration_block(session, record))
            lines.append("")
        lines.append("Manager needs input:")
        lines.extend(f"  - {q}" for q in session.human_questions)
        lines.append("")
        lines.append("Orchestration paused -- no answer was fabricated, and no work was delegated.")
        lines.append("")
        lines.append("Session:")
        lines.append(f"  {session.orchestration_id}")
        lines.append("")
        lines.append("Answer with:")
        lines.append(f'  orch orchestrate-answer {session.orchestration_id} --answer "..."')
        return "\n".join(lines)

    if session.status == OrchestrationStatus.WAITING_FOR_APPROVAL:
        for record in session.iterations:
            lines.extend(_render_iteration_block(session, record))
            lines.append("")
        lines.append("Paused for human approval.")
        lines.append("")
        lines.append("Run:")
        lines.append(f"  {session.pending_run_id}")
        lines.append("")
        lines.append("Approval:")
        lines.append(f"  {session.pending_approval_id}")
        lines.append("")
        lines.append("Session:")
        lines.append(f"  {session.orchestration_id}")
        lines.append("")
        lines.append(f"Approve with:   orch approve {session.pending_run_id}")
        lines.append(f"Reject with:    orch reject {session.pending_run_id}")
        lines.append(f"Then resume:    orch orchestrate-resume {session.orchestration_id}")
        return "\n".join(lines)

    if session.status == OrchestrationStatus.WAITING_FOR_PROVIDER:
        wait = session.pending_provider_wait
        for record in session.iterations:
            lines.extend(_render_iteration_block(session, record))
            lines.append("")
        lines.append("Paused:")
        if wait is not None:
            label = wait.provider or wait.role
            lines.append(f"  {label} ({wait.role} {wait.invocation_type}) is currently unavailable: {wait.reason or wait.status}")
        lines.append("")
        lines.append("Session:")
        lines.append(f"  {session.orchestration_id}")
        lines.append("")
        lines.append("Resume later:")
        lines.append(f"  orch orchestrate-resume {session.orchestration_id}")
        return "\n".join(lines)

    for record in session.iterations:
        lines.extend(_render_iteration_block(session, record))
        lines.append("")

    lines.append(_ORCHESTRATION_STATUS_HEADLINE.get(session.status, session.status.value))
    if session.error_message:
        lines.append(f"  {session.error_message}")
    lines.append("")
    if len(session.manager_decisions) > 1 and session.manager_decisions[-1].decision_type.value == "delegate_task":
        lines.append("Next proposed task (not executed):")
        lines.append(f"  {session.manager_decisions[-1].objective}")
        lines.append("")
    lines.append("No further automatic iteration will occur.")
    lines.append("")
    lines.append("Session:")
    lines.append(f"  {session.orchestration_id}")
    return "\n".join(lines)


_ORCHESTRATE_EXIT_CODES: dict[OrchestrationStatus, int] = {
    OrchestrationStatus.CYCLE_COMPLETE: EXIT_ORCHESTRATE_CYCLE_COMPLETE,
    OrchestrationStatus.GOAL_ALREADY_COMPLETE: EXIT_ORCHESTRATE_GOAL_ALREADY_COMPLETE,
    OrchestrationStatus.WAITING_FOR_APPROVAL: EXIT_ORCHESTRATE_WAITING_FOR_APPROVAL,
    OrchestrationStatus.AWAITING_HUMAN_INPUT: EXIT_ORCHESTRATE_AWAITING_HUMAN_INPUT,
    OrchestrationStatus.EXECUTION_FAILED: EXIT_ORCHESTRATE_EXECUTION_FAILED,
    OrchestrationStatus.ROLLBACK_INCOMPLETE: EXIT_ORCHESTRATE_ROLLBACK_INCOMPLETE,
    OrchestrationStatus.CANNOT_PROCEED: EXIT_ORCHESTRATE_CANNOT_PROCEED,
    OrchestrationStatus.MANAGER_DECISION_INVALID: EXIT_ORCHESTRATE_MANAGER_FAILED,
    OrchestrationStatus.MANAGER_PROVIDER_FAILED: EXIT_ORCHESTRATE_MANAGER_FAILED,
    OrchestrationStatus.WORKER_PROVIDER_FAILED: EXIT_ORCHESTRATE_WORKER_FAILED,
    OrchestrationStatus.WAITING_FOR_PROVIDER: EXIT_ORCHESTRATE_WAITING_FOR_PROVIDER,
    OrchestrationStatus.ITERATION_LIMIT_REACHED: EXIT_ORCHESTRATE_ITERATION_LIMIT_REACHED,
    OrchestrationStatus.DUPLICATE_TASK_DETECTED: EXIT_ORCHESTRATE_DUPLICATE_TASK_DETECTED,
    OrchestrationStatus.BLOCKED_CAPABILITY: EXIT_ORCHESTRATE_BLOCKED_CAPABILITY,
}


def _cmd_orchestrate(args: argparse.Namespace) -> int:
    if args.goal is None:
        target = Path.cwd()
        goal = args.goal_or_path
    else:
        target = Path(args.goal_or_path)
        goal = args.goal

    print(f"Orch Orchestration -- bounded, automatic manager/worker iterations (max {args.max_iterations}).")
    print("Stops at goal-complete, a question, an approval pause, a provider pause, or the iteration limit.")
    print("Never spends paid provider usage automatically.")
    if args.confirm_auto_reload_off:
        print(
            "--confirm-auto-reload-off supplied: a real Codex-CLI manager/worker-fallback call may "
            "proceed under the narrower NO_PAID_FALLBACK policy if every other condition is met."
        )
    print()

    try:
        session = run_orchestration_cycle(
            target, goal, max_iterations=args.max_iterations,
            human_auto_reload_confirmed_off=args.confirm_auto_reload_off,
        )
    except OrchestrationClaimHeldError as exc:
        print(f"Orch could not start a new orchestration: {exc}", file=sys.stderr)
        print("Another Orch operation is already in progress for this project. Retry shortly.", file=sys.stderr)
        return EXIT_ORCHESTRATE_CLAIM_HELD
    except OrchError as exc:
        print(f"Orch could not run an orchestration cycle: {exc}", file=sys.stderr)
        return EXIT_GENERAL_ERROR

    print(_render_orchestration_result(session))
    return _ORCHESTRATE_EXIT_CODES.get(session.status, EXIT_GENERAL_ERROR)


def _render_orchestrate_resume_refusal(refusals: tuple[OrchestrationRefusal, ...]) -> str:
    lines = ["Orch Orchestration Resume", "", "Resume refused:"]
    lines.extend(f"  - {r.message}" for r in refusals)
    return "\n".join(lines)


def _cmd_orchestrate_resume(args: argparse.Namespace) -> int:
    if args.orchestration_id is None:
        target = Path.cwd()
        orchestration_id = args.path_or_orchestration_id
    else:
        target = Path(args.path_or_orchestration_id)
        orchestration_id = args.orchestration_id

    try:
        outcome: ResumeOrchestrationOutcome = resume_orchestration_cycle(
            target, orchestration_id, human_auto_reload_confirmed_off=args.confirm_auto_reload_off,
        )
    except OrchError as exc:
        print(f"Orch could not resume this orchestration: {exc}", file=sys.stderr)
        return EXIT_ORCHESTRATE_RESUME_REFUSED

    if not outcome.resumed:
        print(_render_orchestrate_resume_refusal(outcome.refusals))
        return EXIT_ORCHESTRATE_RESUME_REFUSED

    session = outcome.session
    assert session is not None
    print(_render_orchestration_result(session))
    return _ORCHESTRATE_EXIT_CODES.get(session.status, EXIT_GENERAL_ERROR)


def _render_orchestrate_answer_result(outcome: SubmitAnswersOutcome) -> str:
    lines = ["Orch Orchestration Answer", ""]
    if not outcome.recorded:
        lines.append("Answer refused:")
        lines.extend(f"  - {r.message}" for r in outcome.refusals)
        return "\n".join(lines)

    lines.append("Answer(s) recorded.")
    if outcome.session is not None:
        lines.append("")
        lines.append("Session:")
        lines.append(f"  {outcome.session.orchestration_id}")
        lines.append("")
        lines.append("Resume with:")
        lines.append(f"  orch orchestrate-resume {outcome.session.orchestration_id}")
    return "\n".join(lines)


def _cmd_orchestrate_answer(args: argparse.Namespace) -> int:
    if args.orchestration_id is None:
        target = Path.cwd()
        orchestration_id = args.path_or_orchestration_id
    else:
        target = Path(args.path_or_orchestration_id)
        orchestration_id = args.orchestration_id

    try:
        outcome: SubmitAnswersOutcome = submit_human_answers(target, orchestration_id, args.answer)
    except OrchError as exc:
        print(f"Orch could not record this answer: {exc}", file=sys.stderr)
        return EXIT_ORCHESTRATE_ANSWER_REFUSED

    print(_render_orchestrate_answer_result(outcome))
    return EXIT_ORCHESTRATE_ANSWER_RECORDED if outcome.recorded else EXIT_ORCHESTRATE_ANSWER_REFUSED


_ROADMAP_STAGE_STATUS_LABEL: dict[StageStatus, str] = {
    StageStatus.PENDING: "PENDING",
    StageStatus.ACTIVE: "ACTIVE",
    StageStatus.COMPLETE: "COMPLETE",
    StageStatus.WAITING_FOR_HUMAN: "WAITING_FOR_HUMAN",
    StageStatus.WAITING_FOR_APPROVAL: "WAITING_FOR_APPROVAL",
    StageStatus.WAITING_FOR_PROVIDER: "WAITING_FOR_PROVIDER",
    StageStatus.INCOMPLETE_ITERATION_LIMIT: "INCOMPLETE (iteration bound)",
    StageStatus.BLOCKED: "BLOCKED",
    StageStatus.FAILED: "FAILED",
}

_ROADMAP_EXIT_CODES: dict[RoadmapStatus, int] = {
    RoadmapStatus.RUNNING: EXIT_ROADMAP_RUNNING,
    RoadmapStatus.AWAITING_HUMAN_INPUT: EXIT_ROADMAP_AWAITING_HUMAN_INPUT,
    RoadmapStatus.WAITING_FOR_APPROVAL: EXIT_ROADMAP_WAITING_FOR_APPROVAL,
    RoadmapStatus.WAITING_FOR_PROVIDER: EXIT_ROADMAP_WAITING_FOR_PROVIDER,
    RoadmapStatus.STAGE_BLOCKED: EXIT_ROADMAP_STAGE_BLOCKED,
    RoadmapStatus.STAGE_BLOCKED_CONVERGENCE: EXIT_ROADMAP_STAGE_BLOCKED_CONVERGENCE,
    RoadmapStatus.STAGE_FAILED: EXIT_ROADMAP_STAGE_FAILED,
    RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED: EXIT_ROADMAP_TOTAL_ITERATION_LIMIT_REACHED,
    RoadmapStatus.PROJECT_COMPLETE: EXIT_ROADMAP_PROJECT_COMPLETE,
}


def _render_roadmap_progress(state: RoadmapRunState) -> str:
    """Render one `RoadmapRunState`'s stage-progress table -- see this
    milestone's "OUTPUT / FUTURE GUI STATE" requirement. A future GUI
    consumes the SAME `RoadmapRunState`/`RoadmapRunView` this renders,
    never CLI text -- see `orch.roadmap_orchestrator.describe_roadmap_run`.
    """
    current = state.current_stage
    lines = [state.roadmap_name, "", f"Stage {state.current_stage_index + 1}/{len(state.stages)}", f"{current.title}  {_ROADMAP_STAGE_STATUS_LABEL.get(current.status, current.status.value)}", ""]
    lines.append("Stage progress:")
    for stage in state.stages:
        label = _ROADMAP_STAGE_STATUS_LABEL.get(stage.status, stage.status.value)
        lines.append(f"    {stage.title:<24} {label}")
    lines.append("")
    lines.append(f"Roadmap status: {state.status.value}")
    if state.error_message:
        lines.append(f"  {state.error_message}")
    lines.append("")
    lines.append("Roadmap run:")
    lines.append(f"  {state.roadmap_run_id}")
    return "\n".join(lines)


def _render_roadmap_pause_hints(state: RoadmapRunState) -> list[str]:
    stage = state.current_stage
    active = stage.active_attempt
    lines: list[str] = []
    if state.status == RoadmapStatus.AWAITING_HUMAN_INPUT:
        lines.append("")
        lines.append(f'Answer with:   orch roadmap answer PATH {state.roadmap_run_id} --answer "..."')
        lines.append(f"Then resume:   orch roadmap resume PATH {state.roadmap_run_id}")
    elif state.status == RoadmapStatus.WAITING_FOR_APPROVAL and active is not None:
        lines.append("")
        lines.append("See 'orch roadmap status' for the exact run/approval IDs to approve or reject.")
        lines.append(f"Then resume:   orch roadmap resume PATH {state.roadmap_run_id}")
    elif state.status == RoadmapStatus.WAITING_FOR_PROVIDER:
        lines.append("")
        lines.append(f"Resume later:  orch roadmap resume PATH {state.roadmap_run_id}")
    elif state.status == RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED:
        lines.append("")
        lines.append("The roadmap's overall iteration budget is exhausted.")
        lines.append(f"Resume with a higher budget:   orch roadmap resume PATH {state.roadmap_run_id} --max-total-iterations N")
    elif state.status in (RoadmapStatus.STAGE_BLOCKED, RoadmapStatus.STAGE_FAILED):
        lines.append("")
        lines.append("This stage requires human attention -- see 'orch roadmap status' for full attempt history.")
    elif state.status == RoadmapStatus.STAGE_BLOCKED_CONVERGENCE:
        lines.append("")
        lines.append(
            "This stage stopped: repeated equivalent work produced no new evidence. See 'orch roadmap status' "
            "for the accumulated evidence and the manager's repeated objective."
        )
    return lines


def _render_roadmap_result(state: RoadmapRunState) -> str:
    lines = [_render_roadmap_progress(state)]
    lines.extend(_render_roadmap_pause_hints(state))
    return "\n".join(lines)


def _cmd_roadmap_validate(args: argparse.Namespace) -> int:
    target = Path(args.path)
    try:
        roadmap = load_roadmap_definition(target)
    except OrchError as exc:
        print(f"Roadmap invalid: {exc}", file=sys.stderr)
        return EXIT_ROADMAP_INVALID

    print(f"Roadmap valid: {roadmap.name}")
    print(f"Goal: {roadmap.goal}")
    print(f"Stages ({len(roadmap.stages)}):")
    for index, stage in enumerate(roadmap.stages):
        print(f"  {index + 1}. {stage.stage_id} -- {stage.title}")
    return EXIT_ROADMAP_VALID


def _cmd_roadmap_start(args: argparse.Namespace) -> int:
    target = Path(args.path)
    print(f"Orch Roadmap -- bounded, automatic stage-by-stage orchestration (max {args.max_stage_iterations}/stage, {args.max_total_iterations} total).")
    print("Advances between stages automatically. Pauses for human input, approval, provider limits, or a genuine block/failure.")
    print("Never spends paid provider usage automatically.")
    if args.confirm_auto_reload_off:
        print(
            "--confirm-auto-reload-off supplied: a real Codex-CLI manager/worker-fallback call may "
            "proceed under the narrower NO_PAID_FALLBACK policy if every other condition is met."
        )
    print()

    try:
        state = start_roadmap_run(
            target, max_stage_iterations=args.max_stage_iterations, max_total_iterations=args.max_total_iterations,
            human_auto_reload_confirmed_off=args.confirm_auto_reload_off,
        )
    except OrchError as exc:
        print(f"Orch could not start this roadmap run: {exc}", file=sys.stderr)
        return EXIT_ROADMAP_CLAIM_HELD if "claim" in str(exc).lower() else EXIT_GENERAL_ERROR

    print(_render_roadmap_result(state))
    return _ROADMAP_EXIT_CODES.get(state.status, EXIT_GENERAL_ERROR)


def _cmd_roadmap_resume(args: argparse.Namespace) -> int:
    target = Path(args.path)
    try:
        state = resume_roadmap_run(
            target, args.roadmap_run_id, human_auto_reload_confirmed_off=args.confirm_auto_reload_off,
            max_total_iterations_override=args.max_total_iterations,
        )
    except OrchError as exc:
        print(f"Orch could not resume this roadmap run: {exc}", file=sys.stderr)
        return EXIT_ROADMAP_RESUME_REFUSED

    print(_render_roadmap_result(state))
    return _ROADMAP_EXIT_CODES.get(state.status, EXIT_GENERAL_ERROR)


def _cmd_roadmap_answer(args: argparse.Namespace) -> int:
    target = Path(args.path)
    try:
        outcome: SubmitRoadmapAnswersOutcome = submit_roadmap_human_answers(target, args.roadmap_run_id, args.answer)
    except OrchError as exc:
        print(f"Orch could not record this answer: {exc}", file=sys.stderr)
        return EXIT_ROADMAP_ANSWER_REFUSED

    print("Orch Roadmap Answer")
    print()
    print(outcome.message)
    return EXIT_ROADMAP_ANSWER_RECORDED if outcome.recorded else EXIT_ROADMAP_ANSWER_REFUSED


def _render_roadmap_status(view: RoadmapRunView) -> str:
    lines = [_render_roadmap_progress(view.state), ""]
    if view.blockers:
        lines.append(f"Blocker: {', '.join(view.blockers)}")
    else:
        lines.append("Blocker: none")
    lines.append("")
    for stage_view in view.stages:
        record = stage_view.record
        lines.append(f"Stage '{record.stage_id}' ({record.status.value}):")
        verified, partial, unverified = stage_view.acceptance_criteria_counts
        if verified or partial or unverified:
            lines.append(f"  Acceptance criteria: {verified} VERIFIED / {partial} PARTIAL / {unverified} UNVERIFIED")
        if stage_view.latest_manager_decision_kind:
            lines.append(f"  Latest manager decision: {stage_view.latest_manager_decision_kind}")
        lines.append(f"  Evidence: {stage_view.evidence_progress}")
        counts = stage_view.question_counts
        if any(counts.values()):
            lines.append(
                f"  Questions: {counts['routine_resolved']} routine (auto-resolved), "
                f"{counts['capability_related']} capability-related, "
                f"{counts['human_required_pending']} human-required pending"
            )
        if stage_view.evidence is not None and not stage_view.evidence.rollback.complete:
            lines.append(f"  Rollback: INCOMPLETE -- {stage_view.evidence.rollback.failure_reason}")
        for attempt, session in zip(record.attempts, stage_view.sessions):
            ended = attempt.ended_status or "active"
            lines.append(f"  Attempt {attempt.attempt_number}: {attempt.orchestration_id} -- {ended} ({attempt.iterations_used} iteration(s))")
            if session.status == OrchestrationStatus.WAITING_FOR_APPROVAL:
                lines.append(f"    Run: {session.pending_run_id}")
                lines.append(f"    Approval: {session.pending_approval_id}")
                lines.append(f"    Approve with:  orch approve {session.pending_run_id}")
                lines.append(f"    Reject with:   orch reject {session.pending_run_id}")
                lines.append(f"    Then resume:   orch resume {session.pending_run_id}")
            if session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT and session.human_questions:
                lines.append("    Question(s):")
                lines.extend(f"      - {q}" for q in session.human_questions)
            if attempt.outcome_note:
                lines.append(f"    Note: {attempt.outcome_note}")
        lines.append("")
    return "\n".join(lines)


def _cmd_roadmap_status(args: argparse.Namespace) -> int:
    target = Path(args.path)
    try:
        view = describe_roadmap_run(target, args.roadmap_run_id, stage_id=args.stage)
    except OrchError as exc:
        print(f"Orch could not load this roadmap run: {exc}", file=sys.stderr)
        return EXIT_ROADMAP_STATUS_NOT_FOUND

    print(_render_roadmap_status(view))
    return EXIT_SUCCESS


def _render_recovery_refusal(outcome: RecoveryOutcome) -> str:
    lines = ["Orch Recovery", "", "Recovery refused:"]
    lines.extend(f"  - {refusal.message}" for refusal in outcome.eligibility.refusals)
    lines.append("")
    lines.append("No files were changed. No RunRecord or execution lock was touched.")
    return "\n".join(lines)


def _render_recovery_result(outcome: RecoveryOutcome) -> str:
    run = outcome.run
    assert run is not None

    lines = ["Orch Recovery", "", "Run:", f"  {run.run_id}", ""]

    for path in outcome.recovered_paths:
        lines.append(f"  ✓ Restored {path}")
    for path in outcome.already_resolved_paths:
        lines.append(f"  ✓ Already resolved: {path}")
    for path in outcome.manual_attention_paths:
        lines.append(f"  ! Could not safely restore {path}")
    if outcome.recovered_paths or outcome.already_resolved_paths or outcome.manual_attention_paths:
        lines.append("")

    if outcome.manual_attention_paths:
        lines.append("Manual attention required:")
        lines.extend(f"  - {path}" for path in outcome.manual_attention_paths)
        lines.append("")
        lines.append("Orch will not start another run against this project until recovery is resolved.")
    else:
        if outcome.recovered_paths:
            lines.append("✓ Project restored")
        else:
            lines.append("No project file recovery was needed.")
        if outcome.lock_released:
            lines.append("✓ Execution lock released")

    lines.append("")
    if run.status == RunStatus.SUCCEEDED:
        lines.append("Original task succeeded; its changes remain in place.")
    elif run.status == RunStatus.CANCELLED:
        lines.append("Original task remains cancelled/interrupted.")
    else:
        lines.append("Original task remains failed/interrupted.")

    if outcome.message:
        lines.append("")
        lines.append(outcome.message)

    return "\n".join(lines)


def _cmd_recover(args: argparse.Namespace) -> int:
    if args.run_id is None:
        target = Path.cwd()
        run_id = args.path_or_run_id
    else:
        target = Path(args.path_or_run_id)
        run_id = args.run_id

    try:
        outcome: RecoveryOutcome = recover_run(target, run_id)
    except OrchError as exc:
        print(f"Orch could not recover this run: {exc}", file=sys.stderr)
        return EXIT_RECOVER_REFUSED

    if not outcome.attempted:
        print(_render_recovery_refusal(outcome))
        return EXIT_RECOVER_REFUSED

    print(_render_recovery_result(outcome))

    if outcome.manual_attention_paths:
        return EXIT_RECOVER_INCOMPLETE
    if outcome.recovered_paths or outcome.lock_released:
        return EXIT_RECOVER_SUCCEEDED
    return EXIT_RECOVER_NOT_NEEDED


def _cmd_projects(args: argparse.Namespace) -> int:
    registry = ProjectRegistry()
    try:
        projects = registry.list_projects()
    except OrchError as exc:
        print(f"Orch could not read the project registry: {exc}", file=sys.stderr)
        return 1

    if not projects:
        print("No Orch projects are registered.")
        return 0

    name_width = max(len("NAME"), *(len(p.name) for p in projects))
    status_width = max(len("STATUS"), *(len(p.init_status) for p in projects))

    print(f"{'NAME':<{name_width}}  {'STATUS':<{status_width}}  ROOT")
    for project in projects:
        print(f"{project.name:<{name_width}}  {project.init_status:<{status_width}}  {project.root}")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    """Start the local Orch web UI, or reuse an already-running instance.

    Calls `ui_server.create_app`/`ui_server.build_server`/`ui_server.serve`/
    `instance_lock.acquire_or_find_running_instance`/`webbrowser.open` by
    name (module-level lookups at call time, not bound-at-definition
    defaults) -- the same `monkeypatch.setattr(cli.ui_server, "...", fake)`
    seam every other CLI command in this module already uses (see
    `run_project_analysis_with_fallback`/`start_run` etc. above), so no
    test ever binds a real socket, opens a real browser, or touches the
    real instance lock.

    SINGLETON REUSE (Phase 4B M7): before binding anything, this acquires
    (or discovers) the global instance lock (see `orch.instance_lock`). A
    second `orch ui`/`OrchLauncher.exe` launch while a first is still
    healthy never starts a competing backend -- it opens a browser tab at
    the FIRST instance's own bind_host/port instead and returns
    immediately. Only the process that actually wins the lock ever calls
    `ui_server.build_server`/`ui_server.serve`, and only that process ever
    releases the lock (in `finally`, once `serve` returns -- see
    `orch.ui_server`'s "DETERMINISTIC SERVER LIFETIME").
    """
    host: str = args.host
    port: int = args.port

    if not ui_server.is_loopback_host(host) and not args.unsafe_allow_remote:
        print(
            f"Orch UI refused to start: --host {host} is not a loopback address.\n"
            "Binding Orch's UI to a non-loopback address exposes this project's data and "
            "action endpoints (answers, approvals, resume) to your network. Pass "
            "--unsafe-allow-remote to override, understanding this risk.",
            file=sys.stderr,
        )
        return EXIT_UI_REFUSED

    outcome = instance_lock.acquire_or_find_running_instance(bind_host=host, port=port)

    if outcome.status == "corrupt":
        print(
            f"Orch UI refused to start: the instance lock could not be read ({outcome.error}).\n"
            "If you are certain no other Orch instance is running, remove the instance lock file "
            "under your Orch home directory and try again.",
            file=sys.stderr,
        )
        return EXIT_UI_INSTANCE_LOCK_ERROR

    if outcome.status == "already_running":
        existing = outcome.lock
        assert existing is not None
        url = f"http://{existing.bind_host}:{existing.port}"
        print(f"Orch is already running at {url} -- reusing the existing instance.")
        if not args.no_browser:
            webbrowser.open(url)
        return EXIT_SUCCESS

    lock = outcome.lock
    assert lock is not None

    app = ui_server.create_app()
    app.state.orch_host = host
    app.state.orch_port = port
    app.state.instance_control_id = lock.control_id
    url = f"http://{host}:{port}"

    lines = ["Orch UI", "", f"Running at {url}"]
    if ui_server.resolve_frontend_dist() is None:
        lines.append("(Frontend not built yet -- serving the API only. Run 'cd web && npm install && npm run build'.)")
    lines.append("")
    lines.append("Press Ctrl+C to stop, or run 'orch stop' from another terminal.")
    print("\n".join(lines))

    server = ui_server.build_server(app, host=host, port=port)
    app.state.uvicorn_server = server

    def _open_browser() -> None:
        if not args.no_browser:
            webbrowser.open(url)

    try:
        ui_server.serve(server, host=host, port=port, on_ready=_open_browser)
    finally:
        instance_lock.release_instance_lock(lock)

    return EXIT_SUCCESS


_STOP_WAIT_TIMEOUT_SECONDS = 15.0
_STOP_POLL_INTERVAL_SECONDS = 0.1


def _cmd_stop(args: argparse.Namespace) -> int:
    """Gracefully stop a running Orch UI backend.

    Reads the current instance lock (see `orch.instance_lock`) and POSTs
    the loopback-only `/api/v1/system/shutdown` route with that lock's own
    `control_id` -- never a bare process kill (see `orch.api.routes.system`
    module docstring). Always dials `127.0.0.1`, never `lock.bind_host`
    itself, so this remains loopback-only even for an instance started
    with `--unsafe-allow-remote`. Waits for the instance lock to actually
    clear before reporting success, since `should_exit = True` makes the
    owning process's `ui_server.serve` return and release the lock
    asynchronously, not instantly.
    """
    try:
        lock = instance_lock.read_instance_lock()
    except instance_lock.InstanceLockCorruptionError as exc:
        print(f"orch stop failed: the instance lock could not be read ({exc}).", file=sys.stderr)
        return EXIT_STOP_FAILED

    if lock is None:
        print("Orch is not running (no instance lock found).")
        return EXIT_STOP_NOT_RUNNING

    url = f"http://127.0.0.1:{lock.port}/api/v1/system/shutdown"
    body = json.dumps({"instance_id": lock.control_id}).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:  # noqa: S310 -- fixed loopback URL, never user input
            if response.status != 200:
                print(f"orch stop failed: unexpected response status {response.status}.", file=sys.stderr)
                return EXIT_STOP_FAILED
    except urllib.error.URLError as exc:
        print(f"orch stop failed: could not reach the running Orch instance ({exc}).", file=sys.stderr)
        return EXIT_STOP_FAILED

    deadline = time.monotonic() + _STOP_WAIT_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        current = instance_lock.read_instance_lock()
        if current is None or current.process_id != lock.process_id:
            print("Orch stopped.")
            return EXIT_SUCCESS
        time.sleep(_STOP_POLL_INTERVAL_SECONDS)

    print("orch stop: shutdown was requested but Orch has not exited yet.", file=sys.stderr)
    return EXIT_STOP_TIMED_OUT


# `orch doctor` v2 (Phase 4A M3) -- see `_cmd_doctor` docstring.
# CONNECTION-oriented, not role-oriented: `codex-cli` appears ONCE, carrying
# every role it plays (see `orch.provider_status`'s module docstring).
#
# The ONLY provider-specific knowledge this command adds on top of
# `describe_provider_status()`: which literal login command resolves a
# given RUNTIME-SUPPORTED connection's `auth_required` status. Both
# commands are already verified, real remediation text produced elsewhere
# in this codebase (`orch.providers.claude._interpret_result`'s "try
# `claude login`" and `orch.providers.codex_account`'s
# `_AUTH_REQUIRED_MARKERS`/`_classify_subscription_safety`'s "Run `codex
# login`" guidance) -- never guessed here, and NEVER populated for a
# declared-but-not-yet-implemented connection (`runtime_supported=False`):
# there is no login command that would make an unimplemented connection
# type runnable. Deliberately NOT populated for any other status either:
# `unavailable` needs an install, not a login; `billing_uncertain`/
# `usage_limited` each need their own `detail_message`-specific explanation
# that `orch doctor` must not oversimplify into a single command.
_DOCTOR_LOGIN_COMMAND_BY_VENDOR_AND_CONNECTION_TYPE: dict[tuple[str, str], str] = {
    ("anthropic", "local_subscription_cli"): "claude login",
    ("openai", "local_subscription_cli"): "codex login",
}


def _doctor_login_command(info: ProviderConnectionStatus) -> str | None:
    if info.status != "auth_required":
        return None
    return _DOCTOR_LOGIN_COMMAND_BY_VENDOR_AND_CONNECTION_TYPE.get((info.vendor, info.connection_type))


def _doctor_overall_status(connections: tuple[ProviderConnectionStatus, ...]) -> str:
    """"ready" iff every connection actually IN USE (assigned to at least
    one role -- manager, primary_worker, OR fallback_worker) is
    `execution_ready`. A declared-but-unassigned connection never blocks
    readiness -- only what Orch has actually been configured to reach for
    matters here.

    `execution_ready`, NOT `status == "available"` (see
    `orch.provider_status`'s module docstring "`execution_ready` IS NOT
    `status == "available"`"): for a `LOCAL_SUBSCRIPTION_CLI` connection
    the two are identical (an unchanged formula, so this is a strict
    upgrade with zero behavior change for Claude Code/Codex CLI), but for
    an `anthropic`+`api_key` connection `execution_ready` can be `True`
    while `status` stays `None` (no safe, non-billed remote check
    exists) -- doctor reports `overall_status: "ready"` for that case
    while STILL showing `status: null`/"Remote validity: not verified"
    per-connection; this is intentional, truthful behavior, never
    fabricated "available".

    DOCTOR'S "ready" MEANS "Orch's BROADER CONFIGURED ENVIRONMENT is
    healthy" -- deliberately BROADER than, and NOT the same question as,
    "can THIS project launch right now." The latter
    (`web/src/components/ProviderReadiness.tsx`'s launch gate) considers
    ONLY active roles (manager/primary_worker) and explicitly treats a
    fallback-only connection as optional. Doctor, by contrast, continues
    to include fallback-only connections in its `overall_status` -- an
    unhealthy configured fallback is still something a human operating
    this machine should see flagged, even though it would never by itself
    block a project from starting. These two "ready" signals are
    deliberately NOT the same question and must not be conflated.
    """
    active = [info for info in connections if info.roles]
    return "ready" if all(info.execution_ready for info in active) else "attention_needed"


def _doctor_to_dict(connections: tuple[ProviderConnectionStatus, ...], overall_status: str) -> dict[str, object]:
    """Deterministic, schema-versioned JSON shape for `orch doctor --json` --
    the ONE thing `setup-beta.ps1` (or any other tool) should ever parse.
    Every field is a straight copy of `ProviderConnectionStatus`/
    `_doctor_login_command` -- never re-derived or reinterpreted, so this
    can never silently drift from what `describe_provider_status()` (the
    same read-only check the GUI already trusts) actually found.

    SCHEMA_VERSION 2 (bumped from 1): entries are now CONNECTIONS, not
    roles -- the top-level array is `connections`, not `providers`, and
    each entry carries a `roles` array plus `runtime_supported`/
    `implementation_status` instead of a single `role` string. `status` is
    `null` exactly when `runtime_supported` is `false` -- an unimplemented
    connection type was never actually probed, so no operational status
    exists to report (see `orch.provider_status`'s module docstring).
    """
    return {
        "schema_version": 2,
        "overall_status": overall_status,
        "connections": [
            {
                "connection_id": info.connection_id,
                "vendor": info.vendor,
                "connection_type": info.connection_type,
                "display_name": info.display_name,
                "roles": list(info.roles),
                "runtime_supported": info.runtime_supported,
                "implementation_status": info.implementation_status,
                "status": info.status,
                "billing_model": info.billing_model,
                "authenticated": info.authenticated,
                "subscription_type": info.subscription_type,
                "detail_message": info.detail_message,
                "subscription_only": info.subscription_only,
                "paid_fallback_allowed": info.paid_fallback_allowed,
                "credential_configured": info.credential_configured,
                "billing_authorized": info.billing_authorized,
                "execution_ready": info.execution_ready,
                "login_command": _doctor_login_command(info),
            }
            for info in connections
        ],
    }


_DOCTOR_ROLE_LABELS: dict[str, str] = {
    "manager": "Manager",
    "primary_worker": "Primary Worker",
    "fallback_worker": "Fallback Worker",
}


def _render_doctor_text(connections: tuple[ProviderConnectionStatus, ...], overall_status: str) -> str:
    lines = ["Orch Doctor", "", "Read-only provider status -- no model calls were made.", ""]
    for info in connections:
        role_text = ", ".join(_DOCTOR_ROLE_LABELS.get(role, role) for role in info.roles) or "unassigned"
        lines.append(f"{info.display_name} ({info.vendor} / {info.connection_type}) -- {role_text}")

        if not info.runtime_supported:
            lines.append("  Implementation: Not supported by this Orch version yet.")
            lines.append(f"  {info.detail_message}")
            lines.append("")
            continue

        billing_text = "Included plan usage" if info.billing_model == "included_plan" else "Provider usage charges apply"

        if info.credential_configured is not None or info.billing_authorized is not None:
            # A connection type with LOCAL, non-operational state (e.g.
            # anthropic+api_key) -- status stays "not checked" rather than
            # a fabricated operational result; see
            # `orch.provider_status`'s module docstring.
            lines.append(f"  Operational status: {'not checked' if info.status is None else info.status}")
            lines.append(f"  Credential: {'configured' if info.credential_configured else 'not configured'}")
            lines.append(f"  Billing: {billing_text} ({'authorized' if info.billing_authorized else 'not authorized'})")
            lines.append("  Remote validity: not verified")
            lines.append(f"  Execution ready: {'yes' if info.execution_ready else 'no'}")
        else:
            lines.append(f"  Status: {info.status}")
            auth_text = "Unknown" if info.authenticated is None else ("Authenticated" if info.authenticated else "Not authenticated")
            lines.append(f"  Authentication: {auth_text}")
            lines.append(f"  Billing: {billing_text}")
            lines.append(f"  Subscription: {info.subscription_type or 'Not reliably known'}")

        if info.detail_message:
            lines.append(f"  {info.detail_message}")
        login_command = _doctor_login_command(info)
        if login_command:
            lines.append(f"  Next step: {login_command}")
        lines.append("")
    lines.append(f"Overall: {overall_status}")
    return "\n".join(lines)


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Read-only diagnostic of provider CONNECTION availability/authentication.

    A thin call-through to `orch.provider_status.describe_provider_status`
    -- the exact same read-only account/auth checks the web UI's
    `/api/v1/providers` route already trusts (no model call, no login
    initiation, no provider mutation, no billing change of any kind).

    EXIT CODE SEMANTICS: this command's exit code reflects only whether the
    diagnostic itself could run -- `0` whenever it completed (REGARDLESS of
    whether every connection turned out ready; see `--json`'s
    `overall_status`), and `EXIT_GENERAL_ERROR` only for a genuine internal/
    configuration failure (e.g. `config/global.yaml` itself is invalid).
    Missing/unauthenticated connections are a normal, expected first-run
    result, reported as DATA (`overall_status: "attention_needed"`, each
    connection's own `status`), never as a process failure a script/CI/
    installer would misinterpret as "setup broke."
    """
    try:
        connections = describe_provider_status()
    except OrchError as exc:
        print(f"Orch could not complete the provider diagnostic: {exc}", file=sys.stderr)
        return EXIT_GENERAL_ERROR

    overall_status = _doctor_overall_status(connections)

    if args.json:
        print(json.dumps(_doctor_to_dict(connections, overall_status), indent=2))
    else:
        print(_render_doctor_text(connections, overall_status))

    return EXIT_SUCCESS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orch",
        description="Universal, provider-agnostic AI project orchestrator.",
    )
    parser.add_argument("--version", action="version", version=f"orch {__version__}")

    subparsers = parser.add_subparsers(dest="command")

    init_parser = subparsers.add_parser(
        "init",
        help="Validate a project, run read-only AI analysis, and preview it.",
    )
    init_parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Project directory (defaults to the current directory).",
    )
    init_parser.set_defaults(func=_cmd_init)

    projects_parser = subparsers.add_parser("projects", help="List Orch-registered projects.")
    projects_parser.set_defaults(func=_cmd_projects)

    plan_parser = subparsers.add_parser(
        "plan",
        help="Create a read-only task plan for an already-initialized project.",
    )
    plan_parser.add_argument(
        "goal_or_path",
        help="The task goal (quoted), or a project path when a second GOAL argument is also given.",
    )
    plan_parser.add_argument(
        "goal",
        nargs="?",
        default=None,
        help="The task goal (quoted), when the first argument was a project path instead.",
    )
    plan_parser.set_defaults(func=_cmd_plan)

    start_parser = subparsers.add_parser(
        "start",
        help="Execute a saved, execution-eligible task plan (narrow first-milestone executor).",
    )
    start_parser.add_argument(
        "path_or_plan_id",
        help="The saved plan ID to execute, or a project path when a second PLAN_ID argument is also given.",
    )
    start_parser.add_argument(
        "plan_id",
        nargs="?",
        default=None,
        help="The saved plan ID to execute, when the first argument was a project path instead.",
    )
    start_parser.set_defaults(func=_cmd_start)

    recover_parser = subparsers.add_parser(
        "recover",
        help="Conservatively recover project filesystem state after a hard-crashed 'orch start'.",
    )
    recover_parser.add_argument(
        "path_or_run_id",
        help="The run ID to recover, or a project path when a second RUN_ID argument is also given.",
    )
    recover_parser.add_argument(
        "run_id",
        nargs="?",
        default=None,
        help="The run ID to recover, when the first argument was a project path instead.",
    )
    recover_parser.set_defaults(func=_cmd_recover)

    approve_parser = subparsers.add_parser(
        "approve", help="Durably record human approval of a paused run's current step (never executes)."
    )
    approve_parser.add_argument(
        "path_or_run_id",
        help="The run ID to approve, or a project path when a second RUN_ID argument is also given.",
    )
    approve_parser.add_argument(
        "run_id", nargs="?", default=None, help="The run ID to approve, when the first argument was a project path instead."
    )
    approve_parser.add_argument("--note", default=None, help="Optional human-readable note recorded with the decision.")
    approve_parser.set_defaults(func=_cmd_approve)

    reject_parser = subparsers.add_parser(
        "reject", help="Durably record human rejection of a paused run's current step and roll back prior changes."
    )
    reject_parser.add_argument(
        "path_or_run_id",
        help="The run ID to reject, or a project path when a second RUN_ID argument is also given.",
    )
    reject_parser.add_argument(
        "run_id", nargs="?", default=None, help="The run ID to reject, when the first argument was a project path instead."
    )
    reject_parser.add_argument("--note", default=None, help="Optional human-readable note recorded with the decision.")
    reject_parser.set_defaults(func=_cmd_reject)

    resume_parser = subparsers.add_parser(
        "resume", help="Resume a paused run after its current step's approval was recorded as approved."
    )
    resume_parser.add_argument(
        "path_or_run_id",
        help="The run ID to resume, or a project path when a second RUN_ID argument is also given.",
    )
    resume_parser.add_argument(
        "run_id", nargs="?", default=None, help="The run ID to resume, when the first argument was a project path instead."
    )
    resume_parser.set_defaults(func=_cmd_resume)

    orchestrate_parser = subparsers.add_parser(
        "orchestrate",
        help="Run a bounded, automatic manager/worker/execution/manager-evaluation loop for a high-level goal.",
    )
    orchestrate_parser.add_argument(
        "goal_or_path",
        help="The high-level goal (quoted), or a project path when a second GOAL argument is also given.",
    )
    orchestrate_parser.add_argument(
        "goal",
        nargs="?",
        default=None,
        help="The high-level goal (quoted), when the first argument was a project path instead.",
    )
    orchestrate_parser.add_argument(
        "--max-iterations",
        type=int,
        default=DEFAULT_MAX_ITERATIONS,
        help=f"Maximum bounded iterations (default {DEFAULT_MAX_ITERATIONS}, hard-capped at {MAX_ITERATIONS_HARD_CAP}).",
    )
    orchestrate_parser.add_argument(
        "--confirm-auto-reload-off",
        action="store_true",
        default=False,
        help=(
            "Explicit, THIS-INVOCATION-ONLY human confirmation that automatic reload/auto-top-up is "
            "OFF on your OpenAI/ChatGPT account. Required to let a real Codex-CLI-backed manager call "
            "(and a real Codex worker-fallback call) proceed under the narrower NO_PAID_FALLBACK "
            "policy instead of the stricter default. Never inferred, never remembered between "
            "invocations -- you must pass this again every time you want it to apply."
        ),
    )
    orchestrate_parser.set_defaults(func=_cmd_orchestrate)

    orchestrate_resume_parser = subparsers.add_parser(
        "orchestrate-resume",
        help="Continue an existing orchestration session from exactly its last durable stage.",
    )
    orchestrate_resume_parser.add_argument(
        "path_or_orchestration_id",
        help="The orchestration session ID to resume, or a project path when a second SESSION_ID argument is also given.",
    )
    orchestrate_resume_parser.add_argument(
        "orchestration_id", nargs="?", default=None,
        help="The orchestration session ID to resume, when the first argument was a project path instead.",
    )
    orchestrate_resume_parser.add_argument(
        "--confirm-auto-reload-off",
        action="store_true",
        default=False,
        help="See 'orch orchestrate --confirm-auto-reload-off' -- must be re-supplied on every resume that needs it.",
    )
    orchestrate_resume_parser.set_defaults(func=_cmd_orchestrate_resume)

    orchestrate_answer_parser = subparsers.add_parser(
        "orchestrate-answer",
        help="Durably record human answer(s) to a paused orchestration session's question(s) (never resumes execution).",
    )
    orchestrate_answer_parser.add_argument(
        "path_or_orchestration_id",
        help="The orchestration session ID to answer, or a project path when a second SESSION_ID argument is also given.",
    )
    orchestrate_answer_parser.add_argument(
        "orchestration_id", nargs="?", default=None,
        help="The orchestration session ID to answer, when the first argument was a project path instead.",
    )
    orchestrate_answer_parser.add_argument(
        "--answer", action="append", default=[], dest="answer",
        help='One answer, in order, for each pending question -- repeat for multiple questions (e.g. --answer "OAuth2").',
    )
    orchestrate_answer_parser.set_defaults(func=_cmd_orchestrate_answer)

    roadmap_parser = subparsers.add_parser(
        "roadmap", help="Stage-driven roadmap orchestration: validate/start/resume/answer/status."
    )
    roadmap_subparsers = roadmap_parser.add_subparsers(dest="roadmap_command", required=True)

    roadmap_validate_parser = roadmap_subparsers.add_parser(
        "validate", help="Validate a project's .orch/roadmap.yaml without starting anything."
    )
    roadmap_validate_parser.add_argument("path", help="The project path.")
    roadmap_validate_parser.set_defaults(func=_cmd_roadmap_validate)

    roadmap_start_parser = roadmap_subparsers.add_parser(
        "start", help="Start a NEW roadmap run and drive it automatically, stage by stage."
    )
    roadmap_start_parser.add_argument("path", help="The project path.")
    roadmap_start_parser.add_argument(
        "--max-stage-iterations", type=int, default=DEFAULT_MAX_STAGE_ITERATIONS,
        help=f"Maximum bounded iterations per stage ATTEMPT (default {DEFAULT_MAX_STAGE_ITERATIONS}).",
    )
    roadmap_start_parser.add_argument(
        "--max-total-iterations", type=int, default=DEFAULT_MAX_TOTAL_ITERATIONS,
        help=f"Maximum bounded iterations across the WHOLE roadmap run (default {DEFAULT_MAX_TOTAL_ITERATIONS}).",
    )
    roadmap_start_parser.add_argument(
        "--confirm-auto-reload-off", action="store_true", default=False,
        help="See 'orch orchestrate --confirm-auto-reload-off' -- identical, THIS-INVOCATION-ONLY semantics.",
    )
    roadmap_start_parser.set_defaults(func=_cmd_roadmap_start)

    roadmap_resume_parser = roadmap_subparsers.add_parser(
        "resume", help="Continue an existing roadmap run from exactly its last durable stage/attempt."
    )
    roadmap_resume_parser.add_argument("path", help="The project path.")
    roadmap_resume_parser.add_argument("roadmap_run_id", help="The roadmap run ID to resume.")
    roadmap_resume_parser.add_argument(
        "--max-total-iterations", type=int, default=None, dest="max_total_iterations",
        help="Explicitly RAISE the roadmap's total iteration budget (never lowers it) -- required to resume "
        "past a TOTAL_ITERATION_LIMIT_REACHED pause.",
    )
    roadmap_resume_parser.add_argument(
        "--confirm-auto-reload-off", action="store_true", default=False,
        help="See 'orch orchestrate --confirm-auto-reload-off' -- must be re-supplied on every resume that needs it.",
    )
    roadmap_resume_parser.set_defaults(func=_cmd_roadmap_resume)

    roadmap_answer_parser = roadmap_subparsers.add_parser(
        "answer", help="Durably record human answer(s) to the current stage's question(s) (never resumes execution)."
    )
    roadmap_answer_parser.add_argument("path", help="The project path.")
    roadmap_answer_parser.add_argument("roadmap_run_id", help="The roadmap run ID to answer.")
    roadmap_answer_parser.add_argument(
        "--answer", action="append", default=[], dest="answer",
        help='One answer, in order, for each pending question -- repeat for multiple questions.',
    )
    roadmap_answer_parser.set_defaults(func=_cmd_roadmap_answer)

    roadmap_status_parser = roadmap_subparsers.add_parser(
        "status", help="Read-only stage-progress view of a roadmap run, including full attempt history."
    )
    roadmap_status_parser.add_argument("path", help="The project path.")
    roadmap_status_parser.add_argument("roadmap_run_id", help="The roadmap run ID to inspect.")
    roadmap_status_parser.add_argument(
        "--stage", default=None, help="Limit attempt history to a single stage id (default: every stage)."
    )
    roadmap_status_parser.set_defaults(func=_cmd_roadmap_status)

    ui_parser = subparsers.add_parser(
        "ui", help="Start the local Orch web UI (API + built frontend), bound to localhost by default."
    )
    ui_parser.add_argument(
        "--host", default=ui_server.DEFAULT_HOST,
        help=f"Bind address (default {ui_server.DEFAULT_HOST}). A non-loopback host is refused unless "
        "--unsafe-allow-remote is also passed.",
    )
    ui_parser.add_argument(
        "--port", type=int, default=ui_server.DEFAULT_PORT, help=f"Bind port (default {ui_server.DEFAULT_PORT})."
    )
    ui_parser.add_argument(
        "--no-browser", action="store_true", default=False, help="Do not automatically open a browser tab."
    )
    ui_parser.add_argument(
        "--unsafe-allow-remote", action="store_true", default=False,
        help="Explicitly allow binding --host to a non-loopback address. Exposes Orch on your network.",
    )
    ui_parser.set_defaults(func=_cmd_ui)

    stop_parser = subparsers.add_parser(
        "stop", help="Gracefully stop a running Orch UI backend (see 'orch ui')."
    )
    stop_parser.set_defaults(func=_cmd_stop)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Read-only diagnostic of provider CLI availability/authentication status (no model calls).",
    )
    doctor_parser.add_argument(
        "--json", action="store_true", default=False,
        help="Print machine-readable JSON instead of human-readable text.",
    )
    doctor_parser.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

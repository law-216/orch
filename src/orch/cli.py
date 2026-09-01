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
deploys, or performs a financial action -- there is no execution engine
yet (`orch start` is future work).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from orch import __version__
from orch.errors import OrchError, ProjectNotInitializedError
from orch.interactive_init import InteractiveInitOutcome, InteractiveInitResult, run_interactive_initialization
from orch.pending_analysis import save_pending_analysis
from orch.plan_permissions import render_plan_preview
from orch.project_analysis import ProjectAnalysis
from orch.project_finalize import FinalizationResult
from orch.project_init import (
    ProjectInitSession,
    build_provider_chain,
    prepare_project_initialization,
    run_project_analysis_with_fallback,
)
from orch.project_planning import PlanningSession, finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_registry import ProjectRegistry
from orch.providers.base import ProviderStatus
from orch.providers.router import ProviderAttempt, RoutedAnalysisResult, RoutedPlanResult
from orch.self_repository import is_orch_source_repository
from orch.state import PlanStateWriteError, save_plan

EXIT_SUCCESS = 0
EXIT_GENERAL_ERROR = 1
EXIT_CANCELLED = 2
EXIT_PARTIAL_REGISTRATION_FAILURE = 3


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

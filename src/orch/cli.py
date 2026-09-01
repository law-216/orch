"""Command-line interface for Orch.

`orch init` performs local, read-only validation/snapshot preparation and
then attempts read-only AI project analysis (Claude Code today; see
`orch.project_init` and `orch.providers`). It still does not write
`.orch/`, does not register the project, and does not execute any command
the analysis proposes. `orch projects` lists the global project registry.

`orch init` exits 0 only when Claude analysis succeeds. Any other analysis
outcome (unavailable, auth required, usage-limited, invalid response,
failed) still prints a clean, human-readable message -- never a raw
traceback -- but returns a non-zero exit code, since no usable analysis was
produced.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from orch import __version__
from orch.errors import OrchError
from orch.project_analysis import ProjectAnalysis
from orch.project_init import ProjectInitSession, prepare_project_initialization, run_project_analysis
from orch.project_registry import ProjectRegistry
from orch.providers.base import AnalysisResponse, ProviderStatus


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


_ANALYSIS_STATUS_HEADLINES = {
    ProviderStatus.UNAVAILABLE: "Claude Code project analysis is unavailable",
    ProviderStatus.AUTH_REQUIRED: "Claude Code requires authentication",
    ProviderStatus.USAGE_LIMITED: "Claude Code is currently usage-limited",
    ProviderStatus.INVALID_RESPONSE: "Claude Code returned an invalid analysis response",
    ProviderStatus.FAILED: "Claude Code project analysis failed",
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


def _render_analysis_result(response: AnalysisResponse) -> str:
    if response.status == ProviderStatus.SUCCESS and response.analysis is not None:
        return "\n".join(_render_successful_analysis(response.analysis))

    headline = _ANALYSIS_STATUS_HEADLINES.get(
        response.status, "Claude Code project analysis did not complete"
    )
    lines = [f"{headline}."]
    if response.message:
        lines.append(f"  {response.message}")
    lines.append("")
    lines.append("AI project analysis was not completed.")
    return "\n".join(lines)


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path) if args.path else Path.cwd()
    try:
        session = prepare_project_initialization(target)
    except OrchError as exc:
        print(f"Orch could not prepare initialization: {exc}", file=sys.stderr)
        return 1

    print(_render_local_summary(session))
    print()
    print("Analyzing project with Claude...")
    print()

    response = run_project_analysis(session)
    print(_render_analysis_result(response))

    print()
    print("No files were modified.")
    print("Project has NOT been initialized yet.")
    return 0 if response.status == ProviderStatus.SUCCESS else 1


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

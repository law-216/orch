"""Command-line interface for Orch.

At this development stage the CLI only supports local, read-only project
preparation (`orch init`) and listing the global project registry
(`orch projects`). It does not yet call any AI provider, write `.orch/`, or
register projects.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from orch import __version__
from orch.errors import OrchError
from orch.project_init import ProjectInitSession, prepare_project_initialization
from orch.project_registry import ProjectRegistry


def _yes_no(value: bool) -> str:
    return "Yes" if value else "No"


def _render_init_preview(session: ProjectInitSession) -> str:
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

    lines.extend(
        [
            "",
            "Read-only inspection complete.",
            "AI project analysis is not enabled in this development phase.",
            "No files were modified.",
        ]
    )
    return "\n".join(lines)


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path) if args.path else Path.cwd()
    try:
        session = prepare_project_initialization(target)
    except OrchError as exc:
        print(f"Orch could not prepare initialization: {exc}", file=sys.stderr)
        return 1

    print(_render_init_preview(session))
    return 0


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
        help="Validate a project and build a read-only initialization preview.",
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

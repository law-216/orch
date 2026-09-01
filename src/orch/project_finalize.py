"""Safe, staged `.orch/` directory creation and global registration.

This module implements the ONLY code path that writes to a target project
during `orch init`: it is called exactly once, only after a human has
approved a `ProjectProfile` in the final review screen (see
`orch.interactive_init`). Nothing before this point ever creates `.orch/`
or registers the project.

Write safety: all file content is rendered in memory first, then written to
a disposable staging directory inside the target project, then moved into
place as `.orch/` in a single filesystem rename. If anything fails before
that final rename, the staging directory is removed and `.orch/` is never
created -- there is no half-written profile left behind. Registration in
Orch's global `ProjectRegistry` only happens after `.orch/` exists on disk;
if registration itself then fails, `.orch/` is deliberately left in place
(it is valid) and the failure is reported as a distinct, partial-completion
outcome rather than silently discarded or auto-rolled-back.
"""

from __future__ import annotations

import os
import shutil
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import yaml

from orch.errors import OrchError, ProjectAlreadyInitializedError, ProjectProfileWriteError
from orch.project_profile import ProjectProfile, render_context_md, render_rules_md
from orch.project_registry import ProjectRegistry, RegisteredProject

ORCH_DIRNAME = ".orch"
PROJECT_YAML_FILENAME = "project.yaml"
CONTEXT_MD_FILENAME = "context.md"
RULES_MD_FILENAME = "rules.md"
GITIGNORE_FILENAME = ".gitignore"

# Reusable/commit-friendly files live directly under `.orch/`; runtime state
# is confined to these two subdirectories and kept out of version control
# via `.orch/.gitignore` -- never by touching the target project's own root
# `.gitignore`.
ORCH_GITIGNORE_CONTENT = "state/\nlogs/\n"


class FinalizationStatus(str, Enum):
    """The outcome of `finalize_project_initialization`."""

    COMPLETE = "complete"
    REGISTRATION_FAILED = "registration_failed"


@dataclass(frozen=True)
class FinalizationResult:
    """Result of finalizing an approved `ProjectProfile`.

    `orch_dir` is always set: by the time this is returned, `.orch/` exists
    on disk regardless of `status`. `registered_project` is only set when
    `status` is `COMPLETE`.
    """

    status: FinalizationStatus
    orch_dir: Path
    registered_project: RegisteredProject | None
    error_message: str = ""


def render_project_yaml(profile: ProjectProfile) -> str:
    """Render `project.yaml`'s text content for `profile`.

    Deterministic field order (dict insertion order, matching
    `ProjectProfile.to_dict`'s definition order) so generated output is
    stable across runs with the same input.
    """
    return yaml.safe_dump(
        profile.to_dict(), sort_keys=False, default_flow_style=False, allow_unicode=True
    )


def _validate_generated_content(project_yaml_text: str) -> None:
    """Sanity-check generated content before it is ever written to disk."""
    loaded = yaml.safe_load(project_yaml_text)
    if not isinstance(loaded, dict):
        raise ProjectProfileWriteError(
            "Generated project.yaml did not round-trip to a YAML mapping; refusing to write it."
        )


def _write_orch_directory(project_root: Path, profile: ProjectProfile) -> Path:
    """Stage and atomically create `<project_root>/.orch/`.

    Raises `ProjectAlreadyInitializedError` if `.orch/` already exists (a
    race since local preparation ran), or `ProjectProfileWriteError` for any
    other failure. In both cases, no `.orch/` directory and no leftover
    staging directory remain.
    """
    orch_dir = project_root / ORCH_DIRNAME
    if orch_dir.exists():
        raise ProjectAlreadyInitializedError(
            f"'{project_root}' already has an .orch/ directory. Refusing to overwrite it."
        )

    project_yaml_text = render_project_yaml(profile)
    _validate_generated_content(project_yaml_text)
    context_md_text = render_context_md(profile)
    rules_md_text = render_rules_md(profile)

    staging_dir = project_root / f".orch.init.tmp-{uuid.uuid4().hex}"
    try:
        staging_dir.mkdir()
        (staging_dir / PROJECT_YAML_FILENAME).write_text(project_yaml_text, encoding="utf-8")
        (staging_dir / CONTEXT_MD_FILENAME).write_text(context_md_text, encoding="utf-8")
        (staging_dir / RULES_MD_FILENAME).write_text(rules_md_text, encoding="utf-8")
        (staging_dir / GITIGNORE_FILENAME).write_text(ORCH_GITIGNORE_CONTENT, encoding="utf-8")
        (staging_dir / "state").mkdir()
        (staging_dir / "logs").mkdir()

        if orch_dir.exists():
            raise ProjectAlreadyInitializedError(
                f"'{project_root}' already has an .orch/ directory. Refusing to overwrite it."
            )
        _commit_staging_dir(staging_dir, orch_dir)
    except ProjectAlreadyInitializedError:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise ProjectProfileWriteError(
            f"Could not create the Orch project profile at '{orch_dir}': {exc}"
        ) from exc
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return orch_dir


def _commit_staging_dir(staging_dir: Path, orch_dir: Path) -> None:
    """Move a fully-populated staging directory into place as `.orch/`.

    Isolated into its own function so tests can monkeypatch this single
    call site to simulate a failure at the last possible moment (after all
    content was staged) without needing real filesystem faults.
    """
    os.rename(staging_dir, orch_dir)


def finalize_project_initialization(
    project_root: Path | str,
    profile: ProjectProfile,
    *,
    registry: ProjectRegistry | None = None,
) -> FinalizationResult:
    """Create `.orch/` from `profile` and register the project.

    This is the only function in Orch that performs both writes. It must
    only ever be called after a human has approved the final review screen.
    `.orch/` creation failures propagate as `ProjectAlreadyInitializedError`
    or `ProjectProfileWriteError` (both `OrchError`) -- in that case nothing
    was written and nothing was registered. Once `.orch/` exists, a
    registration failure is instead reported via
    `FinalizationStatus.REGISTRATION_FAILED`: `.orch/` is left in place
    (it is a valid profile) rather than destroyed, so the user can repair
    registry linkage later without redoing initialization.
    """
    root = Path(project_root).resolve()
    orch_dir = _write_orch_directory(root, profile)

    resolved_registry = registry if registry is not None else ProjectRegistry()
    try:
        registered = resolved_registry.add_project(
            root,
            name=profile.project_name,
            init_status="initialized",
            init_version=str(profile.schema_version),
        )
    except (OrchError, OSError) as exc:
        return FinalizationResult(
            status=FinalizationStatus.REGISTRATION_FAILED,
            orch_dir=orch_dir,
            registered_project=None,
            error_message=str(exc),
        )

    return FinalizationResult(
        status=FinalizationStatus.COMPLETE,
        orch_dir=orch_dir,
        registered_project=registered,
    )

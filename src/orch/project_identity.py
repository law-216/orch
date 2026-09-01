"""Generic project identity resolution.

Given an arbitrary path, this module figures out what Orch needs to know
before it can act on it: the canonical root, a sensible default name, and
basic filesystem facts. It has no opinion about what kind of project this
is (no Git requirement, no language/framework detection) -- that is left to
the project snapshot layer and, eventually, AI analysis.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

ORCH_CONFIG_DIRNAME = ".orch"


@dataclass(frozen=True)
class ProjectIdentity:
    """Generic, filesystem-derived identity for a candidate Orch project."""

    root: Path
    default_name: str
    exists: bool
    is_directory: bool
    has_orch_dir: bool


def resolve_project_identity(path: Path | str) -> ProjectIdentity:
    """Resolve generic identity facts for `path`. Read-only; never modifies anything."""
    root = Path(path).resolve()
    exists = root.exists()
    is_directory = root.is_dir() if exists else False
    has_orch_dir = (root / ORCH_CONFIG_DIRNAME).exists() if is_directory else False

    return ProjectIdentity(
        root=root,
        default_name=root.name,
        exists=exists,
        is_directory=is_directory,
        has_orch_dir=has_orch_dir,
    )

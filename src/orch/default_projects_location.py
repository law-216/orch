"""Resolution of the default location Orch suggests for a brand-new project.

This is deliberately separate from `orch.user_dirs.get_orch_home`: that
function resolves where ORCH ITSELF keeps its application data (the
registry, local state, logs); this module resolves where a user's PROJECT
CODE most likely lives, purely as a starting suggestion for the "New Empty
Project" GUI flow (see `orch.project_directory_service`). Nothing here
creates a directory or is treated as authoritative -- it only prefills a
form field the human can change before anything is written to disk.

No username is ever hard-coded; `Path.home()` does that work for us, so
this resolves the same way for any user on any platform.
"""

from __future__ import annotations

from pathlib import Path

DEFAULT_PROJECTS_DIRNAME = "Projects"


def resolve_default_projects_root() -> Path:
    """Return `~/Projects` if it already exists, else the user's home directory.

    Never creates anything. This is a suggestion only -- the human can pick
    a different parent location in the GUI before any project directory is
    created (see `orch.project_directory_service.create_project_directory`).
    """
    home = Path.home()
    candidate = home / DEFAULT_PROJECTS_DIRNAME
    if candidate.is_dir():
        return candidate
    return home

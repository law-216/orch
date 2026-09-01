"""Self-repository safety check: is a target project Orch's own source repo?

Orch may inspect itself read-only for testing (e.g. `orch init .` run from
inside Orch's own checkout), but autonomous self-modification is blocked by
default. Future autonomous execution commands (e.g. `orch start` -- not
implemented yet) must consult `is_orch_source_repository` before acting on a
target project and refuse by default when it returns True.

Detecting "is this target Orch's own source" is done without ever
hard-coding a username, a `C:\\Users\\...` path, or any other
developer-machine-specific value. Instead, this module locates the on-disk
source of the *currently running* `orch` package (via `orch.__file__`) and
looks for a `pyproject.toml` confirming that location is genuinely an Orch
source checkout, not merely a same-named coincidence. If that cannot be
confidently established -- for example, Orch is running from an installed
package copy with no nearby `pyproject.toml` -- this deliberately reports
"not the source repository" rather than guessing: this check is intended to
fail open toward false negatives (not blocking) rather than false positives
(incorrectly blocking an unrelated project), since a confident detection is
what future execution code relies on to refuse self-modification safely.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import orch

_PYPROJECT_FILENAME = "pyproject.toml"
_EXPECTED_PROJECT_NAME = "orch"
_MAX_PARENT_SEARCH_DEPTH = 8


def _running_package_file() -> Path:
    return Path(orch.__file__).resolve()


def _declares_expected_project(pyproject_path: Path) -> bool:
    try:
        with pyproject_path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    project_table = data.get("project", {})
    return isinstance(project_table, dict) and project_table.get("name") == _EXPECTED_PROJECT_NAME


def find_orch_source_root() -> Path | None:
    """Return the resolved root of the running Orch source checkout, if confidently known.

    Walks upward from the currently running `orch` package's own file
    looking for a `pyproject.toml` that declares a project named "orch" AND
    whose `src/orch/__init__.py` is literally the same file this code is
    running from. That second check is what keeps an unrelated project that
    happens to also be named "orch" from being mistaken for Orch itself.

    Returns `None` when this cannot be confidently determined (e.g. Orch is
    running from an installed/packaged copy with no `pyproject.toml`
    nearby), rather than guessing.
    """
    actual_init = _running_package_file()
    candidate = actual_init.parent
    for _ in range(_MAX_PARENT_SEARCH_DEPTH):
        pyproject_path = candidate / _PYPROJECT_FILENAME
        if pyproject_path.is_file():
            if not _declares_expected_project(pyproject_path):
                return None
            expected_init = candidate / "src" / _EXPECTED_PROJECT_NAME / "__init__.py"
            if expected_init.resolve() != actual_init:
                return None
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return None


def is_orch_source_repository(project_root: Path | str) -> bool:
    """Return True if `project_root` is (or contains/is inside) Orch's own source repo.

    This never inspects usernames or absolute developer-machine paths; it
    only compares the resolved candidate path against the confidently
    detected root of the currently running Orch installation (see
    `find_orch_source_root`). If that root cannot be confidently
    determined, this returns False rather than risk incorrectly blocking an
    unrelated project.

    This check does not restrict read-only inspection of Orch's own
    repository -- `orch init` remains read-only regardless of its target.
    It exists for future autonomous *execution* commands (not implemented
    in this milestone) to consult before modifying a target project.
    """
    source_root = find_orch_source_root()
    if source_root is None:
        return False

    resolved = Path(project_root).resolve()
    return (
        resolved == source_root
        or resolved.is_relative_to(source_root)
        or source_root.is_relative_to(resolved)
    )

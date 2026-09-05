"""Safe creation of a brand-new, empty project directory for the "New Empty
Project" GUI flow.

This module is UI-agnostic: it never touches `.orch/`, the project
registry, or any AI provider -- it only creates (or reuses, if already
empty) a plain directory on disk, at a location the caller has requested
and this module has independently validated. Initialization itself (see
`orch.project_init_session_service`) always runs as a separate, later
step against whatever path this module returns.

Path safety is deliberately conservative and fails closed: a parent
location must already exist and be a directory; the requested name is
validated BEFORE it is ever joined onto that parent (rejecting path
separators, `..`, control characters, and Windows-reserved device names);
and the final resolved path is checked both for escaping the parent
(symlink- and separator-safe) and for landing inside a small denylist of
well-known system directories. Nothing here ever runs a shell command or
deletes/overwrites existing content.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from orch.errors import InvalidProjectLocationError, ProjectDirectoryConflictError

MAX_PROJECT_NAME_LENGTH = 100
README_FILENAME = "README.md"

_RESERVED_WINDOWS_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_WINDOWS_DRIVE_ROOT_RE = re.compile(r"^[a-zA-Z]:\\?$")

# System directories a "New Empty Project" parent location must never be
# (or be inside of). Kept small and platform-appropriate -- this is not an
# attempt to enumerate every sensitive path on the machine, only the
# obvious, high-blast-radius ones. The user's home directory itself is
# deliberately NOT denylisted: `orch.default_projects_location` can suggest
# it directly when `~/Projects` does not exist.
_WINDOWS_DENYLIST_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("SystemRoot", r"C:\Windows"),
    ("ProgramFiles", r"C:\Program Files"),
    ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ("ProgramData", r"C:\ProgramData"),
)
_POSIX_DENYLIST_PATHS: tuple[str, ...] = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/private",
    "/var",
    "/proc",
    "/dev",
)


class DirectoryCreationOutcome(str, Enum):
    """The outcome of `create_project_directory`."""

    CREATED = "created"
    ALREADY_EXISTS_EMPTY = "already_exists_empty"


@dataclass(frozen=True)
class DirectoryCreationResult:
    """Result of successfully creating (or reusing) a new project directory."""

    outcome: DirectoryCreationOutcome
    path: Path
    readme_written: bool


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _system_denylist_roots() -> tuple[Path, ...]:
    if sys.platform == "win32":
        return tuple(Path(os.environ.get(var, fallback)) for var, fallback in _WINDOWS_DENYLIST_ENV_VARS)
    return tuple(Path(p) for p in _POSIX_DENYLIST_PATHS)


def _is_dangerous_location(resolved: Path) -> bool:
    """Is `resolved` a bare drive root / filesystem root, or inside a denylisted system directory?"""
    if sys.platform == "win32":
        if _WINDOWS_DRIVE_ROOT_RE.match(str(resolved)):
            return True
    elif resolved == Path("/"):
        return True

    for root in _system_denylist_roots():
        try:
            resolved_root = root.resolve()
        except OSError:
            continue
        if resolved == resolved_root or _is_within(resolved, resolved_root):
            return True
    return False


def _validate_project_name(name: str) -> str:
    if not name or not name.strip():
        raise InvalidProjectLocationError("Project name must not be empty.")
    if len(name) > MAX_PROJECT_NAME_LENGTH:
        raise InvalidProjectLocationError(
            f"Project name must be at most {MAX_PROJECT_NAME_LENGTH} characters."
        )
    if any(ord(ch) < 32 for ch in name):
        raise InvalidProjectLocationError("Project name must not contain control characters.")
    if "/" in name or "\\" in name:
        raise InvalidProjectLocationError("Project name must not contain path separators.")
    if name in (".", ".."):
        raise InvalidProjectLocationError(f"Project name {name!r} is not allowed.")
    if name != name.rstrip(" ."):
        raise InvalidProjectLocationError("Project name must not end with a space or a period.")
    bare_name = name.split(".", 1)[0].upper()
    if bare_name in _RESERVED_WINDOWS_NAMES:
        raise InvalidProjectLocationError(f"{name!r} is a reserved system device name.")
    return name


def validate_new_project_location(parent: Path | str, name: str) -> Path:
    """Validate a requested "New Empty Project" parent + name, without touching disk.

    Returns the final, resolved project directory path. Raises
    `InvalidProjectLocationError` for any unsafe or invalid request: a
    missing/non-directory parent, an unsafe name, a resulting path that
    escapes the parent, or a resulting path inside a denylisted system
    location. Never creates or checks for existence of the final path
    itself -- see `create_project_directory` for that.
    """
    parent_path = Path(parent)
    if not parent_path.exists():
        raise InvalidProjectLocationError(f"Parent location does not exist: {parent_path}")
    if not parent_path.is_dir():
        raise InvalidProjectLocationError(f"Parent location is not a directory: {parent_path}")

    resolved_parent = parent_path.resolve()
    if _is_dangerous_location(resolved_parent):
        raise InvalidProjectLocationError(f"Parent location is not allowed: {resolved_parent}")

    safe_name = _validate_project_name(name)
    candidate = (resolved_parent / safe_name).resolve()

    if candidate.parent != resolved_parent:
        raise InvalidProjectLocationError("Project name must not escape the parent location.")
    if _is_dangerous_location(candidate):
        raise InvalidProjectLocationError(f"Resulting project path is not allowed: {candidate}")

    return candidate


def create_project_directory(
    parent: Path | str, name: str, *, description: str | None = None
) -> DirectoryCreationResult:
    """Create a new, empty project directory, or safely reuse an existing empty one.

    Validates via `validate_new_project_location` first (no disk access on
    failure). Creates ONLY the leaf directory -- never a scaffold, never a
    framework template. Writes `README.md` if and only if `description` is
    non-blank (see milestone philosophy: no hidden assumptions about
    starter content). Raises `ProjectDirectoryConflictError` if the target
    path already exists and is either not a directory or a non-empty
    directory -- this function never overwrites or deletes existing
    content.
    """
    path = validate_new_project_location(parent, name)

    if path.exists():
        if not path.is_dir():
            raise ProjectDirectoryConflictError(f"'{path}' already exists and is not a directory.")
        if any(path.iterdir()):
            raise ProjectDirectoryConflictError(f"'{path}' already exists and is not empty.")
        outcome = DirectoryCreationOutcome.ALREADY_EXISTS_EMPTY
    else:
        path.mkdir()
        outcome = DirectoryCreationOutcome.CREATED

    readme_written = False
    stripped_description = (description or "").strip()
    if stripped_description:
        (path / README_FILENAME).write_text(stripped_description + "\n", encoding="utf-8")
        readme_written = True

    return DirectoryCreationResult(outcome=outcome, path=path, readme_written=readme_written)

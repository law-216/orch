"""Safe, backend-assisted directory browsing for the project-creation GUI.

A normal browser cannot safely expose a native filesystem picker to a local
web dashboard without special desktop integration -- and Orch does not hack
around that. Instead, this module exposes a small, FIXED set of approved
local roots ("locations": Home, Projects, Desktop) and lets the GUI browse
CHILD DIRECTORIES ONLY beneath them. It never returns file names, file
content, sizes, or timestamps, and it never accepts or returns an arbitrary
absolute path -- only an opaque `location_id` plus a `/`-joined relative
path underneath that location's root.

Every relative-path segment is validated BEFORE being joined onto the
location root (rejecting `..`, absolute-looking segments, and empty
segments), and the final resolved path is re-checked for containment AFTER
joining -- this fails closed rather than trusting `Path` to collapse `..`
safely or trusting a symlink not to point outside the root.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from orch.errors import BrowseLocationNotFoundError, BrowseOutOfBoundsError

HOME_LOCATION_ID = "home"
PROJECTS_LOCATION_ID = "projects"
DESKTOP_LOCATION_ID = "desktop"

# Noise a project-location picker has no reason to descend into. Not an
# attempt to hide these directories for any security reason -- browsing
# into them is harmless, just never useful when picking a project's parent
# folder.
_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {"node_modules", "__pycache__", ".git", ".venv", "venv", ".mypy_cache", ".pytest_cache"}
)


@dataclass(frozen=True)
class BrowseLocation:
    """One of the small, fixed set of approved local roots."""

    location_id: str
    display_name: str
    root: Path


@dataclass(frozen=True)
class BrowseEntry:
    """A single child directory, safe to render in a picker."""

    name: str
    relative_path: str


@dataclass(frozen=True)
class BrowseResult:
    """The child directories directly under `location_id`/`relative_path`."""

    location_id: str
    relative_path: str
    entries: tuple[BrowseEntry, ...]


def list_browse_locations() -> tuple[BrowseLocation, ...]:
    """Return the fixed set of locations the GUI is allowed to browse.

    Home is always present. Projects/Desktop are included only if they
    already exist -- this never creates a directory, and it never exposes
    a raw drive root or the filesystem's actual root.
    """
    home = Path.home()
    locations = [BrowseLocation(location_id=HOME_LOCATION_ID, display_name="Home", root=home)]

    projects_dir = home / "Projects"
    if projects_dir.is_dir():
        locations.append(
            BrowseLocation(location_id=PROJECTS_LOCATION_ID, display_name="Projects", root=projects_dir)
        )

    desktop_dir = home / "Desktop"
    if desktop_dir.is_dir():
        locations.append(
            BrowseLocation(location_id=DESKTOP_LOCATION_ID, display_name="Desktop", root=desktop_dir)
        )

    return tuple(locations)


def _location_by_id(location_id: str) -> BrowseLocation:
    for location in list_browse_locations():
        if location.location_id == location_id:
            return location
    raise BrowseLocationNotFoundError(f"Unknown browse location: {location_id!r}")


def _split_relative_path(relative_path: str) -> list[str]:
    normalized = relative_path.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise BrowseOutOfBoundsError(f"relative_path must be relative, got: {relative_path!r}")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise BrowseOutOfBoundsError(f"relative_path must not escape the location root: {relative_path!r}")
    return parts


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_location_path(location_id: str, relative_path: str = "") -> Path:
    """Resolve `location_id`/`relative_path` to an absolute, already-existing directory path.

    The SAME safe resolution `browse` uses (validated segments, re-checked
    containment after joining, fails closed for a symlink escape). This is
    what lets a request identify a real filesystem path (an existing
    project folder, or a "New Empty Project" parent directory) WITHOUT the
    frontend ever holding or supplying an absolute path itself -- see
    `orch.api.routes.project_creation`. Raises `BrowseLocationNotFoundError`
    for an unknown `location_id`, or `BrowseOutOfBoundsError` for an unsafe
    `relative_path` or a target that is not an existing directory.
    """
    location = _location_by_id(location_id)
    resolved_root = location.root.resolve()
    parts = _split_relative_path(relative_path)

    target = resolved_root.joinpath(*parts).resolve()
    if not _is_within(target, resolved_root):
        raise BrowseOutOfBoundsError(f"relative_path resolves outside its location root: {relative_path!r}")
    if not target.is_dir():
        raise BrowseOutOfBoundsError(f"Not a directory: {relative_path!r}")
    return target


def browse(location_id: str, relative_path: str = "") -> BrowseResult:
    """List the child directories of `location_id`/`relative_path`.

    Raises `BrowseLocationNotFoundError` for an unknown `location_id`, or
    `BrowseOutOfBoundsError` for an unsafe `relative_path` (escaping
    segments, or a resolved target outside the location's root -- fails
    closed even if a symlink is involved). Returns directories only, never
    files, and never hidden (dot-prefixed) or noise directories (see
    `_EXCLUDED_DIR_NAMES`).
    """
    target = resolve_location_path(location_id, relative_path)
    parts = _split_relative_path(relative_path)

    entries: list[BrowseEntry] = []
    try:
        children = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        raise BrowseOutOfBoundsError(f"Could not list directory: {exc}") from exc

    for child in children:
        if not child.is_dir():
            continue
        if child.name.startswith(".") or child.name in _EXCLUDED_DIR_NAMES:
            continue
        entries.append(BrowseEntry(name=child.name, relative_path="/".join((*parts, child.name))))

    return BrowseResult(location_id=location_id, relative_path="/".join(parts), entries=tuple(entries))

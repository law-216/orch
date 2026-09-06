"""UI-agnostic discovery of the safe, logical filesystem roots the "New
Project" GUI is allowed to offer, plus which one it should suggest first.

This is the single source of truth for that decision -- `orch.filesystem_
browse_service` (safe directory browsing/containment) and `orch.api.routes.
project_creation` (the HTTP surface) both consume `list_locations()` rather
than each re-deriving Home/Projects/Desktop/Documents themselves. Nothing
here ever creates a directory: a location is offered only if it already
exists, and `~/Projects` is never auto-created merely because it is absent
-- see `select_default`.

No username or other machine-specific path is ever hard-coded; `Path.home()`
does that work for us, so this resolves the same way for any user on any
platform. The `display_path` this module produces (e.g. `"~/Projects"`) is a
cosmetic label only -- it is not a real filesystem path and is safe to send
to the frontend, which otherwise only ever sees opaque `location_id`s (see
`orch.filesystem_browse_service`'s module docstring for the opaque-ID
security model this preserves).

Future-compatible custom trusted locations (a planned Settings "+ Add
Location" feature): `ProjectLocation.kind` already distinguishes `"builtin"`
from `"custom"`, and `list_locations` accepts an injectable
`custom_locations` sequence so a later persistence layer can plug in without
changing this module's public shape. No custom-location storage exists yet
-- this is deliberately just the seam, not the feature.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from orch.config import load_config

HOME_LOCATION_ID = "home"
PROJECTS_LOCATION_ID = "projects"
DESKTOP_LOCATION_ID = "desktop"
DOCUMENTS_LOCATION_ID = "documents"

LocationKind = Literal["builtin", "custom"]


@dataclass(frozen=True)
class ProjectLocation:
    """One safe, logical root the "New Project" GUI may offer.

    `id` is an opaque identifier (never a path). `display_path` is a
    cosmetic, `~`-relative label for the UI -- never the real resolved
    absolute path, which is never sent to the client.
    """

    id: str
    label: str
    root: Path
    display_path: str
    exists: bool
    writable: bool
    is_default: bool
    kind: LocationKind = "builtin"


def _is_writable(path: Path) -> bool:
    return os.access(path, os.W_OK)


def _builtin_candidates(home: Path) -> list[tuple[str, str, Path, str]]:
    """`(id, label, root, display_path)` for every builtin location, present or not."""
    return [
        (HOME_LOCATION_ID, "Home", home, "~"),
        (PROJECTS_LOCATION_ID, "Projects", home / "Projects", "~/Projects"),
        (DESKTOP_LOCATION_ID, "Desktop", home / "Desktop", "~/Desktop"),
        (DOCUMENTS_LOCATION_ID, "Documents", home / "Documents", "~/Documents"),
    ]


def _select_default_id(
    locations: tuple[ProjectLocation, ...], *, configured_location_id: str | None
) -> str:
    """The `id` of the location `select_default` should mark `is_default`.

    Order: the configured Orch default (if it names a location that is both
    present and writable) -> `~/Projects` (if present and writable) -> Home
    (always the final fallback -- Home is always offered, see
    `list_locations`).
    """
    by_id = {loc.id: loc for loc in locations}

    if configured_location_id is not None:
        configured = by_id.get(configured_location_id)
        if configured is not None and configured.exists and configured.writable:
            return configured.id

    projects = by_id.get(PROJECTS_LOCATION_ID)
    if projects is not None and projects.exists and projects.writable:
        return PROJECTS_LOCATION_ID

    return HOME_LOCATION_ID


def list_locations(*, custom_locations: tuple[ProjectLocation, ...] = ()) -> tuple[ProjectLocation, ...]:
    """Return the safe, logical roots the GUI may offer.

    Home is always present. Projects/Desktop/Documents are included only if
    they already exist -- this never creates a directory, and it never
    exposes a raw drive root or the filesystem's actual root. Exactly one
    returned location has `is_default=True`, chosen per `_select_default_id`
    (never Desktop/Documents, even if they exist).

    `custom_locations` is the seam a future Settings-driven "+ Add Location"
    feature will use; today it is always empty.
    """
    home = Path.home()

    provisional: list[ProjectLocation] = []
    for location_id, label, root, display_path in _builtin_candidates(home):
        exists = root.is_dir()
        writable = exists and _is_writable(root)
        provisional.append(
            ProjectLocation(
                id=location_id,
                label=label,
                root=root,
                display_path=display_path,
                exists=exists,
                writable=writable,
                is_default=False,
                kind="builtin",
            )
        )

    # Home is unconditional; Projects/Desktop/Documents only if they exist.
    available = tuple(
        loc for loc in provisional if loc.id == HOME_LOCATION_ID or loc.exists
    ) + tuple(custom_locations)

    config = load_config()
    default_id = _select_default_id(available, configured_location_id=config.project_creation.default_location_id)

    return tuple(
        loc if loc.id != default_id else _with_default(loc) for loc in available
    )


def _with_default(location: ProjectLocation) -> ProjectLocation:
    return ProjectLocation(
        id=location.id,
        label=location.label,
        root=location.root,
        display_path=location.display_path,
        exists=location.exists,
        writable=location.writable,
        is_default=True,
        kind=location.kind,
    )

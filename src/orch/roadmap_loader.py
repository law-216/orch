"""Loads a project's `.orch/roadmap.yaml` from disk.

Mirrors `orch.project_loader.load_initialized_project`'s structure exactly
(read-only, never writes, never runs anything on the human's behalf in
response to a missing file). `.orch/roadmap.yaml` is HUMAN/PROJECT
configuration -- Orch never generates or modifies it (see this milestone's
"MIGRATION" requirement); `orch.project_finalize`/`orch init` are
deliberately untouched by this module.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from orch.errors import InvalidRoadmapDefinitionError, RoadmapNotFoundError
from orch.project_finalize import ORCH_DIRNAME
from orch.roadmap_model import RoadmapDefinition, parse_roadmap_definition

ROADMAP_YAML_FILENAME = "roadmap.yaml"


def roadmap_yaml_path(project_root: Path | str) -> Path:
    """Return `<project_root>/.orch/roadmap.yaml` -- never creates it."""
    return Path(project_root).resolve() / ORCH_DIRNAME / ROADMAP_YAML_FILENAME


def load_roadmap_definition(project_root: Path | str) -> RoadmapDefinition:
    """Load and strictly validate `<project_root>/.orch/roadmap.yaml`.

    Raises `RoadmapNotFoundError` if the file does not exist -- callers
    must tell the human to author one, never generate it automatically.
    Raises `InvalidRoadmapDefinitionError` for an unreadable file, invalid
    YAML, a non-mapping document, or any schema violation (see
    `orch.roadmap_model.parse_roadmap_definition`).
    """
    path = roadmap_yaml_path(project_root)
    if not path.is_file():
        raise RoadmapNotFoundError(
            f"'{path}' does not exist. Author a roadmap.yaml for this project before running "
            "'orch roadmap' commands -- Orch never generates one automatically."
        )

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InvalidRoadmapDefinitionError(f"Could not read '{path}': {exc}") from exc

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise InvalidRoadmapDefinitionError(f"'{path}' is not valid YAML: {exc}") from exc

    return parse_roadmap_definition(data)

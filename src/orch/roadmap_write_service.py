"""Trusted, human-authored `.orch/roadmap.yaml` write path for the GUI roadmap builder.

`.orch/roadmap.yaml` remains HUMAN/PROJECT configuration -- the
manager/worker never write it (see `orch.roadmap_loader`'s module
docstring). What changes with the GUI is WHO physically writes the bytes:
previously a human edited the file directly with a text editor; now a
human authors it through the dashboard's roadmap builder and clicks Save.
This module is the one trusted place that performs that write on the
human's behalf, and only after:

  1. Full schema validation, reusing `orch.roadmap_model.validate_roadmap_definition`
     -- the exact same rules `orch roadmap validate`/`start` already enforce.
  2. Confirming no `roadmap.yaml` already exists -- Orch never silently
     overwrites a human's existing roadmap.
  3. Confirming no roadmap run has ever been started for this project yet
     (mirrors `orch.roadmap_orchestrator.can_start_new_roadmap_run`'s "any
     run of any status" check), while holding the SAME project-operation
     claim `start_roadmap_run` uses for the duration of the write -- this
     closes the race between this check and a concurrent `orch roadmap
     start`/a second browser tab.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import yaml

from orch.errors import (
    RoadmapAlreadyExistsError,
    RoadmapClaimHeldError,
    RoadmapRunAlreadyExistsError,
    RoadmapWriteError,
)
from orch.executor import _claim_project_operation_or_refuse
from orch.process_liveness import check_process_liveness
from orch.project_loader import load_initialized_project
from orch.recovery_claim import release_recovery_claim
from orch.roadmap_loader import roadmap_yaml_path
from orch.roadmap_model import RoadmapDefinition, RoadmapValidationResult, validate_roadmap_definition
from orch.roadmap_state import list_roadmap_runs


def _check_no_existing_roadmap(path: Path) -> None:
    if path.is_file():
        raise RoadmapAlreadyExistsError(f"'{path}' already exists. Orch never overwrites an existing roadmap.yaml.")


def _check_no_existing_run(project_root: Path, orch_dir: Path) -> None:
    if list_roadmap_runs(orch_dir):
        raise RoadmapRunAlreadyExistsError(
            f"A roadmap run already exists for '{project_root}'. Orch will not write a new roadmap.yaml "
            "over a project that has already started orchestration."
        )


def _write_roadmap_yaml(orch_dir: Path, definition: RoadmapDefinition) -> None:
    path = orch_dir / "roadmap.yaml"
    text = yaml.safe_dump(definition.to_dict(), sort_keys=False, default_flow_style=False, allow_unicode=True)

    loaded_back = yaml.safe_load(text)
    if not isinstance(loaded_back, dict):
        raise RoadmapWriteError("Generated roadmap.yaml did not round-trip to a YAML mapping; refusing to write it.")

    tmp_path = path.with_name(path.name + f".tmp-{uuid.uuid4().hex}")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise RoadmapWriteError(f"Could not write '{path}': {exc}") from exc


def save_roadmap_definition(project_root: Path | str, data: object) -> RoadmapValidationResult:
    """Validate and atomically write `.orch/roadmap.yaml` for `project_root`.

    Returns the `RoadmapValidationResult` unchanged (writing nothing) if
    validation fails. Raises `RoadmapAlreadyExistsError` or
    `RoadmapRunAlreadyExistsError` for the two "never overwrite" conflicts
    above, or `RoadmapClaimHeldError` if a concurrent Orch operation
    already holds this project's operation claim. `project_root` must
    already be an initialized Orch project (raises whatever
    `orch.project_loader.load_initialized_project` raises otherwise).
    """
    result = validate_roadmap_definition(data)
    if not result.ok:
        return result
    assert result.definition is not None

    loaded = load_initialized_project(project_root)
    path = roadmap_yaml_path(loaded.root)

    _check_no_existing_roadmap(path)
    _check_no_existing_run(loaded.root, loaded.orch_dir)

    run_id = f"roadmap-save-{uuid.uuid4().hex}"
    claim, claim_failure = _claim_project_operation_or_refuse(loaded, run_id, check_process_liveness)
    if claim_failure is not None:
        _kind, message = claim_failure
        raise RoadmapClaimHeldError(message)

    try:
        # Re-check under the claim -- closes the race between the checks
        # above and a concurrent writer/`orch roadmap start`.
        _check_no_existing_roadmap(path)
        _check_no_existing_run(loaded.root, loaded.orch_dir)
        _write_roadmap_yaml(loaded.orch_dir, result.definition)
    finally:
        release_recovery_claim(loaded.orch_dir, process_id=claim.process_id)

    return result

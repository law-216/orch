"""Durable, atomic persistence for `orch.orchestration_session.OrchestrationSession`.

Mirrors `orch.run_state`/`orch.run_loader`'s combined write+read
responsibility (kept in ONE module here, unlike the plan/run state's
separate write/read module pair, since orchestration sessions have far
fewer consumers today -- just `orch.orchestrator` itself -- and no
historical multi-schema-version parsing to isolate yet; see this
milestone's "architectural decisions needing review" for why this is a
deliberate, reviewable simplification rather than an oversight).

Saved under `<project_root>/.orch/state/orchestrations/<orchestration_id>.json`
-- the same already-gitignored `.orch/state/` subdirectory every other
local Orch state file uses (see `orch.project_finalize`'s `.orch/.gitignore`).
Nothing here executes anything or touches a project file outside
`.orch/state/orchestrations/`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from orch.errors import OrchestrationNotFoundError, OrchestrationStateCorruptionError, OrchestrationStateWriteError
from orch.orchestration_session import OrchestrationSession

ORCHESTRATIONS_SUBDIR = "orchestrations"


def orchestrations_dir(orch_dir: Path | str) -> Path:
    """Return `<orch_dir>/state/orchestrations` -- never creates it."""
    return Path(orch_dir) / "state" / ORCHESTRATIONS_SUBDIR


def save_orchestration(orch_dir: Path | str, session: OrchestrationSession) -> Path:
    """Write `session` under `<orch_dir>/state/orchestrations/<orchestration_id>.json`, atomically.

    Writes to a `.tmp` sibling first and `os.replace`s it into place (same
    pattern as `orch.run_state.save_run`/`orch.state.save_plan`), so a
    reader never observes a partially-written file. Raises
    `OrchestrationStateWriteError` (a controlled `OrchError`) on failure.
    """
    directory = orchestrations_dir(orch_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{session.orchestration_id}.json"
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(session.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        raise OrchestrationStateWriteError(
            f"Could not save orchestration state under '{directory}': {exc}"
        ) from exc
    return path


def _validate_id(orchestration_id: str) -> None:
    """Reject an `orchestration_id` that could ever resolve outside
    `orchestrations_dir` -- mirrors `orch.plan_loader._validate_id`/
    `orch.run_loader`'s identical convention.
    """
    if not orchestration_id or orchestration_id in (".", "..") or "/" in orchestration_id or "\\" in orchestration_id:
        raise OrchestrationNotFoundError(f"'{orchestration_id}' is not a valid orchestration ID.")


def load_orchestration(orch_dir: Path | str, orchestration_id: str) -> OrchestrationSession:
    """Load `<orch_dir>/state/orchestrations/<orchestration_id>.json`.

    Raises `OrchestrationNotFoundError` if no such file exists (or
    `orchestration_id` is not a valid bare identifier), or
    `OrchestrationStateCorruptionError` if it exists but fails strict
    validation. Never searches anywhere outside
    `<orch_dir>/state/orchestrations/`.
    """
    _validate_id(orchestration_id)
    path = orchestrations_dir(orch_dir) / f"{orchestration_id}.json"
    if not path.is_file():
        raise OrchestrationNotFoundError(
            f"No saved orchestration session with ID '{orchestration_id}' under '{orchestrations_dir(orch_dir)}'."
        )
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OrchestrationStateCorruptionError(f"Could not read saved orchestration session '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrationStateCorruptionError(f"Saved orchestration session '{path}' is not valid JSON: {exc}") from exc
    return OrchestrationSession.from_dict(data)

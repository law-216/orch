"""Local, gitignored run-state persistence for a future `orch start`.

Mirrors `orch.state` (which does the same for `PersistedPlan`) exactly: a
`RunRecord` is saved under `<project_root>/.orch/state/runs/<run_id>.json`
-- the same already-gitignored `.orch/state/` subdirectory (see
`orch.project_finalize`'s `.orch/.gitignore`) -- so run files never end up
committed. This is the only place run state is ever written, and it never
touches anything outside `.orch/state/` in the target project. Nothing
here executes anything; this module only reads and writes JSON files.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from orch.errors import RunStateWriteError
from orch.run_model import RunRecord

RUNS_SUBDIR = "runs"


def runs_dir(orch_dir: Path | str) -> Path:
    """Return `<orch_dir>/state/runs` -- never creates it."""
    return Path(orch_dir) / "state" / RUNS_SUBDIR


def save_run(orch_dir: Path | str, run: RunRecord) -> Path:
    """Write `run` under `<orch_dir>/state/runs/<run_id>.json`, atomically.

    Writes to a `.tmp` sibling first and `os.replace`s it into place, so a
    reader (see `orch.run_loader`) never observes a partially-written
    file. Raises `RunStateWriteError` (a controlled `OrchError`) on
    failure rather than a raw traceback.
    """
    directory = runs_dir(orch_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{run.run_id}.json"
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(run.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        raise RunStateWriteError(f"Could not save run state under '{directory}': {exc}") from exc
    return path

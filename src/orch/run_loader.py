"""Strict, read-only loading and discovery of saved `.orch/state/runs/` state.

The read-layer counterpart to `orch.run_state` (which only writes a
`RunRecord`, and never reads one back), exactly the same relationship
`orch.plan_loader` has to `orch.state`. A corrupt or unrecognized-schema
run file must NEVER be treated as resumable or displayed as if it were
valid -- every function here either returns a fully-validated `RunRecord`
(via `orch.run_model.RunRecord.from_dict`'s own strict, closed-schema
parsing) or raises a controlled `orch.errors.RunStateCorruptionError` /
`RunNotFoundError`.

Nothing here executes anything, edits a project file, or writes state --
this module only reads `.orch/state/runs/*.json`.
"""

from __future__ import annotations

import json
from pathlib import Path

from orch.errors import RunNotFoundError, RunStateCorruptionError
from orch.run_model import RunRecord
from orch.run_state import runs_dir


def _validate_id(run_id: str) -> None:
    """Reject a `run_id` that could ever resolve outside `runs_dir`.

    `run_id` only ever legitimately comes from `orch.run_creation.new_run_id`
    (a bare `uuid.uuid4().hex`), but `load_run` also accepts one from an
    external caller (a CLI argument, a future GUI request) -- so a
    path-separator or `..` component must never be allowed to turn
    `runs_dir(orch_dir) / f"{run_id}.json"` into a path outside
    `.orch/state/runs/`. Fails via `RunNotFoundError` (not a distinct
    validation error): from a caller's point of view, an invalid ID and a
    nonexistent one are the same "no such run" outcome.
    """
    if not run_id or run_id in (".", "..") or "/" in run_id or "\\" in run_id:
        raise RunNotFoundError(f"'{run_id}' is not a valid run ID.")


def _load_run_file(path: Path) -> RunRecord:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RunStateCorruptionError(f"Could not read saved run '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RunStateCorruptionError(f"Saved run '{path}' is not valid JSON: {exc}") from exc
    return RunRecord.from_dict(data)


def load_run(orch_dir: Path | str, run_id: str) -> RunRecord:
    """Load `<orch_dir>/state/runs/<run_id>.json`.

    Raises `RunNotFoundError` if no such file exists (or `run_id` is not a
    valid bare identifier), or `RunStateCorruptionError` if it exists but
    fails strict validation. Never searches anywhere outside
    `<orch_dir>/state/runs/`.
    """
    _validate_id(run_id)
    path = runs_dir(orch_dir) / f"{run_id}.json"
    if not path.is_file():
        raise RunNotFoundError(f"No saved run with ID '{run_id}' under '{runs_dir(orch_dir)}'.")
    return _load_run_file(path)


def list_runs(orch_dir: Path | str) -> tuple[RunRecord, ...]:
    """Return every saved run for this project, oldest first.

    Ordering is deterministic: by `created_at` (an ISO-8601 UTC timestamp,
    so lexicographic order is chronological order), with `run_id` as a
    tiebreaker. Returns an empty tuple if the project has no saved runs
    yet -- never raises for that. Only ever reads `*.json` files directly
    inside `<orch_dir>/state/runs/`; a `.tmp` file from an in-progress
    `orch.run_state.save_run` write is deliberately skipped.
    """
    directory = runs_dir(orch_dir)
    if not directory.is_dir():
        return ()
    runs = [
        _load_run_file(path) for path in sorted(directory.glob("*.json")) if not path.name.endswith(".tmp")
    ]
    return tuple(sorted(runs, key=lambda r: (r.created_at, r.run_id)))


def get_most_recent_run(orch_dir: Path | str) -> RunRecord | None:
    """Return the most recently created saved run, or `None` if none exist."""
    runs = list_runs(orch_dir)
    return runs[-1] if runs else None

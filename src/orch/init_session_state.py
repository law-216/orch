"""Durable, atomic persistence for `orch.project_init_session.InitSession`.

Saved under `<get_orch_home()>/state/init_sessions/<session_id>.json` --
deliberately NOT under the target project's own `.orch/state/` (unlike
`orch.orchestration_state`/`orch.roadmap_state`), because an init session
exists precisely to prepare a project that may not have `.orch/` yet -- or,
in "New Empty Project" mode, may not have existed at all a moment ago.
Orch's own per-user application data directory (see `orch.user_dirs`) is
the one place guaranteed to exist regardless of the target project's state.

Mirrors `orch.orchestration_state`'s write+read pattern exactly: an atomic
`.tmp` + `os.replace` write, and strict, controlled-exception parsing on
read. Tests isolate this from a developer's real user data directory via
the `ORCH_HOME` environment variable (see `orch.user_dirs.get_orch_home`),
the same mechanism `orch.project_registry` relies on.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from orch.errors import InitSessionCorruptionError, InitSessionNotFoundError, InitSessionStateWriteError
from orch.project_init_session import InitSession
from orch.user_dirs import get_orch_home

INIT_SESSIONS_SUBDIR = ("state", "init_sessions")


def init_sessions_dir() -> Path:
    """Return `<get_orch_home()>/state/init_sessions` -- never creates it."""
    return get_orch_home().joinpath(*INIT_SESSIONS_SUBDIR)


def save_init_session(session: InitSession) -> Path:
    """Write `session` under `init_sessions_dir()/<session_id>.json`, atomically.

    Writes to a `.tmp` sibling first and `os.replace`s it into place, so a
    reader never observes a partially-written file. Raises
    `InitSessionStateWriteError` (a controlled `OrchError`) on failure.
    """
    directory = init_sessions_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{session.session_id}.json"
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(session.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        raise InitSessionStateWriteError(f"Could not save init session under '{directory}': {exc}") from exc
    return path


def _validate_id(session_id: str) -> None:
    """Reject a `session_id` that could ever resolve outside `init_sessions_dir()`."""
    if not session_id or session_id in (".", "..") or "/" in session_id or "\\" in session_id:
        raise InitSessionNotFoundError(f"'{session_id}' is not a valid init session ID.")


def load_init_session(session_id: str) -> InitSession:
    """Load `init_sessions_dir()/<session_id>.json`.

    Raises `InitSessionNotFoundError` if no such file exists (or
    `session_id` is not a valid bare identifier), or
    `InitSessionCorruptionError` if it exists but fails strict validation.
    Never searches anywhere outside `init_sessions_dir()`.
    """
    _validate_id(session_id)
    path = init_sessions_dir() / f"{session_id}.json"
    if not path.is_file():
        raise InitSessionNotFoundError(f"No saved init session with ID '{session_id}' under '{init_sessions_dir()}'.")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InitSessionCorruptionError(f"Could not read saved init session '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InitSessionCorruptionError(f"Saved init session '{path}' is not valid JSON: {exc}") from exc
    return InitSession.from_dict(data)


def delete_init_session(session_id: str) -> None:
    """Remove a saved init session file, if it exists. Never raises if it does not."""
    _validate_id(session_id)
    path = init_sessions_dir() / f"{session_id}.json"
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass

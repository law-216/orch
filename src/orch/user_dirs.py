"""Cross-platform resolution of Orch's per-user application data directory.

This directory is where Orch keeps its own local state -- the project
registry, future runtime/provider state, and logs. It never holds
project-specific configuration (that lives in each project's own `.orch/`
directory) and it must never hold secrets.

Resolution order:
  1. An explicit `override` argument, if given.
  2. The `ORCH_HOME` environment variable, if set (primarily for tests).
  3. A platform-appropriate default user data directory.

No username is ever hard-coded; the OS-provided environment/home lookups do
that work for us.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ORCH_HOME_ENV_VAR = "ORCH_HOME"


def get_orch_home(*, override: Path | str | None = None) -> Path:
    """Return Orch's per-user application data directory.

    This does not create the directory; callers that need it to exist
    should create it (and any parents) themselves.
    """
    if override is not None:
        return Path(override)

    env_override = os.environ.get(ORCH_HOME_ENV_VAR)
    if env_override:
        return Path(env_override)

    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Orch"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Orch"

    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data_home) if xdg_data_home else Path.home() / ".local" / "share"
    return base / "orch"

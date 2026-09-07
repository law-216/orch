"""The ONE module that understands packaging internals (Phase 4B M7).

Every other module asks THIS one "am I frozen" / "where are my bundled
resources" / "what Python should I trust for a customer's own project
commands" -- never re-implementing a `getattr(sys, "_MEIPASS", ...)` or
`Path(__file__).resolve().parent...` check of its own. See this
milestone's "avoid scattered `_MEIPASS` checks... centralize it."

TWO DIFFERENT "WHICH PYTHON" QUESTIONS, NEVER CONFLATED:
  - The Python running ORCH ITSELF: irrelevant to a packaged build --
    `Orch.exe` bundles its own Python runtime; nothing here or anywhere
    else needs to locate a system Python merely to run Orch.
  - The Python a CUSTOMER'S OWN PROJECT test/build command should be
    trusted to invoke (see `orch.project_command`'s "trusted interpreter
    identity" check): in source/dev mode this is `sys.executable`
    (Orch's own interpreter, which in practice IS the developer's project
    interpreter too). In a FROZEN build, `sys.executable` is the path to
    `Orch.exe` -- NOT a general-purpose Python interpreter, and must NEVER
    be returned as the trusted answer to the second question. See
    `reference_python_executable`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def is_frozen() -> bool:
    """True iff this process is a PyInstaller-frozen build."""
    return bool(getattr(sys, "frozen", False))


def packaged_resource_root() -> Path:
    """The root directory bundled resources (frontend assets, etc.) live
    under, when frozen.

    PyInstaller's onedir/onefile runtime exposes this via `sys._MEIPASS`
    -- for onedir specifically (M7's chosen mode, see `packaging/orch.spec`)
    this is the bundle directory sitting alongside the executable, NOT
    necessarily identical to `Path(sys.executable).parent` in every
    PyInstaller version/configuration (onefile extracts to a temp
    directory instead, for example) -- so `_MEIPASS`, when the frozen
    runtime supplies it, is always the authoritative answer, never a
    same-directory-as-the-exe assumption. Falls back to the executable's
    own directory only if `_MEIPASS` is somehow absent (defensive; every
    PyInstaller-frozen process sets it). Only meaningful when `is_frozen()`
    is True -- callers must check that first (see `frontend_dist_dir`).
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path(sys.executable).resolve().parent


def _source_repo_root() -> Path:
    """`<repo>/src/orch/runtime_env.py` -> `<repo>` -- source/dev-mode
    resource root. Relative to `__file__`, exactly like every other
    source-mode resource lookup in this codebase (see
    `orch.self_repository.find_orch_source_root`'s identical style)."""
    return Path(__file__).resolve().parent.parent.parent


def frontend_dist_dir() -> Path | None:
    """The built React production assets directory (`index.html` +
    `assets/`), or `None` if it hasn't been built/bundled.

    Frozen: `packaged_resource_root() / "web" / "dist"` -- `packaging/
    orch.spec` bundles `web/dist` under exactly this relative path (an
    explicit packaging decision, not an accident of PyInstaller's default
    layout -- see that spec file's `datas` entry and
    `tests/test_runtime_env.py` for the test that pins this contract).
    Source/dev: `<repo>/web/dist`, unchanged from before this milestone.
    """
    root = packaged_resource_root() if is_frozen() else _source_repo_root()
    candidate = root / "web" / "dist"
    if (candidate / "index.html").is_file():
        return candidate
    return None


def installed_executable_dir() -> Path | None:
    """The directory containing `Orch.exe`/`OrchLauncher.exe`/
    `OrchUpdaterHelper.exe` themselves (Phase 4B M8) -- `None` in
    source/dev mode, where there is no installed onedir bundle to
    self-update at all.

    Deliberately NOT `packaged_resource_root()`: for the onedir layout this
    milestone's packaging uses, the executables sit ALONGSIDE `_internal/`
    (which is what `sys._MEIPASS`/`packaged_resource_root()` points at),
    never inside it -- see `orch.spec`'s `COLLECT(...)` layout. Callers
    that need "where do the update artifacts on disk actually live" (the
    updater's install-directory/helper-lookup logic in
    `orch.api.routes.updates`) need THIS directory, not the resource root.
    """
    if not is_frozen():
        return None
    return Path(sys.executable).resolve().parent


def reference_python_executable() -> str | None:
    """The Python interpreter `orch.project_command`'s trusted-interpreter
    identity check should compare a customer project's proposed commands
    against -- see module docstring's "TWO DIFFERENT 'WHICH PYTHON'
    QUESTIONS".

    Source/dev mode: `sys.executable` (Orch's own interpreter), unchanged
    from before this milestone -- in practice the same interpreter a
    developer's project commands already run under.

    Frozen mode: `sys.executable` is `Orch.exe`, which is NOT a
    general-purpose Python interpreter and must never be returned here
    (see module docstring) -- instead, this looks for a real external
    Python already on the user's own `PATH` (`python3`, then `python`;
    deliberately PATH-based only, matching how Claude/Codex CLI discovery
    already works, rather than inventing project-local virtualenv
    discovery, which is out of scope for this milestone). Returns `None`
    if neither is found -- callers (see `orch.project_command
    ._same_executable`) must treat `None` as "no trusted interpreter is
    available", never substitute `Orch.exe` as a guess.
    """
    if not is_frozen():
        return sys.executable
    return shutil.which("python3") or shutil.which("python")

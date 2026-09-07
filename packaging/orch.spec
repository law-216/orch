# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Orch's Windows desktop build (Phase 4B M7).

Produces ONE `--onedir` bundle containing TWO executables that share the
same library payload (via `MERGE`, so Python/DLL dependencies are not
duplicated on disk):

    Orch.exe          -- ordinary console CLI (`orch.cli.main`), unchanged
                         behavior from source-mode `orch` -- see
                         `packaging/orch_entry.py`.
    OrchLauncher.exe   -- windowed (console=False), runs `orch ui`'s
                         default behavior -- see `orch.launcher` and
                         `packaging/orch_launcher_entry.py`.

Neither executable is ever a trusted "system Python" for a customer's own
project commands -- see `orch.runtime_env.reference_python_executable`'s
module docstring "NEVER USE Orch.exe AS PROJECT PYTHON". This spec bundles
Orch's OWN interpreter/runtime; it says nothing about what Python (if any)
a customer's own project uses.

RESOURCE LAYOUT CONTRACT: `web/dist` is bundled at exactly the relative
path `web/dist` inside the onedir bundle -- `orch.runtime_env
.frontend_dist_dir` (frozen branch) reads `packaged_resource_root() /
"web" / "dist"`, and `tests/test_runtime_env.py` pins that same
contract. If this `datas` entry's destination ever changes, that function
(and its test) MUST change with it -- never let them silently drift apart.

Build this via `packaging/build-windows.ps1`, never by invoking
`pyinstaller` directly against a developer's ambient venv -- see that
script's module docstring "DETERMINISTIC RELEASE BUILD" for why.
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

block_cipher = None

# `packaging/orch.spec` -> `packaging` -> `<repo>`.
REPO_ROOT = Path(SPECPATH).resolve().parent

WEB_DIST = REPO_ROOT / "web" / "dist"
if not (WEB_DIST / "index.html").is_file():
    raise SystemExit(
        f"packaging/orch.spec: '{WEB_DIST}' has no built 'index.html'. "
        "Run 'npm ci && npm run build' under 'web/' (see packaging/build-windows.ps1) before packaging."
    )

# `keyring`'s actual backend (Windows Credential Locker on this platform)
# is selected at runtime via `importlib.metadata` entry points -- invisible
# to PyInstaller's static import graph, so it is never auto-included the
# way a plain `import` would be. Explicitly collecting every backend
# module (small, pure-Python) is simpler and more robust than trying to
# predict exactly which one entry-point resolution will pick.
KEYRING_HIDDEN_IMPORTS = collect_submodules("keyring.backends")

COMMON_HIDDEN_IMPORTS = [
    *KEYRING_HIDDEN_IMPORTS,
    "keyring.backends.Windows",
]

# ---------------------------------------------------------------------------
# Orch.exe -- ordinary console CLI.
# ---------------------------------------------------------------------------

orch_a = Analysis(
    [str(REPO_ROOT / "packaging" / "orch_entry.py")],
    pathex=[str(REPO_ROOT / "src")],
    binaries=[],
    datas=[(str(WEB_DIST), "web/dist")],
    hiddenimports=COMMON_HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    cipher=block_cipher,
)

# ---------------------------------------------------------------------------
# OrchLauncher.exe -- windowed browser-backed launcher.
# ---------------------------------------------------------------------------

launcher_a = Analysis(
    [str(REPO_ROOT / "packaging" / "orch_launcher_entry.py")],
    pathex=[str(REPO_ROOT / "src")],
    binaries=[],
    datas=[],
    hiddenimports=COMMON_HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    cipher=block_cipher,
)

# Share one library payload between both executables instead of two
# independent (and much larger, duplicated) onedir bundles.
MERGE((orch_a, "orch", "Orch"), (launcher_a, "orch_launcher", "OrchLauncher"))

orch_pyz = PYZ(orch_a.pure, orch_a.zipped_data, cipher=block_cipher)
orch_exe = EXE(
    orch_pyz,
    orch_a.scripts,
    [],
    exclude_binaries=True,
    name="Orch",
    console=True,
    onefile=False,
)

launcher_pyz = PYZ(launcher_a.pure, launcher_a.zipped_data, cipher=block_cipher)
launcher_exe = EXE(
    launcher_pyz,
    launcher_a.scripts,
    [],
    exclude_binaries=True,
    name="OrchLauncher",
    console=False,
    onefile=False,
)

coll = COLLECT(
    orch_exe,
    orch_a.binaries,
    orch_a.zipfiles,
    orch_a.datas,
    launcher_exe,
    launcher_a.binaries,
    launcher_a.zipfiles,
    launcher_a.datas,
    strip=False,
    upx=False,
    name="Orch",
)

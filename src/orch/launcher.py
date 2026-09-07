"""Phase 4B M7 -- `OrchLauncher.exe`'s entry point.

A CONSOLE-LESS launcher (see `packaging/orch.spec`'s `console=False` for
THIS one executable only -- `Orch.exe` stays `console=True`, an ordinary
CLI) whose only job is `orch ui`'s default behavior: acquire-or-reuse the
local backend instance and open a browser tab. This is deliberately the
WHOLE "GUI" -- no tray icon, no second UI toolkit, no pywebview/Electron
window (see this milestone's approved architecture); the browser tab IS
the interface, and `orch.ui_server`/`orch.instance_lock` already provide
every behavior (singleton reuse, graceful stop via `orch stop`/the
Start Menu "Quit Orch" shortcut) this needs -- this module adds NOTHING
beyond a windowed entry point for `orch cli.main(["ui"])`.

Because a `console=False` PyInstaller build has no attached console, an
uncaught exception here would otherwise vanish with no way for a user to
ever see it. `main` lets `orch.cli.main`'s own clean exit-code handling
work exactly as it does for `Orch.exe`, and only for a TRULY uncaught
exception (a bug, not a controlled refusal) falls back to a native Windows
message box -- the one bit of real GUI this executable ever shows.
"""

from __future__ import annotations

import sys


def main() -> int:
    from orch.cli import main as cli_main

    try:
        return cli_main(["ui"])
    except SystemExit:
        raise
    except Exception as exc:  # last-resort surfacing -- see module docstring
        _show_error(f"Orch could not start:\n\n{exc}")
        return 1


def _show_error(message: str) -> None:
    if sys.platform != "win32":
        print(message, file=sys.stderr)
        return
    import ctypes

    mb_iconerror = 0x10
    ctypes.windll.user32.MessageBoxW(None, message, "Orch", mb_iconerror)


if __name__ == "__main__":
    sys.exit(main())

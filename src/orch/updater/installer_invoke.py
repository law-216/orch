"""Phase 4B M8 -- builds the EXACT, fixed Inno Setup silent-install
command line the updater helper invokes. Never invents/guesses installer
flags -- every flag here is a real, documented Inno Setup command-line
parameter (https://jrsoftware.org/ishelp/index.php?topic=setupcmdline):

    /VERYSILENT        -- no wizard UI, no progress window.
    /SUPPRESSMSGBOXES  -- suppress message boxes (paired with
                          /VERYSILENT per Inno's own documented guidance).
    /NORESTART         -- never reboot the machine even if the installer
                          would otherwise want to.
    /LOG="<path>"      -- write a plain-text install log to a path OF
                          OUR CHOOSING (under the same staging directory
                          the artifact itself was verified in) -- never
                          the installer's own default temp location.

Deliberately NEVER includes:
    /DIR=  -- the existing installation must be upgraded in place via
              `packaging/installer.iss`'s stable `AppId` GUID, never
              redirected to a different location.
    Any secret/token -- there is none to pass (no license key, no signing
              password); see this milestone's plan, Part H.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

_SILENT_INSTALL_FLAGS = ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")


@dataclass(frozen=True)
class InstallerInvocation:
    argv: tuple[str, ...]
    log_path: Path


def build_silent_install_argv(installer_path: Path, *, log_path: Path) -> InstallerInvocation:
    """`installer_path` must already be the staged, INDEPENDENTLY
    RE-VERIFIED installer -- see `orch.updater.helper.run_update`, the
    only caller. This function itself performs no verification; it is
    pure command-line construction, always `shell=False`-compatible (a
    plain argv list, never a string a shell would re-interpret).
    """
    argv = (str(installer_path), *_SILENT_INSTALL_FLAGS, f"/LOG={log_path}")
    return InstallerInvocation(argv=argv, log_path=log_path)

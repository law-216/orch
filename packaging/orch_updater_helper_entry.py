"""PyInstaller entry script for `OrchUpdaterHelper.exe` (Phase 4B M8) --
thin, so all real behavior stays in `orch.updater.helper`, testable without
PyInstaller at all.
"""

import sys

from orch.updater.helper import main

if __name__ == "__main__":
    sys.exit(main())

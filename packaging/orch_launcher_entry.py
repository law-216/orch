"""PyInstaller entry script for `OrchLauncher.exe` (Phase 4B M7) -- thin,
so all real behavior stays in `orch.launcher`, testable without
PyInstaller at all.
"""

import sys

from orch.launcher import main

if __name__ == "__main__":
    sys.exit(main())

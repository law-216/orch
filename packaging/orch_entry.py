"""PyInstaller entry script for `Orch.exe` (Phase 4B M7) -- thin, so all
real behavior stays in `orch.cli`, testable without PyInstaller at all.
"""

import sys

from orch.cli import main

if __name__ == "__main__":
    sys.exit(main())

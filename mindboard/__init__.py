"""SpareMonitor — real-time spatial workspace and second-screen command center for AI workflows."""
from __future__ import annotations

import sys

# Never emit __pycache__/*.pyc inside a signed macOS .app bundle (preserves Apple code-signing seal).
if ".app/Contents/" in __file__.replace("\\", "/"):
    sys.dont_write_bytecode = True

__version__ = "1.0.1"

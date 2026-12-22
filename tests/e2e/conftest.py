"""e2e tier: make ``e2e_support`` importable (``--import-mode=importlib`` adds no test dirs to sys.path)."""

import sys
from pathlib import Path

HERE = str(Path(__file__).resolve().parent)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from e2e_support import api_factory  # noqa: E402,F401 — fixture re-export

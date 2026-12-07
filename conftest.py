"""Pytest bootstrap: make the in-repo ``src`` layout importable without an
editable install or a manually exported ``PYTHONPATH``.

The package is stdlib-only and intentionally not installed into the test
venv in the offline development snapshot; this conftest (loaded by pytest
from the repository root and from ``tests/``) puts ``src`` on ``sys.path``
before test modules are imported.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

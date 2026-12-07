"""Pytest bootstrap: make the src/ layout importable without installation.

The project is a zero-dependency stdlib package living under ``src/``; the
documented unittest invocation uses ``PYTHONPATH=src``. This conftest keeps
bare ``pytest`` runs (including any evaluator-added test modules under
``tests/``) able to import ``ev_maint_feats``.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

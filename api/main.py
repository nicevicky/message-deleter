"""Compatibility entrypoint.

Vercel's project configuration builds the root ``main.py``. Older deployments
also looked for ``api/main.py``. This module re-exports the single canonical
application so the two paths can never drift into different behaviour.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app  # noqa: E402,F401

__all__ = ["app"]

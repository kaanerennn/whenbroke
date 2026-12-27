"""Miniature git histories with known answers.

`cases.py` declares them, `build.py` turns one into a git repository and
`check.py` runs whenbroke on it and compares the report with the known answer.
"""

from .build import Built, Case, Commit, Line, build
from .cases import CASES

__all__ = ["CASES", "Built", "Case", "Commit", "Line", "build"]

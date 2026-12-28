"""Read the failing tests of the last pytest run from pytest's cache."""

from __future__ import annotations

import json
from pathlib import Path

from .gitops import Repo
from .search import UsageError

HINT = "Run pytest first, or name a test, for example tests/test_cart.py::test_total"


def last_failed(cwd: Path) -> list[str]:
    """Node ids relative to `cwd` or absolute, never empty."""
    cwd = cwd.resolve()
    top = Repo(cwd).root
    for folder in (cwd, *cwd.parents):
        cache = folder / ".pytest_cache" / "v" / "cache" / "lastfailed"
        if cache.is_file():
            break
        if folder == top:
            raise UsageError(f"no failing test is remembered. {HINT}")
    try:
        names = list(json.loads(cache.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise UsageError(f"{cache} cannot be read. {HINT}") from None
    # A file that could not be imported is stored without a test name. Entries of
    # deleted files stay in the cache.
    tests = [name for name in names if "::" in name and (folder / name.partition("::")[0]).is_file()]
    if not tests:
        if names:
            raise UsageError("the last pytest run has no failing test that can be followed, only: "
                             f"{', '.join(names[:3])}. Name a test to look at it anyway.")
        raise UsageError(f"no test failed in your last pytest run. {HINT}")
    return tests if folder == cwd else [str(folder / name) for name in tests]

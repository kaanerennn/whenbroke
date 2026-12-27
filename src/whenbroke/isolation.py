"""pytest plugin that keeps a run inside its temporary worktree.

An editable install puts the user's checkout on sys.path. Without this, every
commit would silently test the same code. Entries below the checkout are
redirected to the worktree on import, and modules that still came from the
checkout are reported so that the caller can refuse to answer.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

OLD, NEW, OUT = "WHENBROKE_CHECKOUT", "WHENBROKE_WORKTREE", "WHENBROKE_RUN_INFO"


def _below(path: str, root: str) -> bool:
    path, root = os.path.normcase(path), os.path.normcase(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _is_project(path: str, old: str, new: str) -> bool:
    """Below the checkout, but not the worktree or an environment inside it."""
    if not _below(path, old) or _below(path, new):
        return False
    if {"site-packages", "dist-packages"} & set(path.split(os.sep)):
        return False
    return not any(_below(path, p) and not _below(old, p)
                   for p in map(os.path.realpath, (sys.prefix, sys.base_prefix)))


def redirect(path: str, old: str, new: str) -> str:
    full = os.path.realpath(path)
    if not _is_project(full, old, new):
        return path
    return os.path.normpath(os.path.join(new, os.path.relpath(full, old)))


def install(old: str, new: str) -> None:
    sys.path[:] = [redirect(p, old, new) if p else p for p in sys.path]
    # A project that is installed as a copy would hide the commit's code. Only
    # site-packages is overruled: src/types.py must not shadow the real module.
    for src in dict.fromkeys(os.path.join(base, "src") for base in (os.getcwd(), new)):
        if os.path.isdir(src) and not os.path.exists(os.path.join(src, "__init__.py")):
            if src not in sys.path:
                place = next((i for i, p in enumerate(sys.path)
                              if os.path.basename(p) in ("site-packages", "dist-packages")), len(sys.path))
                sys.path.insert(place, src)
    # setuptools can install an import hook with its own table of locations.
    for name, module in list(sys.modules.items()):
        mapping = getattr(module, "MAPPING", None) if name.startswith("__editable__") else None
        if isinstance(mapping, dict):
            for key, value in mapping.items():
                mapping[key] = redirect(str(value), old, new)
    sys.path_importer_cache.clear()


def leaked(old: str, new: str) -> list[str]:
    found = []
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if name.partition(".")[0] == "whenbroke" or not isinstance(file, str):
            continue
        if _is_project(os.path.realpath(file), old, new):
            found.append(name)
    return sorted(found)


_old, _new, _out = (os.environ.get(k) for k in (OLD, NEW, OUT))
_started = False
if _old and _new:
    _old, _new = os.path.realpath(_old), os.path.realpath(_new)
    install(_old, _new)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup():
    global _started
    _started = True


@pytest.hookimpl(trylast=True)
def pytest_unconfigure():
    if _old and _new and _out:
        with open(_out, "w", encoding="utf-8") as file:
            json.dump({"started": _started, "leaked": leaked(_old, _new)}, file)

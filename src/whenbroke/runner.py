"""Run one test at any commit inside a temporary worktree."""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from . import isolation
from .gitops import GitError, Repo, Worktree, clean_env
from .model import Failure, Trace

# For these the message says what is missing, so it is part of the identity.
_NAMED = ("ImportError", "ModuleNotFoundError", "NameError", "AttributeError")


class WrongCode(Exception):
    """The test imported code from the user's checkout, not from the commit."""


class Runner:
    def __init__(self, repo: Repo, tree: Worktree, nodeid: str, test_file: str,
                 test_source: bytes, *, subdir: Path = Path(), timeout: float = 300,
                 max_events: int | None = None, pytest_args: list[str] | None = None):
        self.repo, self.tree, self.nodeid = repo, tree, nodeid
        self.test_file, self.test_source = test_file, test_source
        self.subdir, self.timeout = subdir, timeout
        self.max_events, self.pytest_args = max_events, pytest_args or []
        # Lets compare() see that two masked values differ. Never saved.
        self.mask_key = secrets.token_hex(16)
        self.last_output = ""
        self.started = False  # did the last run get as far as a test?

    def run(self, sha: str, *, record: bool = False, overlay: bool = True) -> Trace:
        """With overlay, the test file of the bad revision replaces the commit's own."""
        self.last_output, self.started = "", False
        self.tree.checkout(sha)
        if overlay:
            try:
                self.tree.overlay(self.test_file, self.test_source)
            except (OSError, GitError) as error:
                return self._missing(f"the test file could not be placed: {type(error).__name__}")
        cwd = self.tree.path / self.subdir
        if not cwd.is_dir():
            cwd = self.tree.path
        limit = self.max_events if record else 0
        with tempfile.TemporaryDirectory(prefix="whenbroke-out-", ignore_cleanup_errors=True) as tmp:
            out, info, log = (Path(tmp) / name for name in ("trace.json", "info.json", "log"))
            cmd = [
                sys.executable, "-m", "pytest",
                "-p", "whenbroke.isolation", "-p", "whenbroke.plugin",
                "-o", f"cache_dir={Path(tmp) / 'cache'}", "-q",
                "--whenbroke-record", self.nodeid,
                "--whenbroke-out", str(out),
                "--whenbroke-root", str(self.tree.path),
            ]
            if limit is not None:
                cmd += ["--whenbroke-max-events", str(limit)]
            test = self.nodeid.partition("::")[2]
            cmd += [*self.pytest_args, f"{self.tree.path / self.test_file}::{test}"]
            finished = self._execute(cmd, cwd, self._env(info), log)
            self.last_output = log.read_text(encoding="utf-8", errors="replace")
            if not finished:
                return self._missing(f"timed out after {self.timeout:g}s")
            if info.exists():
                details = json.loads(info.read_text(encoding="utf-8"))
                self.started = details["started"]
                if details["leaked"]:
                    raise WrongCode(", ".join(details["leaked"][:5]))
            return Trace.load(out) if out.exists() else self._missing("pytest did not start")

    def _missing(self, why: str) -> Trace:
        return Trace(self.nodeid, "missing", warnings=[why])

    def _execute(self, cmd: list[str], cwd: Path, env: dict[str, str], log: Path) -> bool:
        # Output goes to a file: a process the test leaves behind would keep a
        # pipe open and block us.
        with open(log, "wb") as output:
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT,
                                    start_new_session=os.name != "nt")
            try:
                proc.wait(self.timeout)
                return True
            except subprocess.TimeoutExpired:
                return False
            finally:
                _stop(proc)

    def _env(self, info: Path) -> dict[str, str]:
        env = clean_env()
        old, new = str(self.repo.root), str(self.tree.path)
        # For processes started by the test. isolation.py handles the test itself.
        if env.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.pathsep.join(
                isolation.redirect(p, old, new) if p else p
                for p in env["PYTHONPATH"].split(os.pathsep))
        env |= {isolation.OLD: old, isolation.NEW: new, isolation.OUT: str(info),
                "PYTHONDONTWRITEBYTECODE": "1", "WHENBROKE_MASK_KEY": self.mask_key}
        env.setdefault("PYTHONHASHSEED", "0")
        return env


def _stop(proc: subprocess.Popen) -> None:
    """End pytest and, where the system lets us find them, its children."""
    running = proc.poll() is None
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    elif running:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       capture_output=True, stdin=subprocess.DEVNULL)
    if running:
        proc.kill()
        proc.wait()


def _what(failure: Failure) -> str:
    """The message without the file that import errors add at the end."""
    return re.sub(r"\s*\([^()]*\)\s*$", "", failure.message)


def same_failure(a: Failure | None, b: Failure | None, test_file: str) -> bool:
    """Is this plausibly the same problem? The test file is identical in every
    commit, so its line numbers can be compared. Values in messages cannot."""
    if a is None or b is None:
        return a is b
    if a.type != b.type:
        return False
    if a.type in _NAMED and _what(a) != _what(b):
        return False
    return not (a.file == b.file == test_file) or a.line == b.line
